"""Replace the blocked items of a PII matrix in copies of the sources of a document.

A reader must see each replacement as it is registered, so it is written in the syntax of its place: with
character references in Markdown, percent-encoded in an address, as it is in code. facts.json gets the same
text as the manuscript shows, or kami-ko refuses the document.

A form program (writer or composer) reads Markdown in its own way and may not know character references. It
gets a stand-in for each replacement, in which characters without a meaning take the place of "[", "<" and the
like. In what the program writes, the stand-ins are items too and become the real replacements.
"""
from __future__ import annotations

import base64
import bisect
import dataclasses
import html
import json
import os
import re
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import kami_ko
import pii_policy
import pii_scan
import pii_text

_Span = tuple[int, int]
_Edit = tuple[int, int, str]  # Start and end in a text, and what takes the place.
_Encode = Callable[[str], str]

_PUNCTUATION = re.compile(r"[!-/:-@\[-`{-~]")
_MERMAID_SIGNS = re.compile(r"""[\[\](){}<>|"*~&\\:;]""")
_PRIVATE = 0xE000  # The first character that Unicode leaves without a meaning; it is as narrow as a sign.
_NOT_IN_FILE_NAMES = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')
_CODE_FIELDS = ("code", "source")  # In the spec of a drawn code block and in facts.json.
# A phrase in the address of a link is found only after the text of the link is replaced.
_PASSES = 4


