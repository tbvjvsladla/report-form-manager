"""Find the items of a PII matrix in Markdown, HTML, SVG and other text, as a reader sees it.

A name can be split by emphasis or tags, or written with entities, escapes, zero-width characters or
decomposed Hangul. So a text is searched in several readings. Each character of a reading knows which part
of the source it comes from; that turns a hit into a place in the source, and a place that several
readings find is one place.
"""
from __future__ import annotations

import base64
import binascii
import bisect
import dataclasses
import html
import itertools
import re
import unicodedata
import urllib.parse
from array import array
from collections.abc import Iterable, Iterator, Sequence

import pii_policy

# Stands between texts that belong to different blocks, and where a picture is. No phrase holds it.
BREAK = "\ufffc"

_Span = tuple[int, int]
_Edit = tuple[int, int, str]  # Start and end in the text of a reading, and what takes the place.
_SPACE = re.compile(r"\s")


@dataclasses.dataclass(frozen=True)
class Reading:
    """A way to read a source.

    Attributes:
        text: What is read.
        starts: For each character of the text, where its part of the source starts.
        ends: For each character of the text, where its part of the source ends.
        phrases_only: Whether only registered phrases may be looked for, because the text joins what may
            not belong together.
    """

    text: str
    starts: Sequence[int]
    ends: Sequence[int]
    phrases_only: bool = False

    @classmethod
    def of(cls, source: str) -> Reading:
        """Reads a source character by character."""
        return cls(source, range(len(source)), range(1, len(source) + 1))

    def edited(self, edits: Iterable[_Edit]) -> Reading:
        """Returns a reading with some parts replaced; the edits are in text order and do not overlap."""
        texts: list[str] = []
        starts, ends = array("q"), array("q")
        position = 0
        for start, end, new in (*edits, (len(self.text), len(self.text), "")):
            texts += [self.text[position:start], new]
            starts.extend(self.starts[position:start])
            ends.extend(self.ends[position:start])
            if new:
                starts.extend([self.starts[start]] * len(new))
                ends.extend([self.ends[end - 1]] * len(new))
            position = end
        return dataclasses.replace(self, text="".join(texts), starts=starts, ends=ends)

    def part(self, start: int, end: int) -> Reading:
        """Returns the reading of text[start:end]."""
        return dataclasses.replace(
            self, text=self.text[start:end], starts=self.starts[start:end], ends=self.ends[start:end]
        )

    def source_span(self, start: int, end: int) -> tuple[int, int]:
        """Returns the part of the source that text[start:end] comes from, where the reading keeps its order."""
        return self.starts[start], self.ends[end - 1]

    def pieces(self, start: int, end: int) -> tuple[_Span, ...]:
        """Returns the parts of the source that text[start:end] comes from, without what lies between them.

        Between them are markup that a reader does not see, addresses of links, comments and, where the words
        of a drawing are put together, other words of the drawing.
        """
        return _united(zip(self.starts[start:end], self.ends[start:end]))


@dataclasses.dataclass(frozen=True)
class Place:
    """A place of an item in a source.

    Attributes:
        item: The item.
        pieces: Start and end of each part of the source that belongs to it, in source order.
    """

    item: pii_policy.Item
    pieces: tuple[_Span, ...]

    @property
    def start(self) -> int:
        return self.pieces[0][0]

    @property
    def end(self) -> int:
        """Where it ends; source[start:end] also holds what lies between the pieces."""
        return self.pieces[-1][1]

    def overlaps(self, other: Place) -> bool:
        return any(start < last and first < end for start, end in self.pieces for first, last in other.pieces)

    def is_inside(self, pieces: Sequence[_Span]) -> bool:
        """Returns whether each piece starts and ends in one of `pieces`. Markup may lie between those."""
        if self.start < pieces[0][0] or pieces[-1][1] < self.end:
            return False
        return all(
            any(first <= start < last for first, last in pieces) and any(first < end <= last for first, last in pieces)
            for start, end in self.pieces
        )


@dataclasses.dataclass(frozen=True)
class Pair:
    """Two signs in a source that belong together, such as "**" and "**" or a tag and its end.

    Attributes:
        kind: "tag", "code", "link" or "emphasis".
        opener: Start and end of the first sign.
        closer: Start and end of the second one.
    """

    kind: str
    opener: tuple[int, int]
    closer: tuple[int, int]


