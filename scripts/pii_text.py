"""Find the items of a PII matrix in HTML, SVG and other text, as a reader sees it.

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
    return united_places(place for place in found if not any(place.is_inside(pieces) for pieces in allowed))


def find_in_blocks(policy: pii_policy.Policy, readings: Iterable[Reading], borders: Sequence[int]) -> list[Place]:
    """Finds every item in each block alone, as if no other block were there.

    facts.json holds each block as one line of text, so a line break in a block is a space.

    Args:
        policy: The matrix.
        readings: The readings of one source; all keep its order.
        borders: Positions in the source where a block starts or ends, in order.
    """
    allowed: list[tuple[_Span, ...]] = []
    found: list[Place] = []
    for reading in map(_normalized, _with_decoded_addresses(readings)):
        for block in _blocks(reading, borders):
            text = _SPACE.sub(" ", block.text)
            allowed += [block.pieces(*span) for span in pii_policy.allowed_spans(policy, text)]
            found += [_place(block, hit) for hit in pii_policy.find(policy, text)]
    return united_places(place for place in found if not any(place.is_inside(pieces) for pieces in allowed))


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


def united_places(found: Iterable[Place]) -> list[Place]:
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


# --- Reading data, code and Markdown -------------------------------------------------------------

# Pandoc makes the first ones of the second ones.
TYPED = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u2013": "--", "\u2014": "---"}
_TYPED = re.compile(f"[{''.join(TYPED)}]")
_ESCAPES = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|([\"\\/bfnrt]))")
_ESCAPED = {"b": " ", "f": "\n", "n": "\n", "r": "\n", "t": "\t"}
_EMPTY_LINE = re.compile(r"\n[ \t\r]*\n")
# The signs of Markdown that part texts, and those inside of a text.
_SIGNS = re.compile(
    r"""(?P<border>^[ \t>]*(?:(?:[-*+]|\d+[.)]|\#{1,6})[ \t]+)+ | [ \t]+\#+[ \t]*$ | \|
        | ^[\w.-]+:[ \t]+["']? | ["'][ \t]*$)
    | ^[ \t>]+ | [*`]+(?=\S) | (?<=\S)[*`]+ | ~~+ | (?<!\w)_+ | _+(?!\w)
    | !?\[ | \](?:\([^()\n]*\)|\[[^\[\]\n]*\])? | \\(?=[!-/:-@\[-`{-~\s])""",
    re.VERBOSE | re.MULTILINE,
)


def text_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of a text that may be Markdown, data or code: as it is written, and as a reader may see it.

    They are for a check, which has no Pandoc and any kind of file. It drops all that may be a sign of Markdown: a
    false alarm is seen, a missed item is not. pii_markdown finds what is replaced.
    """
    text = text.edited((*match.span(), f"\n{BREAK}\n") for match in _EMPTY_LINE.finditer(text.text))
    for variant in plain_readings(text):
        yield variant
        visible, *others = markup_readings(variant)
        yield visible
        yield visible.edited((*sign.span(), BREAK if sign["border"] else "") for sign in _SIGNS.finditer(visible.text))
        yield from others


def plain_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of a text without markup: as it is, with its escapes resolved, and as it was typed."""
    yield text
    if _ESCAPES.search(text.text):
        yield text.edited((*match.span(), _unescaped(match)) for match in _ESCAPES.finditer(text.text))
    if _TYPED.search(text.text):
        yield text.edited((*match.span(), TYPED[match.group()]) for match in _TYPED.finditer(text.text))


def _unescaped(match: re.Match[str]) -> str:
    code, char = match.groups()
    return chr(int(code, 16)) if code else _ESCAPED.get(char, char)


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


def markup_readings(text: Reading) -> Iterator[Reading]:
    """Yields the readings of HTML or SVG: what it shows, its tags, its comments and its scripts."""
    visible, tags, hidden, _ = _markup_parts(text)
    yield without_entities(visible)
    yield without_entities(tags)
    for part in hidden:
        yield from text_readings(part)


def tag_pairs(text: Reading) -> list[tuple[_Span, _Span]]:
    """Returns where the tags of HTML or SVG that belong together stand in the source."""
    return _markup_parts(text)[3]


def block_borders(text: Reading) -> list[int]:
    """Returns the positions in the source of HTML or SVG where a block starts or ends, in order.

    What runs over a border cannot be replaced without joining two blocks.
    """
    visible = _markup_parts(text)[0]
    signs = [index for index, char in enumerate(visible.text) if char == BREAK]
    return sorted({side for index in signs for side in visible.source_span(index, index + 1)})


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


def _markup_parts(text: Reading) -> tuple[Reading, Reading, list[Reading], list[tuple[_Span, _Span]]]:
    """Returns what HTML or SVG shows, only its tags, its comments and scripts, and the pairs of its tags."""
    shown: list[_Edit] = []
    tags: list[_Edit] = []  # Leaves only the tags.
    hidden: list[Reading] = []
    pairs: list[tuple[_Span, _Span]] = []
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
            shown.append((start, end, shown_for_tag(match)))
            if match["tag"]:
                waiting = openers.setdefault(match["tag"].lower(), [])
                if not match.group().startswith("</"):
                    if not match.group().endswith("/>"):
                        waiting.append((start, end))
                elif waiting:
                    pairs.append((text.source_span(*waiting.pop()), text.source_span(start, end)))
        if position < start:
            tags.append((position, start, BREAK))
        position = tag_end
    if position < len(text.text):
        tags.append((position, len(text.text), BREAK))
    return text.edited(shown), text.edited(tags), hidden, pairs


def shown_for_tag(match: re.Match[str]) -> str:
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
