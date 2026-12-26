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


def find_places(policy: pii_policy.Policy, readings: Iterable[Reading], borders: Sequence[int] = ()) -> list[Place]:
    """Finds every item in the readings of one source.

    Args:
        policy: The matrix.
        readings: The readings.
        borders: Positions in the source, in order, over which no place may run. `block_borders` gives them.

    Returns:
        The places in source order. Places of one item never overlap each other, but those of two items may.
    """
    allowed: list[tuple[_Span, ...]] = []
    found: list[Place] = []
    for reading in map(_normalized, _with_decoded_addresses(readings)):
        # A phrase may run over a line break. A number or a pattern may not, or columns of
        # numbers would become card numbers.
        phrases = re.sub(r"\s", " ", reading.text)
        lines = reading.text.replace(BREAK, "\n")
        allowed += [reading.pieces(*span) for span in pii_policy.allowed_spans(policy, phrases)]
        hits = [hit for hit in pii_policy.find(policy, phrases) if "values" in hit.item.fields]
        if not reading.phrases_only:
            others = [hit for hit in pii_policy.find(policy, lines) if "values" not in hit.item.fields]
            hits += others
            if borders:
                hits += _hits_within_blocks(policy, reading.text, others)
        found += [Place(hit.item, reading.pieces(*_without_space(lines, hit.start, hit.end))) for hit in hits]

    if borders:
        found = _within_borders(found, borders)
    return _united_places(place for place in found if not any(place.is_inside(pieces) for pieces in allowed))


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


def _hits_within_blocks(
    policy: pii_policy.Policy, text: str, hits: Iterable[pii_policy.Hit]
) -> Iterator[pii_policy.Hit]:
    """Yields what a hit that runs over several blocks hides: the hits of its item in each block alone."""
    for hit in hits:
        if BREAK not in text[hit.start : hit.end]:
            continue
        end = text.find(BREAK, hit.end)
        blocks = re.compile(f"[^{BREAK}]+").finditer(
            text, text.rfind(BREAK, 0, hit.start) + 1, len(text) if end < 0 else end
        )
        for block in blocks:
            for inner in pii_policy.find(policy, block.group()):
                if inner.item.id == hit.item.id:
                    yield pii_policy.Hit(hit.item, block.start() + inner.start, block.start() + inner.end)


def _within_borders(places: Iterable[Place], borders: Sequence[int]) -> list[Place]:
    """Leaves out the places that run over a border, and those that are only the start of such a place.

    Without its start, "Contact:" in one cell, the rest in the next cell would stay and nothing would find it.
    A phrase has no such rest.
    """
    within: list[Place] = []
    cut: set[tuple[str, int]] = set()
    for place in places:
        if bisect.bisect_right(borders, place.start) >= bisect.bisect_left(borders, place.end):
            within.append(place)
        elif "values" not in place.item.fields:
            cut.add((place.item.id, place.start))
    return [place for place in within if (place.item.id, place.start) not in cut]


def _without_space(text: str, start: int, end: int) -> _Span:
    """Leaves out the space around a hit. A pattern may take it, but it can hold two blocks apart."""
    hit = text[start:end]
    if hit.isspace():
        return start, end
    return start + len(hit) - len(hit.lstrip()), end - len(hit) + len(hit.rstrip())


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

_BLOCK_ENDS = re.compile(r"^#{1,6}[ \t][^\n]*(\n)|(\n[ \t\r]*\n)", re.MULTILINE)
_ESCAPES = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|([\"\\/bfnrt]))")
_ESCAPED = {"b": " ", "f": "\n", "n": "\n", "r": "\n", "t": "\t"}
_QUOTE_MARKS = re.compile(r"^[ \t]*>[> \t]*", re.MULTILINE)
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)[^\ufffc]*?(?<!`)(\1)(?!`)")
_LINK = re.compile(
    r"(!?\[)(?:[^\[\]\ufffc]|\[[^\[\]\ufffc]*\])*"
    r"(\](?:\((?:[^()\ufffc]|\([^()\ufffc]*\))*\)|\[[^\[\]\ufffc]*\]|\{[^{}\ufffc]*\}))"
)
# Pandoc also reads "\ " as a space and a backslash at the end of a line as a line break.
_EMPHASIS = re.compile(r"\\([!-/:-@\[-`{-~ \n])|\*+|_+|~+|\ufffc")