@dataclasses.dataclass(frozen=True)
class Embedded:
    """A file inside a text, in a data address.

    Attributes:
        media_type: Such as "image/svg+xml".
        data: The file; None when it is damaged.
        start: Where the address starts in the source.
        end: Where it ends.
    """

    media_type: str
    data: bytes | None
    start: int
    end: int


# --- Searching -----------------------------------------------------------------------------------


def find_places(policy: pii_policy.Policy, readings: Iterable[Reading]) -> list[Place]:
    """Finds every item in the readings of one source, also where it runs over two blocks.

    Returns:
        The places in source order. Places of one item never overlap each other, but those of two items may.
    """
    allowed: list[tuple[_Span, ...]] = []
    found: list[Place] = []
    for reading in map(_normalized, _with_decoded_addresses(readings)):
        # A phrase may run over a line break. A number or a pattern may not, or columns of
        # numbers would become card numbers.
        phrases = _SPACE.sub(" ", reading.text)
        lines = reading.text.replace(BREAK, "\n")
        allowed += [reading.pieces(*span) for span in pii_policy.allowed_spans(policy, phrases)]
        hits = [hit for hit in pii_policy.find(policy, phrases) if "values" in hit.item.fields]
        if not reading.phrases_only:
            hits += [hit for hit in pii_policy.find(policy, lines) if "values" not in hit.item.fields]
        found += [_place(reading, hit) for hit in hits]
    return _united_places(place for place in found if not any(place.is_inside(pieces) for pieces in allowed))


def find_in_blocks(policy: pii_policy.Policy, readings: Iterable[Reading], borders: Sequence[int]) -> list[Place]:
    """Finds every item in each block alone, as if no other block were there.

    facts.json holds each block as one line of text, so a line break in a block is a space.

    Args:
        policy: The matrix.
        readings: The readings of one source; all keep its order.
        borders: Positions in the source where a block starts or ends, in order. `block_borders` gives them.
    """
    allowed: list[tuple[_Span, ...]] = []
    found: list[Place] = []
    known: dict[str, tuple[list[_Span], list[pii_policy.Hit]]] = {}  # Most readings show a block alike.
    for reading in map(_normalized, _with_decoded_addresses(readings)):
        for block in _blocks(reading, borders):
            text = _SPACE.sub(" ", block.text)
            if text not in known:
                known[text] = pii_policy.allowed_spans(policy, text), pii_policy.find(policy, text)
            allowed += [block.pieces(*span) for span in known[text][0]]
            found += [_place(block, hit) for hit in known[text][1]]
    return _united_places(place for place in found if not any(place.is_inside(pieces) for pieces in allowed))


def find_over_borders(policy: pii_policy.Policy, readings: Iterable[Reading], borders: Sequence[int]) -> list[Place]:
    """Finds the items that run over a border of two blocks."""
    return [
        place
        for place in find_places(policy, readings)
        if bisect.bisect_right(borders, place.start) < bisect.bisect_left(borders, place.end)
    ]


def _blocks(reading: Reading, borders: Sequence[int]) -> Iterator[Reading]:
    cuts = {bisect.bisect_left(reading.starts, border) for border in borders}
    cuts |= {side for match in re.finditer(BREAK, reading.text) for side in match.span()}
    for start, end in itertools.pairwise(sorted({0, *cuts, len(reading.text)})):
        if not reading.text[start:end].strip(f"{BREAK} \t\r\n"):
            continue
        yield reading.part(start, end)


def _place(reading: Reading, hit: pii_policy.Hit) -> Place:
    """Returns the place of a hit without the space around it. A pattern may take that, but it can part two blocks."""
    start, end = hit.start, hit.end
    text = reading.text[start:end].replace(BREAK, " ")
    if not text.isspace():
        start, end = start + len(text) - len(text.lstrip()), end - len(text) + len(text.rstrip())
    return Place(hit.item, reading.pieces(start, end))


def _united_places(found: Iterable[Place]) -> list[Place]:
    """Returns the places in source order, with those of one item that overlap put together."""
    places: list[Place] = []
    last: dict[str, list[Place]] = {}  # Item id to its places that can still overlap the next one.
    for place in sorted(found, key=lambda place: (place.start, place.end)):
        start = place.start
        apart: list[Place] = []
        for other in last.get(place.item.id, ()):
            if other.overlaps(place):
                place = Place(place.item, _united((*other.pieces, *place.pieces)))
            elif other.end <= start:
                places.append(other)
            else:
                apart.append(other)
        last[place.item.id] = [*apart, place]
    for others in last.values():
        places += others
    return sorted(places, key=lambda place: (place.start, place.end))


