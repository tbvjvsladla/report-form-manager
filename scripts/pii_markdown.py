"""Find the texts of a Markdown document in its source, and replace parts of them.

Pandoc alone decides what the document says: `Page.units` are its texts as the Pandoc of kami-ko reads them. Where
a part of one stands in the source is guessed generously, with any signs, tags and references between its
characters. Marks inside all guesses, read by Pandoc again, tell in which text and where each guess lies. The
changed source is read once more and must say what was asked for.
"""
from __future__ import annotations

import dataclasses
import difflib
import functools
import html.entities
import html.parser
import itertools
import json
import os
import re
import subprocess
import urllib.parse
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from typing import Any

import pii_policy
import pii_text

_Span = tuple[int, int]
_Edit = tuple[int, int, str]  # Start and end in a text, and what takes the place.
_Spot = tuple[int, int]  # Number of a unit, and a position in its text.
_Element = tuple[int, str]  # Number and kind.
_Path = tuple[_Element, ...]  # The elements around a character, from the outside.

# As `build` in rust/kami-ko/src/report.rs calls it. Another set of extensions would be another document.
_FORMAT = "markdown+tex_math_dollars+tex_math_single_backslash+raw_tex+lists_without_preceding_blankline"
_TEXTS = {"Space": " ", "SoftBreak": " ", "LineBreak": "\n"}
_QUOTES = {"DoubleQuote": "“”", "SingleQuote": "‘’"}
_INLINES = {"Str", "Emph", "Strong", "Strikeout", "Superscript", "Subscript", "Underline", "SmallCaps", "Quoted"}
_INLINES |= {"Cite", "Code", "Math", "RawInline", "Link", "Image", "Note", "Span", *_TEXTS}
_INLINE_TYPES = {"AuthorInText", "NormalCitation", "SuppressAuthor", "InlineMath", "DisplayMath", *_QUOTES}
SHOWN = ("text", "code")
FOLLOWING = ("anchor", "automatic")  # Pandoc makes them of a text, unless they are written on their own.


@dataclasses.dataclass(frozen=True)
class Unit:
    """One text of a document. Texts of other units never belong to the same sentence.

    Attributes:
        kind: "text" and "code" are shown. "html", "tex", "address" of a link, "picture" for the address of one,
            "automatic" for the address in <...>, "anchor" for the name of a part that links can open, "name" for
            the class of an element, and "value" of an attribute or the title of a link are not.
        text: The text. A formula or picture in it stands between two pii_text.BREAK.
        around: For each character of a "text", the elements around it.
        classes: The classes of a code block in lower case.
        label: The name of a field or an attribute with its sign, such as "title: ".
        is_field: Whether it is a value of the front matter in one piece.
    """

    kind: str
    text: str
    around: Sequence[_Path] = ()
    classes: frozenset[str] = frozenset()
    label: str = ""
    is_field: bool = False

    def readings(self) -> list[pii_text.Reading]:
        """Returns the readings of the text without its data addresses, and with the label if there is one."""
        reading = pii_text.Reading.of(self.text)
        if self.kind not in SHOWN:
            reading, _ = pii_text.split_embedded(self.text)
        readings = list(pii_text.plain_readings(reading))
        if self.label:  # "password: ..." needs the name of the field, which has no place in the text.
            none = [0] * len(self.label)
            readings.append(
                pii_text.Reading(self.label + reading.text, [*none, *reading.starts], [*none, *reading.ends])
            )
        return readings


@dataclasses.dataclass(frozen=True)
class Change:
    """A part of a unit that gets another text.

    Attributes:
        unit: The number of the unit.
        start: Where the part starts in the text of the unit.
        end: Where it ends.
        new: The text to show.
        is_written: Whether `new` is already in the syntax of its place.
        item: The item that is replaced; None for what has to change with others.
    """

    unit: int
    start: int
    end: int
    new: str
    is_written: bool = False
    item: pii_policy.Item | None = None