# The signs at the start and end of a line that are no part of it, and the borders of table cells.
_LINE_MARKS = re.compile(
    r"(?:^|(?<=\ufffc))[ \t]*(?:(?:[-*+:]|\d{1,9}[.)]|#{1,6}|\[\^[^\]\s]+\]:)[ \t]+|>[ \t]*)+"
    r"|[ \t]+#+[ \t]*(?=\n|\ufffc|\Z)|\|",
    re.MULTILINE,
)
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\n(?:---|\.\.\.)(?=\s|\ufffc|\Z)", re.DOTALL)
# A line that starts an item or a row, a line that is a block of its own, and the second line of a table.
_STARTS_ITEM = re.compile(r"[ \t>]*(?:[-*+:]|#\.|\(?\d{1,9}[.)]|\[\^[^\]\s]+\]:)[ \t]")
_STARTS_FIELD = re.compile(r"[ \t]*(?:-|[\w.-]+:)(?:\s|\Z)")
_IS_ALONE = re.compile(r"[ \t>]*(?:#{1,6}[ \t].*|\|.*)|[\W_]*", re.DOTALL)
_TABLE_RULE = re.compile(r"[ \t>]*(?=[^|+]*[|+])[|+]?[ \t]*:?-+:?[ \t]*(?:[|+][ \t]*:?-+:?[ \t]*)*[|+]?\s*")
_CELL_BORDER = re.compile(r"(`+).*?\1|\\.|(\|)")  # Not in code and not escaped.
_FRONT_MATTER_MARKS = re.compile(r"""^[ \t-]*(?:[\w.-]+:[ \t]+)?["']?|["']?[ \t]*$""", re.MULTILINE)