def _united(spans: Iterable[_Span]) -> tuple[_Span, ...]:
    """Returns the spans in order, with those that touch or overlap put together."""
    united: list[_Span] = []
    for start, end in sorted(spans):
        if united and start <= united[-1][1]:
            united[-1] = (united[-1][0], max(end, united[-1][1]))
        else:
            united.append((start, end))
    return tuple(united)


def _with_decoded_addresses(readings: Iterable[Reading]) -> Iterator[Reading]:
    for reading in readings:
        yield reading
        edits = list(_percent_edits(reading.text))
        if edits:
            yield reading.edited(edits)


def _percent_edits(text: str) -> Iterator[_Edit]:
    """Yields one edit for each character that is written as %XX, so that each keeps its own place."""
    for match in re.finditer(r"(?:%[0-9A-Fa-f]{2})+", text):
        try:
            decoded = urllib.parse.unquote(match.group(), errors="strict")
        except UnicodeDecodeError:
            continue
        start = match.start()
        for char in decoded:
            end = start + 3 * len(char.encode())
            yield start, end, char
            start = end


def _normalized(reading: Reading) -> Reading:
    """Does what pii_policy.as_read does, and keeps the places."""
    invisible = "".join(char for char in set(reading.text) if pii_policy.is_invisible(char))
    if invisible:
        reading = reading.edited(
            (*match.span(), "") for match in re.finditer(f"[{re.escape(invisible)}]+", reading.text)
        )
    reading = reading.edited(
        (*match.span(), pii_policy.one_gap(match.group())) for match in pii_policy.GAPS.finditer(reading.text)
    )
    if unicodedata.is_normalized("NFC", reading.text):
        return reading
    marks = "".join(char for char in set(reading.text) if unicodedata.combining(char) or "\u1160" <= char <= "\u11ff")
    letters = re.compile(f"[^{re.escape(marks)}][{re.escape(marks)}]*" if marks else ".", re.DOTALL)
    composed = ((match, unicodedata.normalize("NFC", match.group())) for match in letters.finditer(reading.text))
    return reading.edited((*match.span(), new) for match, new in composed if new != match.group())


# --- Reading Markdown, data and code -------------------------------------------------------------

# The end of a heading, which only stands after an empty line, and an empty line.
_BLOCK_ENDS = re.compile(r"(?:\A|(?<=\n\n)|(?<=---\n))#{1,6}[ \t][^\n\ufffc]*(\n)|(\n[ \t\r]*\n)")
_ESCAPES = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|([\"\\/bfnrt]))")
_ESCAPED = {"b": " ", "f": "\n", "n": "\n", "r": "\n", "t": "\t"}
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)[^\ufffc]*?(?<!`)(\1)(?!`)")
_LINK = re.compile(
    r"(!?\[)(?:[^\[\]\ufffc]|\[[^\[\]\ufffc]*\])*"
    r"(\](?:\((?:[^()\ufffc]|\([^()\ufffc]*\))*\)|\[[^\[\]\ufffc]*\]|\{[^{}\ufffc]*\}))"
)
_EMPHASIS = re.compile(r"\*+|_+|~+|\ufffc")