class _Document:
    """What Pandoc reads in Markdown.

    Attributes:
        units: The texts, in the order of the document.
        tree: The output of Pandoc without what follows from the length or the words of a line: the widths of
            columns and the names of headings.
    """

    def __init__(self, pandoc: str, source: str, marks: re.Pattern[str] | None = None) -> None:
        """Reads Markdown, in which `marks` may stand that are no part of it.

        Raises:
            ValueError: Pandoc refuses it, for example for its front matter.
        """
        self._marks = marks
        # A mark inside "Ltd." would end the abbreviation, after which Pandoc writes another kind of space.
        command = [pandoc, "-f", _FORMAT, "-t", "json", "--abbreviations", os.devnull]
        done = subprocess.run(command, input=source.encode(), capture_output=True, check=False)
        if done.returncode != 0:
            raise ValueError(f"Pandoc cannot read the Markdown: {done.stderr.decode(errors='replace').strip()}")
        output = done.stdout.decode()
        self.tree = re.sub(r'\{"t":"ColWidth[^{}]*\}|(?<="Header","c":\[\d,\[)"[^"]*"', "", output)
        self.units: list[Unit] = []
        self._numbers = itertools.count()
        tree = json.loads(output)
        self._field({"t": "MetaMap", "c": tree["meta"]}, "")
        self._block(tree["blocks"])

    def blocks(self) -> list[tuple[str, str]]:
        """Returns the kinds of the blocks, with the level of a heading and the first number of a list."""
        kinds = re.findall(r'\{"t":"(\w+)"(?:,"c":\[+(\d+))?', self.tree)
        return [(kind, number) for kind, number in kinds if kind not in _INLINES | _INLINE_TYPES]

    def _field(self, value: Mapping[str, Any], name: str) -> None:
        kind, content = value["t"], value.get("c")
        if kind == "MetaMap":
            for key, item in content.items():
                self._field(item, key)
        elif kind == "MetaList":
            for item in content:
                self._field(item, "")
        elif kind == "MetaBlocks":
            self._block(content)
        elif kind != "MetaBool":
            nodes = [{"t": "Str", "c": content}] if kind == "MetaString" else content
            self._line(nodes, label=f"{name}: " if name else "", is_field=True)

    def _block(self, node: Any) -> None:
        if isinstance(node, dict):
            kind, content = node["t"], node.get("c")
            if kind == "CodeBlock":
                self._attributes(content[0])
                self.units.append(Unit("code", content[1], classes=frozenset(name.lower() for name in content[0][1])))
            elif kind == "RawBlock":
                self._raw(content)
            elif kind == "LineBlock":
                self._line([node for line in content for node in (*line, {"t": "LineBreak"})][:-1])
            else:
                self._block(content)
        elif isinstance(node, list):
            if len(node) == 3 and isinstance(node[0], str) and isinstance(node[1], list):
                self._attributes(node)
            elif node and all(isinstance(child, dict) and child["t"] in _INLINES for child in node):
                self._line(node)
            else:
                for child in node:
                    self._block(child)

    def _attributes(self, attributes: Sequence[Any]) -> None:
        identifier, classes, values = attributes
        self.units += [Unit("anchor", name) for name in (identifier,) if name]
        self.units += [Unit("name", name) for name in classes]
        self.units += [Unit("value", value, label=f"{key}=") for key, value in values]

    def _raw(self, content: Sequence[str]) -> None:
        is_html = content[0].startswith("html")
        self.units.append(Unit("html" if is_html else "tex", content[1]))
        if is_html:
            links = _HtmlLinks(self._without_marks)
            links.feed(content[1])
            self.units += links.units

    def _without_marks(self, text: str) -> str:
        return self._marks.sub("", text) if self._marks else text

    def _line(self, nodes: Sequence[Any], *, label: str = "", is_field: bool = False) -> None:
        """Adds the unit of a run of inline elements, and after it the units that these hold."""
        number = len(self.units)
        self.units.append(Unit("text", ""))
        shown: list[tuple[str, _Path]] = []
        self._read(nodes, (), shown)
        text = "".join(text for text, _ in shown)
        around = [path for text, path in shown for _ in text]
        self.units[number] = Unit("text", text, around, label=label, is_field=is_field)

    def _read(self, nodes: Sequence[Any], path: _Path, shown: list[tuple[str, _Path]]) -> None:
        for index, node in enumerate(nodes):
            kind, content = node["t"], node.get("c")
            inside = (*path, (next(self._numbers), kind))
            if kind in ("Code", "Link", "Image", "Span"):
                self._attributes(content[0])
            is_automatic = kind == "Link" and {"uri", "email"} & set(content[0][1])
            if is_automatic:
                inside = (*path, (next(self._numbers), "automatic"))
            if kind in ("Link", "Image"):
                name = "picture" if kind == "Image" else "automatic" if is_automatic else "address"
                address = urllib.parse.unquote(content[2][0]) if is_automatic else content[2][0]
                self.units += [Unit(name, address), Unit("value", content[2][1])]

            if kind == "Str" or kind in _TEXTS:
                shown.append((_TEXTS.get(kind, content), path))
            elif kind == "Code":
                shown.append((content[1], inside))
            elif kind == "Math":  # facts.json parts the sentence there.
                shown += [(pii_text.BREAK, path), (content[1], inside), (pii_text.BREAK, path)]
            elif kind == "Image":  # Its alternative text is not part of the sentence around it.
                shown.append((pii_text.BREAK, path))
                self._line(content[1])
            elif kind == "Note":
                self._block(content)
            elif kind == "RawInline":
                self._raw(content)
                path = self._read_tag(content[1], nodes[index + 1 :], path, shown)
            elif kind == "Quoted":
                opener, closer = _QUOTES[content[0]["t"]]
                self._read([{"t": "Str", "c": opener}, *content[1], {"t": "Str", "c": closer}], path, shown)
            elif kind == "Cite":
                self._read(content[1], path, shown)
            else:
                self._read(content[1] if kind in ("Link", "Span") else content, inside, shown)

    def _read_tag(self, raw: str, rest: Sequence[Any], path: _Path, shown: list[tuple[str, _Path]]) -> _Path:
        """Adds what an inline tag shows, and returns the elements around the text behind it."""
        raw = self._without_marks(raw)
        tag = pii_text.MARKUP.fullmatch(raw)
        if not tag or not tag["tag"]:
            return path
        shown.append((pii_text.shown_for_tag(tag), path))
        closer = f"</{tag['tag']}>"
        if raw == closer and path and path[-1][1] == closer:
            return path[:-1]
        if any(later.get("c") == ["html", closer] for later in rest):
            return (*path, (next(self._numbers), closer))
        return path