class Replacer:
    """Writes copies in which the blocked items are replaced.

    Attributes:
        found: What was replaced, without the stand-ins.
        left: What belongs to an item but stays, because the item runs over two blocks, and what the check of
            the finished files cannot find.
        changed: The ids of all items that were replaced, also where that is not recorded. A replacer that
            another one returns adds to the same.
    """

    def __init__(
        self,
        policy: pii_policy.Policy,
        classification: str,
        program: str,
        found: pii_scan.Findings,
        *,
        stand_ins: bool = False,
    ) -> None:
        """Prepares the replacements.

        Args:
            policy: The matrix.
            classification: The classification of the document, not internal.
            program: kami-ko, which draws generated pictures again.
            found: Collects what is replaced.
            stand_ins: Write a stand-in for each replacement, for a form program.
        """
        self.found = found
        self.left = pii_scan.Findings()
        self.changed: dict[str, None] = {}  # A dict keeps the order.
        self._mermaid_drawings: dict[str, str] = {}  # Each picture as it was, with the new one.
        self._policy = policy
        self._classification = classification
        self._program = program
        blocked = [item for item in policy.items if pii_policy.action(item, classification) == "block"]
        self._blocked = {item.id for item in blocked}
        stand_in_items = [
            pii_policy.phrase_item(f"stand-in:{item.id}", _stand_in(item.replacement), item.replacement)
            for item in blocked
            if _stand_in(item.replacement) != item.replacement
        ]
        self._stand_ins = {item.id for item in stand_in_items}
        self._search = dataclasses.replace(policy, items=(*policy.items, *stand_in_items))
        self._writes_stand_ins = stand_ins

    # --- Texts without markup ---------------------------------------------------------------------

    def text(self, text: str, file: str | None = None, where: str = "") -> str:
        """Returns a text without markup, searched as one block: a line break is a space, as in a paragraph.

        Without `file` the replacements are not recorded.
        """
        return self._replaced_plain(text, str, file, lambda _: self.masked(where))

    def file_name(self, text: str, file: str, where: str) -> str:
        """Returns a name for a file or folder; a replacement loses the characters that no name can hold."""
        return self._replaced_plain(
            text, lambda new: _NOT_IN_FILE_NAMES.sub("", new), file, lambda _: self.masked(where)
        )

    def css(self, text: str, file: str | None, where: str) -> str:
        return self._code(text, file, lambda _: self.masked(where), _css_string)

    def data(self, value: Any, file: str | None, keep: Sequence[str] = (), where: str = "") -> Any:
        """Returns JSON data with its texts replaced.

        Args:
            value: The data. The names of its fields stay.
            file: Where the data comes from; None to record nothing.
            keep: Fields that stay as they are, such as paths that must open.
            where: Name of the value, to which the names of its fields are added.
        """
        if isinstance(value, str):
            if where.endswith(self.masked("extra_css")):
                return self.css(value, file, where)
            if where.rpartition(".")[2] in _CODE_FIELDS:
                return self._code(value, file, lambda _: self.masked(where))
            return self.text(value, file, where or "text")
        if isinstance(value, list):
            return [self.data(item, file, keep, where) for item in value]
        if isinstance(value, dict):
            return {
                key: item
                if key in keep
                else self._runs(item, file, self._field(where, key))
                if key == "text" and isinstance(item, list)
                else self.data(item, file, keep, self._field(where, key))
                for key, item in value.items()
            }
        return value

    def _runs(self, runs: Sequence[Any], file: str | None, where: str) -> list[Any]:
        """Returns the parts of a text in the spec of a composition, searched as the one text that they make."""
        texts = [run["text"] if isinstance(run, dict) else run for run in runs]
        places = self._chosen(pii_text.plain_readings(pii_text.Reading.of("".join(texts))), ())
        for place in places:
            self._record(place, file, lambda _: self.masked(where))
        new_runs: list[Any] = []
        start = 0
        for run, text in zip(runs, texts):
            end = start + len(text)
            new = _edited(
                text,
                [
                    (max(place.start, start) - start, min(place.end, end) - start, new)
                    for place in places
                    if place.start < end and start < place.end
                    for new in [self._new(place) if start <= place.start else ""]
                ],
            )
            if new or not text:
                new_runs.append({**run, "text": new} if isinstance(run, dict) else new)
            start = end
        return new_runs

    def _replaced_plain(
        self,
        text: str,
        encode: _Encode,
        file: str | None,
        where: Callable[[int], str],
        borders: Sequence[int] | None = (),
    ) -> str:
        places = self._chosen(pii_text.plain_readings(pii_text.Reading.of(text)), borders)
        for place in places:
            self._record(place, file, where)
        return _edited(text, [(place.start, place.end, encode(self._new(place))) for place in places])

    # --- Markdown ---------------------------------------------------------------------------------

    def markdown(self, source: str, file: str, pictures: _PictureFiles | None = None) -> str:
        """Returns Markdown for Pandoc.

        Args:
            source: The Markdown.
            file: Its name in the records.
            pictures: Copies the files that the source refers to; None to leave the references.
        """
        source = self._with_drawings(source, file)
        references = list(pictures.references(source)) if pictures else []
        for number in range(_PASSES):
            done = [edit[:2] for edit in references]
            edits = references + self._markdown_edits(source, file, done, is_first=number == 0)
            references = []
            if not edits:
                break
            source = _edited(source, edits)
        return _quoted_front_matter(source)

    def _markdown_edits(self, source: str, file: str, done: Sequence[_Span], *, is_first: bool) -> list[_Edit]:
        def where(position: int) -> str:
            return _line(source, position)

        edits: list[_Edit] = []
        shadow = source
        for start, end in done:
            shadow = f"{shadow[:start]}{'x' * (end - start)}{shadow[end:]}"
        for start, end, is_mermaid in _code_blocks(source):
            shadow = f"{shadow[:start]}{pii_text.BREAK * (end - start)}{shadow[end:]}"
            if any(start <= first < end for first, _ in done):
                continue  # The path of a picture.
            code = source[start:end]
            replace = self._mermaid if is_mermaid and not self._writes_stand_ins else self._code
            new = replace(code, file, lambda at, start=start: where(start + at))
            if new != code:
                edits.append((start, end, new))

        contexts = _MarkdownContexts(shadow)
        reading, _ = pii_text.split_embedded(shadow)
        borders = pii_text.block_borders(reading, markdown=True)
        places = self._chosen(pii_text.markdown_readings(reading), borders)
        if is_first:
            self._record_left(reading, borders, places, file, where, markdown=True)
        pairs = pii_text.paired_signs(reading, markdown=True) if places else []
        rewritten: set[_Span] = set()
        for place in places:
            self._record(place, file, where)
            address = contexts.automatic_link(place.start)
            if address is None:
                edits += self._with_pairs(shadow, place, pairs, contexts.encoder(place.start))
            elif address not in rewritten:
                rewritten.add(address)
                edits.append((*address, self._automatic_link(source[address[0] + 1 : address[1] - 1])))
        return _without_overlaps(edits)

    def _code(self, code: str, file: str | None, where: Callable[[int], str], encode: _Encode = str) -> str:
        """Returns code, which is searched line by line."""
        return self._replaced_plain(code, encode, file, where, borders=None)

    def _mermaid(self, code: str, file: str, where: Callable[[int], str]) -> str:
        """Returns Mermaid that draws the replacements.

        Mermaid as kami-ko reads it has no way to escape a sign: "]" ends the label of "A[...]", in quotes too.
        So the drawing decides. First each phrase becomes a plain word, which fits everywhere; this shows
        what the picture must look like. Then each replacement is written as it is where the picture stays
        the same, and with its signs in full width where it does not. A name that is not drawn, such as the id
        of a node with a label, keeps the plain word.

        Raises:
            ValueError: Mermaid can draw a replacement in neither way.
        """
        places = self._chosen(pii_text.plain_readings(pii_text.Reading.of(code)))
        if not places:
            return code
        for place in places:
            self._record(place, file, where)
        prefix = "hidden"
        while prefix in code:
            prefix += "x"

        def written(news: Sequence[str]) -> str:
            return _edited(code, [(place.start, place.end, new) for place, new in zip(places, news)])

        # An id that comes twice must stay one id, so equal phrases get one word where the picture needs it.
        phrases = [code[place.start : place.end] for place in places]
        plain = [f"{prefix}{phrases.index(phrase) + 1}x" for phrase in phrases]
        plain_words, plain_shapes = _picture(self._draw_mermaid(written(plain)))
        apart = [f"{prefix}{number}x" for number in range(1, len(places) + 1)]
        apart_words, apart_shapes = _picture(self._draw_mermaid(written(apart)))
        same = dict(zip(apart, plain))
        merged = sorted(re.sub(rf"{prefix}\d+x", lambda word: same[word.group()], text) for text in apart_words)
        if (merged, apart_shapes) == (plain_words, plain_shapes):
            plain, plain_words = apart, apart_words
        is_drawn = [any(word in text for text in plain_words) for word in plain]

        def draws(news: Sequence[str]) -> str | None:
            """Returns the drawing, or None when it is another picture."""
            shown = dict(zip(plain, news))
            expected = sorted(re.sub(rf"{prefix}\d+x", lambda word: shown[word.group()], text) for text in plain_words)
            try:
                drawing = self._draw_mermaid(written(news))
            except kami_ko.KamiKoError:
                return None
            return drawing if _picture(drawing) == (expected, plain_shapes) else None

        literal = [self._new(place) if drawn else word for place, drawn, word in zip(places, is_drawn, plain)]
        news, drawing = literal, draws(literal)
        if drawing is None:
            news = [_wide(new) if drawn else new for new, drawn in zip(literal, is_drawn)]
            drawing = draws(news)
            if drawing is None:
                raise ValueError(
                    f"Mermaid cannot draw a replacement in the picture at {where(0)} of {file}; "
                    "give the node or participant a label, or write the picture without the phrase"
                )
            for word in dict.fromkeys(plain):
                tried = [old if own == word else new for old, own, new in zip(literal, plain, news)]
                better = draws(tried) if tried != news else None
                if better is not None:
                    news, drawing = tried, better
        self._mermaid_drawings[self._draw_mermaid(code)] = drawing
        return written(news)

    def _draw_mermaid(self, code: str) -> str:
        # Mermaid ignores the space before a line, and Pandoc takes away the signs of a quote.
        return self._drawn("mermaid", "drawing.mmd", re.sub(r"^[ \t>]+", "", code, flags=re.MULTILINE))

    def _automatic_link(self, address: str) -> str:
        """Returns <address> as a link whose text and target are written in different ways."""
        text = _references(self.text(address))
        target = self._replaced_plain(address, _percent, None, lambda _: "")
        return f"[{text}]({target})" if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target) else text

    # --- HTML and SVG -----------------------------------------------------------------------------

    def markup(self, source: str, file: str, folder: Path | None = None) -> str:
        """Returns HTML or SVG. A picture that kami-ko generated is drawn again from its replaced spec.

        Args:
            source: The HTML or SVG.
            file: Its name in the records.
            folder: Where the page lies. The addresses of pictures that are files there stay.
        """
        source = self._with_drawings(source, file)
        for number in range(_PASSES):
            shadow = source
            for match in _IMAGE_SOURCE.finditer(source):
                if folder and (folder / html.unescape(match["path"])).is_file():
                    start, end = match.span("path")
                    shadow = f"{shadow[:start]}{'x' * (end - start)}{shadow[end:]}"
            reading, _embedded = pii_text.split_embedded(shadow)
            borders = pii_text.block_borders(reading, markdown=False)
            places = self._chosen(pii_text.markup_readings(reading), borders)
            if number == 0:
                self._record_left(reading, borders, places, file, lambda at, source=source: _line(source, at))
            if not places:
                break
            pairs = pii_text.paired_signs(reading, markdown=False)
            tags = _Tags(source)
            edits: list[_Edit] = []
            for place in places:
                self._record(place, file, lambda position, source=source: _line(source, position))
                encode = tags.encoder(place.start) or (lambda new: html.escape(new, quote=False))
                edits += self._with_pairs(source, place, pairs, encode)
            source = _edited(source, _without_overlaps(edits))
        return source

    def _with_drawings(self, source: str, file: str) -> str:
        """Replaces what is inside the generated pictures and the data addresses of a text."""

        def redrawn(match: re.Match[str]) -> str:
            command = "chart" if match["kind"] == "spec" else "code-block"
            spec = json.loads(html.unescape(match["spec"]))
            new = self.data(spec, file)
            return match.group() if new == spec else self._draw(command, new)

        def embedded_edits(text: str) -> Iterator[_Edit]:
            for inner in pii_text.split_embedded(text)[1]:
                if not inner.data or not re.search(r"svg|html|xml|^text/", inner.media_type):
                    continue
                try:
                    old = inner.data.decode("utf-8")
                except UnicodeDecodeError:
                    continue  # The check of the finished files reports it.
                new = self.markup(old, file)
                if new != old:
                    data = base64.b64encode(new.encode()).decode()
                    yield inner.start, inner.end, f"data:{inner.media_type};base64,{data}"

        new_source = _GENERATED.sub(redrawn, source)
        return _edited(new_source, embedded_edits(new_source))

    def _draw(self, command: str, spec: dict[str, Any]) -> str:
        return self._drawn(command, "spec.json", json.dumps(spec, ensure_ascii=False)).rstrip("\n")

    def _drawn(self, command: str, name: str, source: str) -> str:
        with tempfile.TemporaryDirectory(prefix="rfm-drawing-") as work:
            source_file, drawing = Path(work) / name, Path(work) / "drawing.svg"
            write_text(source_file, source)
            kami_ko.run_kami_ko(self._program, command, source_file, drawing)
            return read_text(drawing)

    # --- The files of a manuscript ----------------------------------------------------------------

    def copy_manuscript(self, manuscript: Path, folder: Path, *, records_facts: bool = False) -> Path:
        """Writes a manuscript, its facts.json and the files that kami-ko opens for it into a new folder.

        Args:
            manuscript: The Markdown. It and the files beside it stay as they are.
            folder: The new folder. A picture whose path cannot stay gets a neutral name there.
            records_facts: Record the replacements in facts.json too, because a program writes the document
                from it. Else it only repeats what the manuscript says.

        Returns:
            The copy of the manuscript. kami-ko shows its name when the document has no title.
        """
        folder.mkdir(parents=True)
        source = read_text(manuscript)
        files = _PictureFiles(self, manuscript.parent, folder)
        text = self.markdown(source, self.masked(manuscript.name), files)
        name = self._replaced_plain(
            manuscript.name, lambda new: _NOT_IN_FILE_NAMES.sub("", new), None, lambda _: ""
        )
        copy = folder / name
        write_text(copy, text)
        for name in ("facts.json", "content.json"):
            if (manuscript.parent / name).is_file():
                data = json.loads(read_text(manuscript.parent / name))
                record = name if name == "facts.json" and records_facts else None
                new = self._facts(data, record, files.drawings | self._mermaid_drawings)
                _write_json(folder / name, new)
        return copy

    def replace_composition(self, spec_file: Path, manuscripts: Mapping[Path, Path]) -> None:
        """Replaces the files that a composer wrote, where they are.

        Args:
            spec_file: The spec.json for `kami-ko compose`.
            manuscripts: The copy to name as the source instead of the one that the composer was given.
        """
        folder = spec_file.parent
        for path in sorted(path for path in folder.rglob("*") if path.is_file()):
            name = self.masked(path.name)
            if path.suffix in (".html", ".svg"):
                write_text(path, self.markup(read_text(path), name, path.parent))
            elif path.suffix == ".md":
                write_text(path, self.markdown(read_text(path), name))
            elif path.name == "facts.json":
                _write_json(path, self._facts(json.loads(read_text(path)), name, {}))
        spec = self.data(json.loads(read_text(spec_file)), spec_file.name, keep=("source", "html", "src", "visual"))
        source = (folder / str(spec.get("source", ""))).resolve()
        if source in manuscripts:
            spec["source"] = str(manuscripts[source])
        _write_json(spec_file, spec)

    def _facts(self, value: Any, file: str | None, drawings: dict[str, str], where: str = "") -> Any:
        """Returns facts with the texts replaced, but not the keys by which they refer to each other."""
        if isinstance(value, str):
            if value in drawings:
                return drawings[value]
            if re.match(r"\s*<(?:\?xml|svg)\b", value):
                return self.unrecorded().markup(value, "facts.json")
            return self.data(value, file, where=where)
        if isinstance(value, list):
            return [self._facts(item, file, drawings, where) for item in value]
        if isinstance(value, dict):
            if file:
                for key, item in value.items():
                    self._record_left_in_list(item, file, self._field(where, key))
            return {
                key: item
                if key in ("table", "visual") or (key in ("tables", "visuals") and isinstance(item, list))
                else self._facts(item, file, drawings, self._field(where, key))
                for key, item in value.items()
            }
        return value

    def with_stand_ins(self) -> Replacer:
        """Returns a replacer that writes stand-ins for a form program and records in the same place."""
        return self._derived(self.found, stand_ins=True)

    def unrecorded(self) -> Replacer:
        """Returns a replacer that does the same and records nothing."""
        return self._derived(pii_scan.Findings(), stand_ins=self._writes_stand_ins)

    def _derived(self, found: pii_scan.Findings, *, stand_ins: bool) -> Replacer:
        replacer = Replacer(self._policy, self._classification, self._program, found, stand_ins=stand_ins)
        replacer.changed = self.changed
        if found is self.found:
            replacer.left = self.left
        return replacer

    def replaces_in(self, text: str) -> bool:
        """Returns whether a text without markup holds something to replace."""
        return bool(self._chosen(pii_text.plain_readings(pii_text.Reading.of(text))))

    def masked(self, name: str) -> str:
        return pii_scan.masked(name, self._policy, self._classification)

    def _field(self, where: str, key: str) -> str:
        """Returns the name of a field in data. A pattern may fit only the key alone."""
        return f"{where}.{self.masked(key)}".lstrip(".")

    # --- Places -----------------------------------------------------------------------------------

    def _chosen(
        self, readings: Iterable[pii_text.Reading], borders: Sequence[int] | None = None
    ) -> list[pii_text.Place]:
        """Returns the places to replace in text order; of those that overlap, the longest, then the first item's.

        With `borders` each block between them is searched alone. Else what runs over two blocks would take the
        border away.
        """
        if borders is None:
            places = pii_text.find_places(self._search, readings)
        else:
            places = pii_text.find_in_blocks(self._search, readings, borders)
        blocked = [place for place in places if self._replaces(place.item.id)]
        chosen: list[pii_text.Place] = []
        rank = {item.id: number for number, item in enumerate(self._search.items)}
        for place in sorted(blocked, key=lambda place: (place.start - place.end, rank[place.item.id])):
            if all(place.end <= other.start or other.end <= place.start for other in chosen):
                chosen.append(place)
        return sorted(chosen, key=lambda place: place.start)

    def _replaces(self, item_id: str) -> bool:
        return item_id in self._blocked or (item_id in self._stand_ins and not self._writes_stand_ins)

    def _new(self, place: pii_text.Place) -> str:
        return _stand_in(place.item.replacement) if self._writes_stand_ins else place.item.replacement

    def _record(self, place: pii_text.Place, file: str | None, where: Callable[[int], str]) -> None:
        if place.item.id not in self._blocked:
            return
        self.changed[place.item.id] = None
        if file is not None:
            self.found.add(place.item, file, where(place.start))

    def _record_left(
        self,
        source: pii_text.Reading,
        borders: Sequence[int],
        chosen: Sequence[pii_text.Place],
        file: str,
        where: Callable[[int], str],
        *,
        markdown: bool = False,
    ) -> None:
        """Records what stays of the items that run over two blocks, unless the finished document still shows the item.

        "Name | Title" can lose the title and keep the name, which nothing finds alone.
        """
        policy = dataclasses.replace(
            self._policy,
            items=tuple(item for item in self._policy.items if item.id in self._blocked),
            unregistered_formats=(),
        )
        readings = pii_text.text_readings(source) if markdown else pii_text.markup_readings(source)
        over = pii_text.find_over_borders(policy, readings, borders)
        if not over:
            return
        shown = pii_text.shown(source, markdown=markdown)
        for place in over:
            rest: list[int] = []
            pieces: list[str] = []
            last: pii_text.Place | None = None
            first = bisect.bisect_left(shown.starts, place.start)
            for index in range(first, bisect.bisect_left(shown.starts, place.end)):
                start, char = shown.starts[index], shown.text[index]
                new = next((other for other in chosen if other.start <= start < other.end), None)
                if new is None:
                    pieces.append(char)
                    if char.isalnum():
                        rest.append(start)
                elif new is not last:
                    pieces.append(new.item.replacement)
                last = new
            text = pii_policy.as_read("".join(pieces).replace(pii_text.BREAK, "\n"))
            if rest and all(hit.item.id != place.item.id for hit in pii_policy.find(policy, text)):
                self.left.add(place.item, file, where(rest[0]))

    def _record_left_in_list(self, value: Any, file: str, where: str) -> None:
        """Does the same for the texts of a list in facts.json, such as the cells of a table."""
        texts = list(_texts(value)) if isinstance(value, list) else []
        if len(texts) < 2:
            return
        reading = pii_text.Reading.of(pii_text.BREAK.join(texts))
        ends = [match.start() for match in re.finditer(pii_text.BREAK, reading.text)]
        borders = [side for end in ends for side in (end, end + 1)]
        chosen = self._chosen(pii_text.plain_readings(reading), borders)
        self._record_left(reading, borders, chosen, file, lambda _: where)

    def _with_pairs(
        self, source: str, place: pii_text.Place, pairs: Sequence[pii_text.Pair], encode: _Encode
    ) -> Iterator[_Edit]:
        """Yields the edits for one place, so that no sign loses the one it belongs to.

        A sign inside the place whose partner is outside stays: "**A**B" becomes "**[AB]**".
        """

        def inside(sign: _Span) -> bool:
            return place.start <= sign[0] and sign[1] <= place.end

        openers = sorted((p for p in pairs if inside(p.opener) and not inside(p.closer)), key=lambda p: p.opener)
        closers = sorted((p for p in pairs if inside(p.closer) and not inside(p.opener)), key=lambda p: p.closer)
        around = [p for p in pairs if p.opener[1] <= place.start and place.end <= p.closer[0]]
        before = after = ""
        if openers:
            # "*A*~~B C~~" cannot hold the new text on both sides. It goes to the second pair, and the
            # first one is dropped when nothing else is in it.
            signs = [p.opener for p in pairs]
            for pair in closers:
                if _is_only_signs(source, pair.opener[1], place.start, signs):
                    yield *pair.opener, ""
                else:
                    before += source[slice(*pair.closer)]
            before += "".join(source[slice(*pair.opener)] for pair in openers)
        else:
            after = "".join(source[slice(*pair.closer)] for pair in closers)
            around += closers
        if any(pair.kind == "code" for pair in (*around, *openers)):
            encode = str
        yield place.start, place.end, f"{before}{encode(self._new(place))}{after}"