# How Pandoc reads the start of a line, with the extensions that kami-ko gives it.
_ITEM = re.compile(r"([ \t]*)(?:[-*+]|#\.|\(?(?:\d{1,9}|[a-z])\)|(?:\d{1,9}|[a-z])\.|[A-Z]\.(?=[ \t]{2}))(?:[ \t]+|\Z)")
_DEFINITION = re.compile(r" {0,3}[:~][ \t]+")
_NOTE = re.compile(r" {0,3}\[\^[^\]\s]+\]:[ \t]*")
_QUOTE = re.compile(r" {0,3}>[> \t]*")
_HEADING = re.compile(r"[ \t]*#{1,6}[ \t]+")
_HEADING_END = re.compile(r"[ \t]+#+[ \t\r]*\Z")
_UNDERLINE = re.compile(r"(?:=+|-+)\s*")
# A rule or a fence.
_LINE = re.compile(r"[ \t]*(?:([-*_])[ \t]*(?:\1[ \t]*){2,}|(?:`{3,}|~{3,}|:{3,}).*)\s*", re.DOTALL)
_LINE_OF_VERSE = re.compile(r"\|(?:[ \t]|\Z)")
_TABLE_RULE = re.compile(r"[ \t]*(?=[^|+]*[|+])[|+]?[ \t]*:?-+:?[ \t]*(?:[|+][ \t]*:?-+:?[ \t]*)*[|+]?\s*")
_GRID = re.compile(r"[ \t]*\+(?:[-=:]+\+)+\s*")
_CELL_BORDER = re.compile(r"(`+).*?\1|(\|)")  # Not in code.
_FIELD = re.compile(
    r"[ \t]*(?:(?:-[ \t]+)+(?:[\w.-]+:(?:[ \t]+|\Z))?|[\w.-]+:(?:[ \t]+|\Z)|-\Z)[\"']?(?:[|>][-+\d]*\s*\Z)?"
)
_FIELD_END = re.compile(r"[\"'][ \t\r]*\Z")
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\n(?:---|\.\.\.)(?=\s|\ufffc|\Z)", re.DOTALL)


def text_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of a text that may be Markdown, data or code: as it is written, and as a reader sees it."""
    for variant in plain_readings(_with_blocks_apart(text)):
        yield variant
        yield from markup_readings(variant, markdown=True)


def markdown_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of Markdown for Pandoc: what each of its parts says, read like a text without markup.

    How it is written is no reading: "**/home/me**에" would show an address that facts.json does not hold.
    """
    for part in markup_readings(text, markdown=True, with_marks=False):
        yield from plain_readings(part)