class _HtmlLinks(html.parser.HTMLParser):
    """Collects the units for the names of parts, and for the links to them, in raw HTML."""

    def __init__(self, without_marks: Callable[[str], str]) -> None:
        super().__init__()
        self.units: list[Unit] = []
        self._without_marks = without_marks

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            name = self._without_marks(key)
            if value and (name == "id" or (tag, name) == ("a", "name")):
                self.units.append(Unit("anchor", value))
            elif value and name == "href" and value.startswith("#"):
                self.units.append(Unit("address", value))


# What can stand between two characters of a text that Pandoc shows side by side.
_SIGN = re.compile(
    r"""<!--.*?--> | <(?=[^<>\s]*[:@][^<>\s]*>) | </?[A-Za-z][^<>]*> | >
    | (?P<note>\[\^[^\]\s]+\] | \^\[(?:[^\[\]]|\[[^\[\]]*\])*\])
    | !?\[ | \](?:\((?:[^()\n]|\([^()\n]*\))*\)|\[[^\[\]\n]*\])?(?:\{[^{}\n]*\})?
    | `+(?:\{[^{}\n]*\})? | ([*_~^])\2* | \$+ | \\(?:[A-Za-z]+(?:\{[^{}]*\})*)?""",
    re.VERBOSE | re.DOTALL,
)
_SIGNS_BEFORE = re.compile(r"(?:<[A-Za-z][^<>]*>|!?\[|[*_~^`])+\Z")
_SIGNS_AFTER = re.compile(r"(?:[*_~^`]|\](?:\([^()\s]*\))?)*")
_QUOTED = re.compile(r'["\\]')  # What needs a backslash in a quoted value of YAML.
_SPACE = r"(?:\\?\s|\\(?=\r?\n)|<br\b[^<>]*>|&(?:nbsp|\#(?:9|10|13|32|160|[xX](?:9|20|[aAdD]0?)));)+"
_GAPS = (re.compile(_SPACE), re.compile(rf"{_SPACE}(?:[>|][ \t]*)+"))
_TOKEN = re.compile(r"%[0-9A-Fa-f]{2}|\s+|.", re.DOTALL)
_LETTER = re.compile(r"%[0-9A-Fa-f]{2}|[^\W_]")


def _between_letters(text: str) -> _Span:
    """Returns the positions behind the first letter or digit and in front of the last, where no sign is touched."""
    found = [match.span() for match in _LETTER.finditer(text)] or [(0, 1), (len(text) - 1, len(text))]
    return found[0][1], found[-1][0]


@dataclasses.dataclass(frozen=True)
class _Guess:
    """A place in the source that may show a text.

    Attributes:
        chunks: For each character of the text, where it stands in the source. Of neighbouring spaces and of
            "%20", only the first character has a place.
        marks: Where two marks go in the source: behind the first letter and in front of the last one.
    """

    chunks: tuple[_Span, ...]
    marks: _Span

    def length(self) -> int:
        return self.chunks[-1][1] - self.chunks[0][0]