# --- Small helpers -------------------------------------------------------------------------------


def read_text(path: Path) -> str:
    """Reads a file without changing its line ends, because kami-ko compares pictures byte by byte."""
    return path.read_bytes().decode("utf-8")


def write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def _write_json(path: Path, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _edited(text: str, edits: Iterable[_Edit]) -> str:
    for start, end, new in sorted(edits, reverse=True):
        text = f"{text[:start]}{new}{text[end:]}"
    return text


def _without_overlaps(edits: Iterable[_Edit]) -> list[_Edit]:
    """Leaves out what overlaps an earlier edit; the next pass finds it again."""
    kept: list[_Edit] = []
    for edit in sorted(edits):
        if not kept or kept[-1][1] <= edit[0]:
            kept.append(edit)
    return kept


def _line(text: str, position: int) -> str:
    return f"line {text.count(chr(10), 0, position) + 1}"


def _stand_in(replacement: str) -> str:
    """Returns the replacement with private characters for its signs, and spaces at which no line breaks."""
    if not _PUNCTUATION.search(replacement):
        return replacement
    return _PUNCTUATION.sub(lambda match: chr(ord(match.group()) + _PRIVATE), replacement).replace(" ", "\u00a0")


def readable(message: str) -> str:
    """Returns a message of a form program with the signs that its input had no more."""
    return re.sub(
        f"[{chr(_PRIVATE + 0x21)}-{chr(_PRIVATE + 0x7E)}]", lambda match: chr(ord(match.group()) - _PRIVATE), message
    )


def _picture(svg: str) -> tuple[list[str], Counter[str]]:
    """Returns the texts of a drawing and how many elements of each kind it has, but not where they are."""
    elements = list(ET.fromstring(svg).iter())
    texts = ["".join(element.itertext()) for element in elements if element.tag.endswith("}text")]
    return sorted(texts), Counter(element.tag for element in elements)


def _texts(value: Any) -> Iterator[str]:
    """Yields the texts of a list and of the lists in it."""
    for item in value:
        if isinstance(item, str):
            yield item
        elif isinstance(item, list):
            yield from _texts(item)


def _is_only_signs(source: str, start: int, end: int, signs: Sequence[_Span]) -> bool:
    inside = sum(last - first for first, last in signs if start <= first and last <= end)
    return inside == end - start


# --- Writing a replacement in the syntax of its place --------------------------------------------


def _references(text: str) -> str:
    # A backslash would not do: kami-ko reads "\[" as the start of a formula.
    return _PUNCTUATION.sub(lambda match: f"&#{ord(match.group())};", text)


def _references_without_spaces(text: str) -> str:
    return _references(text).replace(" ", "&#32;")


def _percent(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def _identifier(text: str) -> str:
    """Returns the text as Pandoc writes it in the identifier of a heading."""
    return re.sub(r"\s+", "-", re.sub(r"[^\w\s.-]", "", text)).lower()


def _wide(text: str) -> str:
    """Returns the text with the signs that Mermaid can take for its own in full width, which reads the same."""
    return _MERMAID_SIGNS.sub(lambda match: chr(ord(match.group()) + 0xFEE0), text)


def _css_string(text: str) -> str:
    return re.sub(r"[\"'\\<>]", lambda match: f"\\{ord(match.group()):x} ", text)


def _script_string(text: str) -> str:
    return re.sub(r"[\"'\\<>&]", lambda match: f"\\u{ord(match.group()):04x}", text)


# --- Where a place in HTML or SVG is -------------------------------------------------------------

_GENERATED = re.compile(
    r"""<svg\b(?=(?:[^<>"]|"[^"]*")*?\sdata-kami-(?P<kind>spec|code-spec)="(?P<spec>[^"]*)")"""
    r"""(?:[^<>"]|"[^"]*")*>.*?</svg>""",
    re.DOTALL,
)
_IMAGE_SOURCE = re.compile(r"""<img\b[^>]*?\ssrc=(["'])(?P<path>[^"'>]+)\1""", re.IGNORECASE)
_ADDRESS_ATTRIBUTES = {"href", "src", "action", "formaction", "cite", "poster", "data", "background", "longdesc"}
_OPEN_ATTRIBUTE = re.compile(r"""([\w:.-]+)\s*=\s*(?:(")[^"]*|(')[^']*|[^\s"'<>]*)\Z""")


class _Tags:
    """The tags, comments and scripts of a text."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._parts = list(pii_text.markup_spans(text))
        self._starts = [start for _, start, _ in self._parts]

    def encoder(self, position: int) -> _Encode | None:
        """Returns how to write a text at a position, or None outside of all tags."""
        index = bisect.bisect_right(self._starts, position) - 1
        if index < 0:
            return None
        kind, start, end = self._parts[index]
        if position >= end:
            return None
        if kind != "tag":
            return {"script": _script_string, "style": _css_string, "cdata": str}.get(kind, html.escape)
        attribute = _OPEN_ATTRIBUTE.search(self._text[start:position])
        if attribute is None:
            return html.escape
        if attribute[1].rpartition(":")[2].lower() in _ADDRESS_ATTRIBUTES:
            return _percent
        return html.escape if attribute[2] or attribute[3] else _references_without_spaces


# --- Where a place in Markdown is ----------------------------------------------------------------

_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_FENCED = re.compile(
    r"^(?P<lead>[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)?)(?P<fence>`{3,}(?=[^`\n]*$)|~{3,})(?P<info>[^\n]*)\n"
    r"(?P<code>.*?)(?:^[ \t>]*(?P=fence)[`~]*[ \t]*\r?$|\Z)",
    re.MULTILINE | re.DOTALL,
)
_CODE_ATTRIBUTE = re.compile(
    r"""\.(?P<class>[^\s{}]+)|class=(?P<classes>"[^"]*"|'[^']*'|[^\s{}]+)|[^\s{}=]+(?:=(?:"[^"]*"|'[^']*'|[^\s{}]*))?"""
)
_INDENTED_LINE = r"(?: {4}|\t)[^\n]*\S[^\n]*(?:\n|\Z)"
_INDENTED = re.compile(rf"^{_INDENTED_LINE}(?:(?:[ \t]*\n)*{_INDENTED_LINE})*", re.MULTILINE)
_LIST_ITEM = re.compile(r"[ \t]*(?:[-*+:~]|\(?(?:\d+|[A-Za-z#@]\w*)[.)]|\[\^[^\]]+\]:)[ \t]")
_MATH = re.compile(
    r"(?<!\\)\$\$.+?\$\$|(?<![\\$])\$(?=[^\s$])[^$\n]*?(?<=[^\s\\])\$(?!\d)|\\\(.+?\\\)|\\\[.+?\\\]"
    r"|\\begin\{(\w+\*?)\}.*?\\end\{\1\}",
    re.DOTALL,
)
_DESTINATION = r"(?:<[^<>\n]*>|(?:[^()\n]|\([^()\n]*\))*?)"
_LINK_TARGET = re.compile(rf"""\]\([ \t]*(?P<target>{_DESTINATION})(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)""")
_LINK_DEFINITION = re.compile(r"^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*\n?[ \t]*(?P<target><[^<>\n]*>|\S+)", re.MULTILINE)
_AUTOMATIC_LINK = re.compile(r"<(?:(?:[A-Za-z][A-Za-z0-9+.-]*://|mailto:|tel:)[^<>\s]+|[^<>\s@]+@[^<>\s@]+)>")
# After a link, a picture or code, and at the end of a heading or the start of a block.
_BRACES = re.compile(
    r"(?<=[\])`])\{[^{}\n]*\}|^(?:#{1,6}[ \t]|[ \t>]*:{3,})[^\n]*?(\{[^{}\n]*\})[ \t]*$", re.MULTILINE
)
_NOTE_LABEL = re.compile(r"\[\^[^\]\s]+\]")
_PICTURE = re.compile(
    rf"""!\[(?:[^\[\]]|\[[^\[\]]*\])*\]\([ \t]*(?P<target>{_DESTINATION})(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)"""
)
_PICTURE_SUFFIXES = {".svg", ".png", ".jpg", ".jpeg", ".webp"}


def _front_matter_end(source: str) -> int:
    match = _FRONT_MATTER.match(source)
    return match.end() if match else 0


def _code_blocks(source: str) -> Iterator[tuple[int, int, bool]]:
    """Yields the start and end of the content of each code block, and whether it is Mermaid."""
    position = _front_matter_end(source)
    for match in _FENCED.finditer(source, position):
        yield from _indented_blocks(source, position, match.start())
        yield *match.span("code"), "mermaid" in _classes(match["info"])
        position = match.end()
    yield from _indented_blocks(source, position, len(source))


def _classes(info: str) -> set[str]:
    """Returns the classes that Pandoc gives a code block, by which kami-ko knows a picture: "a {.b class=c}"."""
    name, _, attributes = info.lower().partition("{")
    classes = {name.strip()}
    for part in _CODE_ATTRIBUTE.finditer(attributes):
        classes.update([part["class"]] if part["class"] else (part["classes"] or "").strip("\"'").split())
    return classes


def _indented_blocks(source: str, start: int, end: int) -> Iterator[tuple[int, int, bool]]:
    """Yields the indented code blocks between two positions. In a list the same lines are text."""
    for match in _INDENTED.finditer(source, start, end):
        lines = source[start : match.start()].splitlines()
        if lines and lines[-1].strip():
            continue  # The lines continue a paragraph.
        outer = next((line for line in reversed(lines) if line.strip() and not re.match(r" {4}|\t", line)), "")
        if not _LIST_ITEM.match(outer) and not re.match(r" {2,}", outer):
            yield *match.span(), False


class _MarkdownContexts:
    """The parts of a Markdown text in which a text is not written with character references."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._tags = _Tags(text)
        self._automatic = [match.span() for match in _AUTOMATIC_LINK.finditer(text)]
        self._math = [match.span() for match in _MATH.finditer(text)]
        targets = (*_LINK_TARGET.finditer(text), *_LINK_DEFINITION.finditer(text))
        self._targets = [match.span("target") for match in targets]
        self._braces = [match.span(match.lastindex or 0) for match in _BRACES.finditer(text)]
        self._labels = [match.span() for match in _NOTE_LABEL.finditer(text)]

    def automatic_link(self, position: int) -> _Span | None:
        """Returns where the <address> at a position starts and ends."""
        return _around(self._automatic, position)

    def encoder(self, position: int) -> _Encode:
        target = _around(self._targets, position)
        if target:
            # An address inside the document names a heading.
            is_heading = self._text[target[0] : target[0] + 1] == "#"
            return _identifier if is_heading else _percent
        if _around(self._labels, position):
            return _identifier
        braces = _around(self._braces, position)
        if braces:
            is_quoted = self._text.count('"', braces[0], position) % 2
            return _references if is_quoted else _identifier
        if _around(self._math, position):
            return str
        return self._tags.encoder(position) or _references


def _around(spans: Iterable[_Span], position: int) -> _Span | None:
    return next((span for span in spans if span[0] <= position < span[1]), None)


# "key: value", "- value" or "- key: value", with the lines that continue the value.
_ENTRY = re.compile(
    r"^(?P<before>(?P<indent>[ \t]*)(?:(?:-[ \t]+)+(?:[\w.-]+:[ \t]+)?|[\w.-]+:[ \t]+))"
    r"(?:(?P<block>[|>][+-]?\d*[ \t]*\r?\n(?:(?P=indent)[ \t]+\S[^\n]*\n|[ \t]*\r?\n)*)"
    r"|(?P<value>[^\s#][^\r\n]*(?:\r?\n[ \t]+(?!-[ \t]|[\w.-]+:(?:[ \t]|\r?$))[^\s][^\r\n]*)*))",
    re.MULTILINE,
)


def _quoted_front_matter(source: str) -> str:
    """Quotes the values that now start with a character reference, because "&" is a sign of YAML there."""
    end = _front_matter_end(source)

    def quoted(entry: re.Match[str]) -> str:
        value = entry["value"] or ""
        if value.startswith("["):
            value = re.sub(r"([\[,]\s*)(&#\d+;[^,\]]*)", lambda part: part[1] + _yaml_text(part[2].rstrip()), value)
        elif value.startswith("&#"):
            value = _yaml_text(re.sub(r"[ \t]+#[^\n]*\Z", "", value).rstrip())
        else:
            return entry.group()
        return f"{entry['before']}{value}"

    return _ENTRY.sub(quoted, source[:end]) + source[end:]


def _yaml_text(text: str) -> str:
    return '"{}"'.format(text.replace("\\", "\\\\").replace('"', '\\"'))


# --- The pictures of a manuscript ----------------------------------------------------------------


class _PictureFiles:
    """Copies the pictures of a manuscript.

    Attributes:
        drawings: Each SVG as it was, with its copy. facts.json repeats the text of some.
    """

    def __init__(self, replacer: Replacer, source: Path, target: Path) -> None:
        self.drawings: dict[str, str] = {}
        self._replacer = replacer
        self._source = source
        self._target = target
        self._names: dict[Path, str] = {}

    def references(self, manuscript: str) -> Iterator[_Edit]:
        """Copies every file that the manuscript refers to, and yields the edits that name the copies."""
        for match in _FENCED.finditer(manuscript, _front_matter_end(manuscript)):
            path = match["code"].strip(" \t\r\n>")
            if "kami-visual" in _classes(match["info"]) and (self._source / path).is_file():
                start = match.start("code") + match["code"].index(path)
                new = self._copied(self._source / path, self._copy_contract)
                if new != path:
                    yield start, start + len(path), new
        code = [(start, end) for start, end, _ in _code_blocks(manuscript)]
        for pattern in (_PICTURE, _LINK_DEFINITION):
            for match in pattern.finditer(manuscript):
                path = self._source / _file_of(match["target"])
                if path.suffix.lower() not in _PICTURE_SUFFIXES or not path.is_file():
                    continue
                if not _around(code, match.start()):
                    new = self._copied(path, self._copy_picture)
                    if new != _file_of(match["target"]):
                        yield *match.span("target"), new

    def _copied(self, path: Path, copy: Callable[[Path, Path], None]) -> str:
        """Copies a file once, and returns the path of the copy from the folder of the manuscript.

        A writer may look for a file by its name, so the path stays unless it leaves the folder or holds what
        is replaced.
        """
        key = path.resolve()
        if key not in self._names:
            name = Path(os.path.relpath(path, self._source)).as_posix()
            if name.startswith("../") or self._replacer.replaces_in(name) or name in self._names.values():
                name = f"picture-{len(self._names) + 1:03}{path.suffix.lower()}"
            self._names[key] = name
            (self._target / name).parent.mkdir(parents=True, exist_ok=True)
            copy(path, self._target / name)
        return self._names[key]

    def _copy_picture(self, path: Path, copy: Path) -> None:
        if path.suffix.lower() == ".svg":
            old = read_text(path)
            self.drawings[old] = self._replacer.markup(old, self._replacer.masked(path.name))
            write_text(copy, self.drawings[old])
        else:
            copy.write_bytes(path.read_bytes())

    def _copy_contract(self, path: Path, copy: Path) -> None:
        contract = json.loads(read_text(path))
        if not isinstance(contract, dict):
            raise ValueError(f"The contract of a picture must hold one JSON object: {path}")
        new = self._replacer.data(contract, self._replacer.masked(path.name), keep=("svg", "kind"))
        drawing = path.parent / str(contract.get("svg", ""))
        if drawing.is_file():
            drawing_copy = self._target / self._copied(drawing, self._copy_picture)
            new["svg"] = Path(os.path.relpath(drawing_copy, copy.parent)).as_posix()
        # Two names of one company can become the same label, and kami-ko refuses a label that comes twice.
        if isinstance(new.get("labels"), list):
            new["labels"] = list(dict.fromkeys(new["labels"]))
        _write_json(copy, new)


def _file_of(target: str) -> str:
    """Returns the path that kami-ko opens for the target of a picture."""
    path = html.unescape(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", target.strip().strip("<>")))
    return path.replace("%20", " ").removeprefix("file://")