def plain_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of a text without markup: as it is written, and with its escapes resolved."""
    yield text
    if _ESCAPES.search(text.text):
        yield text.edited((*match.span(), _unescaped(match)) for match in _ESCAPES.finditer(text.text))


def _with_blocks_apart(text: Reading) -> Reading:
    return text.edited((*match.span(match.lastindex or 0), BREAK) for match in _BLOCK_ENDS.finditer(text.text))


def _unescaped(match: re.Match[str]) -> str:
    code, char = match.groups()
    return chr(int(code, 16)) if code else _ESCAPED.get(char, char)


def _without_markdown(text: Reading) -> tuple[Reading, Reading, list[Pair]]:
    """Returns Markdown without the signs that a reader does not see, only its addresses, and the pairs of its signs."""
    pairs: list[Pair] = []
    spans = list(_CODE_SPAN.finditer(text.text))
    pairs += [_pair(text, "code", match.span(1), match.span(2)) for match in spans]
    text = text.edited(edit for match in spans for edit in ((*match.span(1), ""), (*match.span(2), "")))

    # The alternative text of a picture is not part of the sentence around it.
    links = list(_LINK.finditer(text.text))
    ends = [0, *(match.end() for match in links)]
    between = zip(ends, [*(match.start(2) for match in links), len(text.text)])
    addresses = text.edited((start, end, BREAK) for start, end in between if start < end)
    pairs += [_pair(text, "link", match.span(1), match.span(2)) for match in links]
    text = text.edited(
        (*match.span(group), BREAK if match.group(1) == "![" else "") for match in links for group in (1, 2)
    )

    edits, emphasis = _emphasis_edits(text.text)
    pairs += [_pair(text, "emphasis", *spans) for spans in emphasis]
    return text.edited(edits), addresses, pairs


@dataclasses.dataclass
class _Outline:
    """Where the blocks of a Markdown text are, by positions in the text.

    Attributes:
        borders: Line breaks at which a block ends, and the borders of table cells.
        quotes: Signs at the start of the lines of a quote.
        marks: Other signs that are no part of a block: of headings, items, tables and fields.
    """

    borders: list[int] = dataclasses.field(default_factory=list)
    quotes: list[_Span] = dataclasses.field(default_factory=list)
    marks: list[_Span] = dataclasses.field(default_factory=list)


class _Outliner:
    """Follows the lines of a Markdown text as Pandoc does.

    In a paragraph, "#", ">" and "|" at the start of a line are text. Only an item of a list ends a paragraph
    without an empty line.
    """

    def __init__(self, text: Reading) -> None:
        self.outline = _Outline()
        front = _FRONT_MATTER.match(text.text)
        self._front_end = front.end() if front else 0
        # The line break of a <br> is longer in the source. The same item or cell goes on after it.
        shown = "".join(
            " " if char == "\n" and text.ends[index] - text.starts[index] > 1 else char
            for index, char in enumerate(text.text)
        )
        self._lines = list(re.finditer(r"([^\n\ufffc]*)([\n\ufffc]|\Z)", shown))
        self._paragraph = 0  # Lines of the open paragraph so far.
        self._in_list = self._in_quote = self._in_verse = self._in_table = self._was_table = False

    def read(self) -> _Outline:
        for index, line in enumerate(self._lines):
            follows = index > 0 and self._lines[index - 1][2] == "\n"
            if not follows:
                self._close()
                self._in_list = self._in_quote = False
            goes_on = self._field(index) if line.start() < self._front_end else self._line(index)
            if follows and not goes_on:
                self.outline.borders.append(line.start() - 1)
        self.outline.borders.sort()
        return self.outline

    def _close(self) -> None:
        self._paragraph = 0
        self._in_verse = self._in_table = False

    def _field(self, index: int) -> bool:
        """Reads a line of the front matter, and returns whether it goes on with the line before."""
        line = self._lines[index]
        mark = _FIELD.match(line[1])
        if not mark and line[1].strip() not in ("---", "..."):
            return True
        if mark:
            self.outline.marks.append((line.start(), line.start() + mark.end()))
        last = self._lines[index - 1] if index else None
        end = _FIELD_END.search(last[1]) if last else None
        if last and end:
            self._mark(last.start() + end.start(), last.start() + end.end())
        return False

    def _mark(self, start: int, end: int) -> None:
        if start < end and not (self.outline.marks and start < self.outline.marks[-1][1]):
            self.outline.marks.append((start, end))

    def _line(self, index: int) -> bool:
        """Reads a line, and returns whether it goes on with the paragraph before."""
        line = self._lines[index]
        position = line.start()
        if (self._in_quote or not self._paragraph) and (quote := _QUOTE.match(line[1])):
            self.outline.quotes.append((position, position + quote.end()))
            position += quote.end()
            self._in_quote = True
        text = line.string[position : line.end(1)]
        if not text.strip():
            self._close()
            return False
        if self._in_table and (text.lstrip().startswith("+") or "|" in text):
            self._row(position, text)
            return False
        if self._in_table:
            self._close()
            self._was_table = True
        if self._paragraph and not self._ends_paragraph(text):
            self._paragraph += 1
            if sign := self._in_verse and _LINE_OF_VERSE.match(text):
                self.outline.quotes.append((position, position + sign.end()))
            return True
        self._start(index, position)
        return False

    def _ends_paragraph(self, text: str) -> bool:
        if self._in_verse:
            return not _LINE_OF_VERSE.match(text) and not text[0].isspace()
        item = _ITEM.match(text)
        if item and (self._in_list or self._in_quote or len(item[1].expandtabs(4)) < 4):
            return True
        # A line with ":" parts paragraphs, but only the one after a single line is a definition.
        return bool(
            _DEFINITION.match(text)
            or (self._paragraph == 1 and _UNDERLINE.fullmatch(text))
            or text.lstrip().startswith("```")
        )

    def _start(self, index: int, position: int) -> None:
        """Reads a line at which a block starts."""
        end = self._lines[index].end(1)
        string = self._lines[index].string
        is_second = self._paragraph == 1
        after_table, self._was_table = self._was_table, False
        self._close()
        start = position
        below = self._lines[index + 1][1] if self._lines[index][2] == "\n" else ""
        if self._in_quote:
            below = _QUOTE.sub("", below, count=1)
        is_underlined = below and _UNDERLINE.fullmatch(below)  # Then "1." belongs to the heading.
        while position < end and not is_underlined:
            text = string[position:end]
            if _LINE.fullmatch(text) or (is_second and _UNDERLINE.fullmatch(text)):
                self._mark(start, end)
                return
            mark = _ITEM.match(text)
            self._in_list |= mark is not None
            if not mark:
                mark = _NOTE.match(text)
                self._in_list |= mark is not None
                mark = mark or (_DEFINITION.match(text) if is_second or after_table else None)
            if not mark and position > start:
                mark = _QUOTE.match(text)
            if not mark:
                break
            position += mark.end()
            is_second = after_table = False
        text = string[position:end]
        if heading := _HEADING.match(text):
            self._mark(start, position + heading.end())
            if tail := _HEADING_END.search(string, position + heading.end(), end):
                self._mark(*tail.span())
            return
        self._mark(start, position)
        if _GRID.fullmatch(text) or ("|" in text and _TABLE_RULE.fullmatch(below)):
            self._in_table = True
            self._row(position, text)
        elif text.strip():
            self._paragraph = 1
            if verse := _LINE_OF_VERSE.match(text):
                self._in_verse = True
                self.outline.quotes.append((position, position + verse.end()))

    def _row(self, position: int, text: str) -> None:
        if _GRID.fullmatch(text) or _TABLE_RULE.fullmatch(text):
            self._mark(position, position + len(text))
            return
        for border in _CELL_BORDER.finditer(text):
            if border[2]:
                self.outline.borders.append(position + border.start())
                self._mark(position + border.start(), position + border.end())


def _pair(text: Reading, kind: str, opener: tuple[int, int], closer: tuple[int, int]) -> Pair:
    return Pair(kind, text.source_span(*opener), text.source_span(*closer))


def _emphasis_edits(text: str) -> tuple[list[_Edit], list[tuple[tuple[int, int], tuple[int, int]]]]:
    """Removes the pairs of emphasis signs of each block.

    Returns:
        The edits, and where the two signs of each pair stand.
    """
    edits: list[_Edit] = []
    pairs: list[tuple[tuple[int, int], tuple[int, int]]] = []
    openers: dict[str, list[tuple[int, int]]] = {}
    for match in _EMPHASIS.finditer(text):
        start, end = match.span()
        if match.group() == BREAK:
            openers = {}
            continue
        before, after = text[start - 1 : start] or " ", text[end : end + 1] or " "
        in_word = match.group()[0] == "_"  # An underline inside a word is no emphasis.
        waiting = openers.setdefault(match.group()[0], [])
        if waiting and not before.isspace() and not (in_word and after.isalnum()):
            pairs.append((waiting.pop(), (start, end)))
            edits += [(*pairs[-1][0], ""), (start, end, "")]
        elif not after.isspace() and not (in_word and before.isalnum()):
            waiting.append((start, end))
    return sorted(edits), pairs


# --- Reading HTML and SVG ------------------------------------------------------------------------

# The limits keep the search fast in code, where "a<b" starts no tag. A longer tag is read as shown text.
_ATTRIBUTES = r"""(?:[^<>"']|"[^"]{0,20000}"|'[^']{0,20000}'){0,2000}"""
# A comment or script without an end is read as shown text, so that hidden parts never nest deeper than twice.
MARKUP = re.compile(
    rf"""<!--(?P<comment>.*?)-->
    |<!\[CDATA\[(?P<cdata>.*?)(?:\]\]>|\Z)
    |<(?P<holder>script|style)\b{_ATTRIBUTES}(?<!/)>(?P<code>.*?)(?=</(?P=holder))
    |</?(?P<tag>[A-Za-z][^\s/>]*)(?P<attributes>{_ATTRIBUTES}|[^<>]*)>
    |<!--
    |<[?!][^>]*>""",
    re.VERBOSE | re.DOTALL | re.IGNORECASE,
)
# Code and tags know no escapes. Pandoc also reads "\ " as a space and a backslash at the end of a line as a break.
_ESCAPED_SIGN = re.compile(
    rf"""\\(?:(?P<sign>[!-/:-@\[-`{{-~ ])|(?=\n|\ufffc|\Z))
    |(?P<fence>`+)(?!`)[^\ufffc]*?(?<!`)(?P=fence)(?!`)
    |`+
    |{MARKUP.pattern}""",
    MARKUP.flags,
)
# An escaped sign is read as a private character until all other signs are read, so that it is none of them.
_SIGN = 0xF0000
_SIGNS = {_SIGN + code: chr(code) for code in range(0x80)}
# Every other element is part of the line it stands in.
_BLOCKS = frozenset(
    "address article aside audio blockquote body button canvas caption center col colgroup dd desc details dialog"
    " dir div dl dt embed fieldset figcaption figure footer foreignobject form g h1 h2 h3 h4 h5 h6 head header hr"
    " html iframe image img input legend li link main map menu meta nav noscript object ol optgroup option p"
    " picture pre script section select source style summary svg table tbody td template text textarea tfoot th"
    " thead title tr ul video".split()
)
_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);")
_NEW_LINE = re.compile(r"\s(?:x|y|dy)\s*=")  # A <tspan> with a position of its own.


def markup_readings(text: Reading, *, markdown: bool = False, with_marks: bool = True) -> Iterator[Reading]:
    """Yields the readings of HTML or SVG: what it shows, its tags, its comments and its scripts.

    With `markdown` the first one is what it shows with the signs of blocks set apart. The one with these signs
    follows; `with_marks=False` keeps of it only the front matter, where "password: ..." needs the name of the field.
    """
    visible, tags, hidden, _ = _markup_parts(text, markdown=markdown)
    if markdown:
        # Once with the signs of headings, items, tables and fields set apart, so that a pattern finds a whole line.
        outline = _Outliner(visible).read()
        quotes = [(*span, "") for span in outline.quotes]
        bare = visible.edited(sorted([*quotes, *((*span, BREAK) for span in outline.marks)]))
        yield _finished(_without_markdown(bare)[0])
        visible, addresses, _ = _without_markdown(visible.edited(quotes))
        yield _finished(addresses)
        if not with_marks:
            front = _FRONT_MATTER.match(visible.text)
            visible = visible.part(0, front.end() if front else 0)
    yield _finished(visible)
    yield without_entities(tags)
    for part in hidden:
        yield from text_readings(part)


def paired_signs(text: Reading, *, markdown: bool) -> list[Pair]:
    """Finds the tags, and in Markdown also the other signs, that a reader does not see and that come in pairs."""
    visible, _, _, pairs = _markup_parts(text, markdown=markdown)
    if not markdown:
        return pairs
    quotes = _Outliner(visible).read().quotes
    return pairs + _without_markdown(visible.edited((*span, "") for span in quotes))[2]


def block_borders(text: Reading, *, markdown: bool) -> list[int]:
    """Returns the positions in the source where a block starts or ends, in order.

    Blocks are paragraphs, headings, items of lists, rows and cells of tables, and fields of the front matter.
    What runs over a border cannot be replaced without joining two of them.
    """
    visible = _markup_parts(text, markdown=markdown)[0]
    signs = [index for index, char in enumerate(visible.text) if char == BREAK]
    if markdown:
        signs += _Outliner(visible).read().borders
    return sorted({side for index in signs for side in visible.source_span(index, index + 1)})


def shown(text: Reading, *, markdown: bool) -> Reading:
    """Returns the reading in which a text looks as in the finished document."""
    return next(markup_readings(text, markdown=markdown))


def markup_spans(text: str) -> Iterator[tuple[str, int, int]]:
    """Yields what is no shown text in HTML or SVG: "tag", "comment", "cdata", "script" or "style", start and end."""
    for match in MARKUP.finditer(text):
        for kind in ("comment", "cdata"):
            if match[kind] is not None:
                yield kind, *match.span(kind)
                break
        else:
            if match["code"] is None:
                yield "tag", *match.span()
            else:
                yield "tag", match.start(), match.start("code")
                yield match["holder"].lower(), *match.span("code")


def _markup_parts(text: Reading, *, markdown: bool) -> tuple[Reading, Reading, list[Reading], list[Pair]]:
    """Returns what HTML or SVG shows, only its tags, its comments and scripts, and the pairs of its tags."""
    if markdown:
        text = _with_blocks_apart(text)
        text = text.edited(
            (*match.span(), chr(_SIGN + ord(match["sign"])) if match["sign"] else "")
            for match in _ESCAPED_SIGN.finditer(text.text)
            if match.group().startswith("\\")
        )
    shown: list[_Edit] = []
    tags: list[_Edit] = []  # Leaves only the tags.
    hidden: list[Reading] = []
    pairs: list[Pair] = []
    openers: dict[str, list[tuple[int, int]]] = {}
    position = 0
    for match in MARKUP.finditer(text.text):
        start, end = match.span()
        tag_end = end
        if match["comment"] is not None:
            hidden.append(text.part(*match.span("comment")))
            shown.append((start, end, ""))
            continue
        if match["cdata"] is not None:
            inner_start, inner_end = match.span("cdata")
            shown += [(start, inner_start, ""), (inner_end, end, "")]
            continue
        if match["code"] is not None:
            tag_end = match.start("code")
            hidden.append(text.part(tag_end, end))
            shown.append((start, end, BREAK))
        else:
            shown.append((start, end, _shown_for_tag(match)))
            if match["tag"]:
                waiting = openers.setdefault(match["tag"].lower(), [])
                if not match.group().startswith("</"):
                    if not match.group().endswith("/>"):
                        waiting.append((start, end))
                elif waiting:
                    pairs.append(_pair(text, "tag", waiting.pop(), (start, end)))
        if position < start:
            tags.append((position, start, BREAK))
        position = tag_end
    if position < len(text.text):
        tags.append((position, len(text.text), BREAK))
    return text.edited(shown), text.edited(tags), hidden, pairs


def _shown_for_tag(match: re.Match[str]) -> str:
    """Returns what a reader sees in the place of a tag: nothing, a line break or another block."""
    name = (match["tag"] or "").rpartition(":")[2].lower()
    if name in _BLOCKS:
        return BREAK
    if name == "br" or (name == "tspan" and _NEW_LINE.search(match["attributes"])):
        return "\n"
    return ""


def _finished(text: Reading) -> Reading:
    """Reads the entities, and then the escaped signs as what they are."""
    text = without_entities(text)
    return dataclasses.replace(text, text=text.text.translate(_SIGNS))


def without_entities(text: Reading) -> Reading:
    """Reads "&amp;" and the like as the characters that they stand for."""
    return text.edited((*match.span(), html.unescape(match.group())) for match in _ENTITY.finditer(text.text))


# --- What a text holds that is no text -----------------------------------------------------------

_DATA_ADDRESS = re.compile(
    r"""(?<!\w)data:(?P<type>[\w.+-]+/[\w.+-]+)(?:;[\w.+-]+=[^;,"'\s]*)*(?P<base64>;base64)?,""", re.IGNORECASE
)
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/=%]+|\\/)*")
_BASE64_IN_QUOTES = re.compile(r"(?:[A-Za-z0-9+/=%\s]+|\\/)*")
_ADDRESS_ENDS = {'"': re.compile('"'), "'": re.compile("'"), "(": re.compile(r"\)")}
_ADDRESS_END = re.compile(r"""[\s"'<>)]""")
# Numbers that draw a shape can look like card numbers, and names of XML vocabularies are no addresses.
_NOT_TEXT = re.compile(
    r"""(?<=\s)(?:d|points|viewBox|values|stroke-dasharray|[xy]|d[xy]|rotate|coords|key(?:Times|Splines|Points))
        \s*=\s*\\?(["'])[-+.,;\s\dACEHLMQSTVZ]*\\?\1
    |https?://(?:schemas\.(?:openxmlformats|microsoft)\.|www\.w3\.org/|purl\.org/)[^\s"'<>]*""",
    re.VERBOSE | re.IGNORECASE,
)