@functools.cache
def _names_of_references() -> Mapping[str, list[str]]:
    names: dict[str, list[str]] = defaultdict(list)
    for name, char in html.entities.html5.items():
        names[char].append(name.rstrip(";"))
    return names


@functools.lru_cache(maxsize=4096)
def _ways_to_write(token: str) -> Sequence[re.Pattern[str]]:
    """Returns how a character or gap can be written, the most likely way last."""
    if token.isspace():
        return _GAPS
    char = urllib.parse.unquote(token) if len(token) == 3 else token
    names = "".join(f"|{name}" for name in _names_of_references().get(char, ()))
    reference = rf"&(?:\#0*{ord(char[0])}|\#[xX]0*(?i:{ord(char[0]):x}){names});"
    typed = f"|{re.escape(pii_text.TYPED[char])}" if char in pii_text.TYPED else ""
    ways = [reference, f"{re.escape(token)}|{re.escape(char)}{typed}"]
    if not char.isalnum():
        ways.append(rf"\\{re.escape(char)}")
    return [re.compile(way) for way in ways]


def _guesses(source: str, text: str) -> Iterator[_Guess]:
    """Yields every place of the source that may show a text."""
    first, last = _between_letters(text)
    tokens = {match.start(): match.group() for match in _TOKEN.finditer(text)}
    for opener in itertools.chain.from_iterable(way.finditer(source) for way in _ways_to_write(tokens[0])):
        waiting: list[tuple[int, tuple[_Span, ...]]] = [(opener.start(), ())]
        known = set()
        while waiting:
            position, chunks = waiting.pop()
            if len(chunks) == len(text):
                yield _Guess(chunks, (chunks[first - 1][1], chunks[last][0]))
                break
            if (position, len(chunks)) in known:
                continue
            known.add((position, len(chunks)))
            token = tokens[len(chunks)]
            sign = _SIGN.match(source, position)
            if not sign and chunks and text[len(chunks) - 1].isspace():
                sign = _GAPS[0].match(source, position)
            if chunks and sign:  # What is added last is tried first.
                waiting.append((sign.end(), chunks))
            for way in _ways_to_write(token):
                if found := way.match(source, position):
                    rest = [(found.end(), found.end())] * (len(token) - 1)
                    waiting.append((found.end(), (*chunks, found.span(), *rest)))