def text_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of Markdown, data or code: as it is written, and as a reader sees it."""
    for variant in plain_readings(_with_blocks_apart(text)):
        yield variant
        yield from markup_readings(variant, markdown=True)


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


def _without_markdown(text: Reading) -> tuple[Reading, list[Pair]]:
    """Takes away the signs of Markdown that a reader does not see, and returns those that belong together."""
    pairs: list[Pair] = []
    text = text.edited((*match.span(), "") for match in _QUOTE_MARKS.finditer(text.text))

    spans = list(_CODE_SPAN.finditer(text.text))
    pairs += [_pair(text, "code", match.span(1), match.span(2)) for match in spans]
    text = text.edited(edit for match in spans for edit in ((*match.span(1), ""), (*match.span(2), "")))

    # The alternative text of a picture is not part of the sentence around it.
    links = list(_LINK.finditer(text.text))
    pairs += [_pair(text, "link", match.span(1), match.span(2)) for match in links]
    text = text.edited(
        (*match.span(group), BREAK if match.group(1) == "![" else "") for match in links for group in (1, 2)
    )

    edits, emphasis = _emphasis_edits(text.text)
    pairs += [_pair(text, "emphasis", *spans) for spans in emphasis]
    return text.edited(edits), pairs


def _with_bare_lines(text: Reading) -> Reading:
    """Sets the signs of headings, lists, tables and front matter apart, so that a pattern finds a whole line."""
    front = _FRONT_MATTER.match(text.text)
    end = front.end() if front else 0
    edits = [match.span() for match in _FRONT_MATTER_MARKS.finditer(text.text, 0, end) if match.group()]
    edits += [match.span() for match in _LINE_MARKS.finditer(text.text, end)]
    return text.edited((*span, BREAK) for span in edits)


def _pair(text: Reading, kind: str, opener: tuple[int, int], closer: tuple[int, int]) -> Pair:
    return Pair(kind, text.source_span(*opener), text.source_span(*closer))


def _emphasis_edits(text: str) -> tuple[list[_Edit], list[tuple[tuple[int, int], tuple[int, int]]]]:
    """Removes the pairs of emphasis signs of each block, and the backslash of escaped signs.

    Returns:
        The edits, and where the two signs of each pair stand.
    """
    edits: list[_Edit] = []
    pairs: list[tuple[tuple[int, int], tuple[int, int]]] = []
    openers: dict[str, list[tuple[int, int]]] = {}
    for match in _EMPHASIS.finditer(text):
        start, end = match.span()
        if match.group(1):
            edits.append((start, end, match.group(1)))
            continue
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


def markup_readings(text: Reading, *, markdown: bool = False) -> Iterator[Reading]:
    """Yields the readings of HTML or SVG: what it shows, its tags, its comments and its scripts."""
    visible, tags, hidden, _ = _markup_parts(text)
    if markdown:
        visible = _without_markdown(visible)[0]
        yield without_entities(_with_bare_lines(visible))
    yield without_entities(visible)
    yield without_entities(tags)
    for part in hidden:
        yield from text_readings(part)


def paired_signs(text: Reading, *, markdown: bool) -> list[Pair]:
    """Finds the tags, and in Markdown also the other signs, that a reader does not see and that come in pairs."""
    visible, _, _, pairs = _markup_parts(_with_blocks_apart(text) if markdown else text)
    return pairs + _without_markdown(visible)[1] if markdown else pairs


def block_borders(text: Reading, *, markdown: bool) -> list[int]:
    """Returns the positions in the source where a block starts or ends, in order.

    Blocks are paragraphs, headings, items of lists, rows and cells of tables, and fields of the front matter.
    What runs over a border cannot be replaced without joining two of them.
    """
    visible = _markup_parts(_with_blocks_apart(text) if markdown else text)[0]
    signs = [index for index, char in enumerate(visible.text) if char == BREAK]
    if markdown:
        signs += _line_and_cell_borders(visible)
    return sorted({side for index in signs for side in visible.source_span(index, index + 1)})


def _line_and_cell_borders(text: Reading) -> Iterator[int]:
    """Yields the line breaks of Markdown at which a block ends, and the borders of table cells."""
    front = _FRONT_MATTER.match(text.text)
    # The line break of a <br> is longer in the source. The same item or cell goes on after it.
    shown = "".join(
        " " if char == "\n" and text.ends[index] - text.starts[index] > 1 else char
        for index, char in enumerate(text.text)
    )
    lines = list(re.finditer(r"([^\n\ufffc]*)([\n\ufffc]|\Z)", shown))
    was_alone = is_table = False
    for index, line in enumerate(lines):
        follows = index > 0 and lines[index - 1][2] == "\n"
        is_head = "|" in line[1] and line[2] == "\n" and _TABLE_RULE.fullmatch(lines[index + 1][1])
        is_table = bool(is_head or _TABLE_RULE.fullmatch(line[1]) or (is_table and follows and "|" in line[1]))
        is_alone = is_table or _IS_ALONE.fullmatch(line[1]) is not None
        starts = _STARTS_FIELD if front and line.start() < front.end() else _STARTS_ITEM
        if follows and (was_alone or is_alone or starts.match(line[1])):
            yield line.start() - 1
        if is_table or line[1].lstrip(" \t>").startswith("|"):
            yield from (border.start(2) + line.start() for border in _CELL_BORDER.finditer(line[1]) if border[2])
        was_alone = is_alone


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


def _markup_parts(text: Reading) -> tuple[Reading, Reading, list[Reading], list[Pair]]:
    """Returns what HTML or SVG shows, only its tags, its comments and scripts, and the pairs of its tags."""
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