def is_vocabulary(address: str) -> bool:
    """Returns whether an address is the name of an XML vocabulary, which every such file holds."""
    return address.startswith("http") and _NOT_TEXT.fullmatch(address) is not None


def split_embedded(source: str) -> tuple[Reading, list[Embedded]]:
    """Reads a source without the files in its data addresses, and returns those files."""
    edits: list[_Edit] = []
    embedded: list[Embedded] = []
    position = 0
    while match := _DATA_ADDRESS.search(source, position):
        position = match.end()
        end = _address_end(source, match)
        payload = source[match.end() : end].strip()
        if payload:
            edits.append((match.start(), end, BREAK))
            embedded.append(Embedded(match["type"].lower(), _decoded(payload, match["base64"]), match.start(), end))
            position = end
    text = Reading.of(source).edited(edits)
    return text.edited((*match.span(), BREAK) for match in _NOT_TEXT.finditer(text.text)), embedded


def _address_end(source: str, match: re.Match[str]) -> int:
    opener = source[match.start() - 1 : match.start()]
    if match["base64"]:
        found = (_BASE64_IN_QUOTES if opener in ('"', "'") else _BASE64).match(source, match.end())
        return found.end() if found else match.end()
    found = _ADDRESS_ENDS.get(opener, _ADDRESS_END).search(source, match.end())
    return found.start() if found else len(source)


def _decoded(payload: str, is_base64: str | None) -> bytes | None:
    if not is_base64:
        return urllib.parse.unquote_to_bytes(html.unescape(payload))
    data = urllib.parse.unquote_to_bytes("".join(payload.replace("\\/", "/").split())).rstrip(b"=")
    try:
        return base64.b64decode(data + b"=" * (-len(data) % 4))
    except binascii.Error:
        return None