class Page:
    """A Markdown source with the units that Pandoc reads in it."""

    def __init__(self, pandoc: str, source: str) -> None:
        """Reads the source.

        Raises:
            ValueError: Pandoc refuses it.
        """
        self.source = source
        self._pandoc = pandoc
        self._document = _Document(pandoc, source)
        self.units: Sequence[Unit] = self._document.units
        # Small letters, as Pandoc writes names of headings, and none that the document has.
        known = "\n".join([source, *(unit.text for unit in self.units)]).lower()
        self._mark = "qz"
        while self._mark in known:
            self._mark += "z"
        self._marks = re.compile(rf"{self._mark}(\d+)([az])q")
        self._guessed: dict[str, list[_Guess]] = {}
        # For each pair of marks, where Pandoc shows the first and the second one. Pairs that do harm are missing.
        self._landings: dict[_Span, tuple[set[_Spot], set[_Spot]]] = {}

    def locate(self, parts: Iterable[tuple[int, int, int]], places: Iterable[_Span] = ()) -> None:
        """Finds parts of units (number, start, end) in the source, and places of the source in the units."""
        texts = {}
        for number, start, end in parts:
            unit = self.units[number]
            texts[unit.text[start:end]] = None
            if unit.is_field or unit.label:  # `_quoted_field` and `_quoted_attribute` need the whole value.
                texts[unit.text] = None
        for text in texts:
            if text not in self._guessed:
                # "[[A]](...)" offers two signs for the first one of "[A]". The nearest one is meant.
                self._guessed[text] = sorted(_guesses(self.source, text), key=_Guess.length)
        marks = {guess.marks for guesses in self._guessed.values() for guess in guesses}
        marks |= {self._marks_in(place) for place in places}
        left = sorted(marks - self._landings.keys())
        # A mark in what is no text, such as the label of a link, changes the document and is left out. The
        # first round may blame a good one as well, so the second one asks for the blamed ones from the other end.
        for backwards in (False, True):
            waiting, left = left, []
            while waiting and (harmful := self._harmful(waiting, backwards=backwards)):
                left += harmful
                waiting = [pair for pair in waiting if pair not in harmful]
            left.sort()

    def _marks_in(self, place: _Span) -> _Span:
        first, last = _between_letters(self.source[slice(*place)])
        return place[0] + first, place[0] + last

    def _harmful(self, marks: Sequence[_Span], *, backwards: bool) -> Collection[_Span]:
        """Records where Pandoc shows some pairs of marks, or returns the pairs that seem to change the document."""
        half = marks[: (len(marks) + 1) // 2]
        named = ((at, f"{n}{side}") for n, pair in enumerate(marks) for side, at in zip("az", pair))
        edits = [(at, at, f"{self._mark}{name}q") for at, name in named]
        try:
            document = _Document(self._pandoc, edited(self.source, edits), self._marks)
        except ValueError:
            return half
        found: dict[_Span, tuple[set[_Spot], set[_Spot]]] = {pair: (set(), set()) for pair in marks}
        for number, unit in enumerate(document.units):
            length = 0
            for mark in self._marks.finditer(unit.text):
                found[marks[int(mark[1])]]["az".index(mark[2])].add((number, mark.start() - length))
                length += len(mark[0])
        if self._marks.sub("", document.tree) == self._document.tree:
            self._landings |= found
            return []

        # Such a mark is in a text that the document did not show before, or nowhere.
        unseen = {pair for pair in marks if not any(found[pair])}
        spots = sorted((*spot, pair) for pair in marks for side in found[pair] for spot in side)
        old = [unit.text for unit in self.units if unit.kind == "text"]
        added: set[_Span] = set()
        ends: set[_Span] = set()
        for number, text in zip([n for n, unit in enumerate(document.units) if unit.kind == "text"], old):
            new = self._marks.sub("", document.units[number].text)
            inside = [(position, pair) for unit, position, pair in spots if unit == number]
            if new != text and inside:
                kept = _kept(text, new, backwards=backwards)
                added |= {pair for position, pair in inside if position not in kept}
                ends.add(inside[-1 if backwards else 0][1])
        return (added or unseen if backwards else unseen or added) or ends or half

    def _place(self, unit: int, start: int, end: int) -> _Guess | None:
        text = self.units[unit].text[start:end]
        first, last = _between_letters(text)
        found = []
        for guess in self._guessed[text]:
            starts, ends = self._landings.get(guess.marks, ((), ()))
            if (unit, start + first) in starts and (unit, start + last) in ends:
                found.append(guess)
        around = self.units[unit].around
        is_code = not around or {"Code", "Math"} & {kind for _, kind in around[start]}
        escaped = [guess for guess in found if self._starts_with_backslash(guess, text)]
        plain = [guess for guess in found if guess not in escaped]
        return next(iter(plain + escaped if is_code else escaped + plain), None)

    def _starts_with_backslash(self, guess: _Guess, text: str) -> bool:
        return self.source[slice(*guess.chunks[0])] == f"\\{text[0]}"

    def line(self, position: int) -> str:
        return pii_text.line_at(self.source, position)

    def lines(self, text: str) -> str:
        """Returns the lines where a text, or at least its first word, may stand."""
        words = [text, *re.findall(r"\w+", text)[:1]]
        found = next((guesses for word in words if (guesses := list(_guesses(self.source, word)))), [])
        return ", ".join(dict.fromkeys(self.line(guess.marks[0]) for guess in found)) or "an unknown line"

    def span_of(self, unit: int, start: int, end: int) -> _Span | None:
        """Returns where a part that `locate` was asked for stands in the source, or None when that is not known."""
        guess = self._place(unit, start, end)
        return (guess.chunks[0][0], guess.chunks[-1][1]) if guess else None

    def line_of(self, unit: int, start: int, end: int) -> str:
        """Returns the line of a part that `locate` was asked for, or all lines that may be meant."""
        span = self.span_of(unit, start, end)
        return self.line(span[0]) if span else self.lines(self.units[unit].text[start:end])

    def ends_of(self, place: _Span) -> tuple[_Spot, _Spot] | None:
        """Returns the first and last letter of a place of the source as spots, or None when one is not shown."""
        starts, ends = self._landings.get(self._marks_in(place), ((), ()))
        if not starts or not ends:
            return None
        unit, after = min(starts)
        return (unit, after - 1), max(ends)

    def is_unseen(self, place: _Span) -> bool:
        """Returns whether no text of the document comes from a place, for example an unused link definition."""
        return self._landings.get(self._marks_in(place)) == (set(), set())

    def changed(
        self, changes: Iterable[Change], unseen: Mapping[_Edit, pii_policy.Item]
    ) -> tuple[str, list[tuple[pii_policy.Item | None, str]]]:
        """Returns the source with the changes, and the item and line of each place that was changed.

        Args:
            changes: Parts of units, which `locate` was asked for. Those of one unit do not overlap.
            unseen: Edits of the source where Pandoc shows nothing, each with its item. They are left out when
                Pandoc would show something.

        Raises:
            ValueError: A change cannot be written so that the document says it and is the same elsewhere.
        """
        places: dict[_Guess, Change] = {}  # Two texts can come from one place, such as an address and its text.
        lost: list[Change] = []
        for change in sorted(changes, key=lambda change: self.units[change.unit].kind not in SHOWN):
            guess = self._place(change.unit, change.start, change.end)
            if guess and all(self.units[number].kind == "anchor" for number, _ in self._landings[guess.marks][0]):
                places[guess] = change
            elif self.units[change.unit].kind not in FOLLOWING:
                if guess:
                    places.setdefault(guess, change)
                else:
                    lost.append(change)
        if lost:
            raise self._error("cannot be found in the source", lost)

        edits = {guess: self._edits(guess, change) for guess, change in places.items()}
        kept = _without_overlaps(itertools.chain(*edits.values()))
        done = [(places[guess].item, self.line(guess.chunks[0][0])) for guess in places if edits[guess][0] in kept]
        document = self._read(edited(self.source, kept), places.values())
        links = self._moved_links(document, places.values())
        if links:
            places = self._with_links(places, links)
            kept = _without_overlaps(itertools.chain(*itertools.starmap(self._edits, places.items())))
            document = self._read(edited(self.source, kept), places.values())
        self._check(document, places, links)
        if unseen:
            all_kept = _without_overlaps([*kept, *unseen])
            with_unseen = edited(self.source, all_kept)
            if _Document(self._pandoc, with_unseen).tree == document.tree:
                done += [(item, self.line(edit[0])) for edit, item in unseen.items() if edit in all_kept]
                return with_unseen, done
        return edited(self.source, kept), done

    def _read(self, new: str, changes: Iterable[Change]) -> _Document:
        try:
            return _Document(self._pandoc, new)
        except ValueError as exc:
            raise self._error(f"leave no valid document ({exc})", changes) from exc

    def _moved_links(self, document: _Document, changes: Iterable[Change]) -> list[Change]:
        """Returns the changes of the links that open a part of the document whose name is another one now."""
        old, new = ([unit.text for unit in units if unit.kind == "anchor"] for units in (self.units, document.units))
        if len(old) != len(new):
            raise self._error("change the parts of the document", changes)
        moved: dict[Change, int] = {}
        for number, unit in enumerate(self.units):
            name = urllib.parse.unquote(unit.text[1:])
            if unit.kind == "address" and unit.text.startswith("#") and name in old:
                part = old.index(name)  # Of two parts with one name a link opens the first.
                if new[part] != name or new.index(name) != part:
                    address = re.sub(r"[^\w.-]", lambda sign: percent(sign[0]), new[part])
                    moved[Change(number, 1, len(unit.text), address, is_written=True)] = part
        self.locate((link.unit, link.start, link.end) for link in moved)
        hidden = [link for link, part in moved.items() if new.index(new[part]) != part]
        if hidden:
            raise self._error("give another part of the document the name that a link opens", hidden)
        return list(moved)

    def _with_links(self, places: Mapping[_Guess, Change], links: Sequence[Change]) -> dict[_Guess, Change]:
        """Returns the places with whole addresses in place of the parts of these that were changed."""
        units = {link.unit for link in links}
        others = {
            guess: change
            for guess, change in places.items()
            if units.isdisjoint(unit for unit, _ in self._landings[guess.marks][0])
        }
        guesses = [self._place(link.unit, link.start, link.end) for link in links]
        return others | {guess: link for guess, link in zip(guesses, links) if guess}

    def _check(self, document: _Document, places: Mapping[_Guess, Change], links: Iterable[Change]) -> None:
        """Compares the changed document with what was asked for."""
        edits: dict[int, set[_Edit]] = defaultdict(set)
        for guess, change in places.items():
            first, _ = _between_letters(self.units[change.unit].text[change.start : change.end])
            for unit, after in self._landings[guess.marks][0]:
                start = after - first
                shown = change.new if change.is_written else _as_read(self.units[unit], change.new)
                edits[unit].add((start, start + change.end - change.start, shown))
        for link in links:
            edits[link.unit] = {(link.start, link.end, link.new)}
        wanted = [(unit.kind, _words(edited(unit.text, edits[number]))) for number, unit in enumerate(self.units)]
        found = [(unit.kind, _words(unit.text)) for unit in document.units]
        numbers = [number for number, (kind, text) in enumerate(wanted) if kind in SHOWN and text]
        others = [text for kind, text in found if kind in SHOWN and text]
        for number, text in itertools.zip_longest(numbers, others):
            if number is None or wanted[number][1] != text:
                near = [change for change in places.values() if change.unit == number]
                raise self._error("change the text around them", near or places.values())
        # A sign that is dropped takes its address or tag along, but the others stay in their order. Each "in"
        # reads on in `hidden`.
        hidden = (urllib.parse.unquote(text) for kind, text in wanted if kind not in (*SHOWN, "anchor"))
        is_same = all(urllib.parse.unquote(text) in hidden for kind, text in found if kind not in (*SHOWN, "anchor"))
        if not is_same or document.blocks() != self._document.blocks():
            raise self._error("change the parts of the document", places.values())

    def _error(self, reason: str, changes: Iterable[Change]) -> ValueError:
        lines = dict.fromkeys(
            f"{change.item.id.removeprefix('stand-in:') if change.item else 'an address'}"
            f" at {self.line_of(change.unit, change.start, change.end)}"
            for change in changes
        )
        return ValueError(f"The replacements of PII items {reason}; write the place in another way: {'; '.join(lines)}")

    def _edits(self, guess: _Guess, change: Change) -> list[_Edit]:
        """Returns the edits for one place; the first one writes the new text."""
        if any(self.units[unit].kind == "automatic" for unit, _ in self._landings[guess.marks][0]):
            return [self._automatic_link(guess, change)]
        unit = self.units[change.unit]
        anchor, dropped = self._pairs(guess, change)
        start, end = guess.chunks[anchor]
        kinds = {kind for _, kind in unit.around[change.start + anchor]} if unit.around else set()
        new = change.new
        if not change.is_written and not kinds & {"Code", "Math"}:
            new = references(new) if unit.kind in ("text", "value") else _as_read(unit, new)
            if kinds & {"Superscript", "Subscript"}:  # Pandoc reads these twice, and a plain space ends them.
                new = new.replace("&", "&#38;").replace(" ", "&#32;")
        others = [(*chunk, "") for index, chunk in enumerate(guess.chunks) if index != anchor and chunk[0] < chunk[1]]
        edits = [(start, end, new), *others, *((*sign, "") for sign in dropped)]
        whole = self._place(change.unit, 0, len(unit.text)) if unit.is_field or unit.label else None
        if whole and unit.is_field and change.start == 0 and new.startswith("&"):
            return self._quoted_field(edits, guess.chunks[-1][1], whole.chunks[-1][1])
        if whole and unit.kind == "value":
            return self._quoted_attribute(edits, whole.chunks[0][0], whole.chunks[-1][1])
        return edits

    def _pairs(self, guess: _Guess, change: Change) -> tuple[int, list[_Span]]:
        """Returns the number of the character whose place takes the new text, and the signs to drop.

        A sign inside the place whose partner is outside stays: "**A**B" becomes "**[AB]**".
        """
        around = self.units[change.unit].around
        if not around:
            return 0, []
        paths = around[change.start : change.end]
        closing, opening = set(paths[0]) - set(paths[-1]), set(paths[-1]) - set(paths[0])
        links = {element for element in opening if element[1] == "automatic"}
        opening -= links
        signs: dict[_Span, set[_Element]] = {}
        written = [(chunk, path) for chunk, path in zip(guess.chunks, paths) if chunk[0] < chunk[1]]
        for (left, before), (right, after) in itertools.pairwise(written):
            signs |= self._signs((left[1], right[0]), before, after)
        end = guess.chunks[-1][1]
        if links and self.source.startswith(">", end):
            signs[end, end + 1] = links
        kept = closing | opening
        if opening:
            # "*A*~~B C~~" cannot hold the new text on both sides. It goes to the second pair, and the first
            # one is dropped when nothing else is in it.
            outside = {element for path in (*around[: change.start], *around[change.end :]) for element in path}
            kept -= closing - outside
            before = _SIGNS_BEFORE.search(self.source, 0, guess.chunks[0][0])
            if before and closing - outside:
                owned = self._signs(before.span(), around[change.start - 1] if change.start else (), paths[0])
                signs |= {sign: elements for sign, elements in owned.items() if elements}
        return len(paths) - 1 if opening else 0, [sign for sign, elements in signs.items() if not elements & kept]

    def _signs(self, span: _Span, before: _Path, after: _Path) -> dict[_Span, set[_Element]]:
        """Returns the signs between two characters, each with the elements that it ends or starts."""
        found = itertools.takewhile(lambda sign: sign.end() <= span[1], _SIGN.finditer(self.source, span[0]))
        signs = [sign.span() for sign in found if not sign["note"]]
        owned: dict[_Span, set[_Element]] = {sign: set() for sign in signs}
        if signs:
            for number, element in enumerate(element for element in reversed(before) if element not in after):
                owned[signs[min(number, len(signs) - 1)]].add(element)
            for number, element in enumerate(element for element in reversed(after) if element not in before):
                owned[signs[max(len(signs) - 1 - number, 0)]].add(element)
        return owned

    def _automatic_link(self, guess: _Guess, change: Change) -> _Edit:
        """Returns the edit of <address>, whose text and target are written in different ways from now on."""
        start, end = guess.chunks[0][0], guess.chunks[-1][1]
        opener, closer = self.source.rfind("<", 0, start), self.source.find(">", end)
        before, after = self.source[opener + 1 : start], self.source[end:closer]
        text = references(f"{before}{change.new}{after}")
        target = f"{before}{percent(change.new)}{after}"
        is_address = re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target)
        return opener, closer + 1, f"[{text}]({target})" if is_address else text

    def _quoted_field(self, edits: Sequence[_Edit], position: int, end: int) -> list[_Edit]:
        """Returns the edits for the start of a YAML value, where "&" would be a sign of YAML outside of quotes."""
        (start, first_end, new), *others = edits
        if self.source[:start].rstrip(" \t*_~`[<").endswith(('"', "'", "|", ">")):
            return list(edits)
        close = _SIGNS_AFTER.match(self.source, end).end()
        signs = [(sign.start(), sign.end(), f"\\{sign[0]}") for sign in _QUOTED.finditer(self.source, position, close)]
        return [(start, first_end, f'"{new}'), *others, *signs, (close, close, '"')]


    def _quoted_attribute(self, edits: Sequence[_Edit], start: int, end: int) -> list[_Edit]:
        """Returns the edits for a part of an attribute; only a value in quotes can hold references and spaces."""
        if self.source[start - 1] != "=":
            return list(edits)
        (first, first_end, new), *others = edits
        if first == start:
            return [(first, first_end, f'"{new}'), *others, (end, end, '"')]
        return [*edits, (start, start, '"'), (end, end, '"')]


def _kept(old: str, new: str, *, backwards: bool) -> set[int]:
    """Returns the positions in a new text whose characters on both sides stand side by side in the old one."""
    step = -1 if backwards else 1
    kept: set[int] = set()
    for _, start, size in difflib.SequenceMatcher(None, old[::step], new[::step], autojunk=False).get_matching_blocks():
        first = len(new) - start - size if backwards else start
        kept.update(range(first + 1, first + size))
    return kept


def _without_overlaps(edits: Iterable[_Edit]) -> list[_Edit]:
    """Returns the edits without those that start in another one, such as a character in a sign that is dropped."""
    kept: list[_Edit] = []
    for edit in sorted(dict.fromkeys(edits), key=lambda edit: (edit[0], -edit[1])):
        if not kept or kept[-1][1] <= edit[0]:
            kept.append(edit)
    return kept


def _words(text: str) -> str:
    return " ".join(text.split())


def edited(text: str, edits: Iterable[_Edit]) -> str:
    """Returns a text with some parts replaced; the edits do not overlap."""
    pieces: list[str] = []
    position = 0
    for start, end, new in sorted(edits, key=lambda edit: edit[:2]):
        pieces += [text[position:start], new]
        position = end
    return "".join([*pieces, text[position:]])


PUNCTUATION = re.compile(r"[!-/:-@\[-`{-~]")


def references(text: str) -> str:
    # A backslash would not do: kami-ko reads "\[" as the start of a formula.
    return PUNCTUATION.sub(lambda match: f"&#{ord(match.group())};", text)


def percent(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def _as_read(unit: Unit, new: str) -> str:
    """Returns how a new text stands in a unit, where only some texts have to be written in another form."""
    if unit.kind in ("address", "picture", "automatic"):
        return percent(new)
    if unit.kind in ("anchor", "name"):  # Pandoc takes nothing but a word there, which starts with a letter.
        return "-".join(re.findall(r"[^\W\d_]+", new))
    return new
