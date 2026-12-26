"""Replace the blocked items of a PII matrix in copies of the sources of a document.

A reader must see each replacement as it is registered, so it is written in the syntax of its place. facts.json
gets the same text as the manuscript shows, or kami-ko refuses the document; so each text that Pandoc reads in the
manuscript is searched like a text of facts.json.

A form program (writer or composer) reads Markdown in its own way and may not know character references. It
gets a stand-in for each replacement, in which characters without a meaning take the place of "[", "<" and the
like. In what the program writes, the stand-ins are items too and become the real replacements.
"""
from __future__ import annotations

import base64
import bisect
import dataclasses
import html
import itertools
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import kami_ko
import pii_markdown
import pii_policy
import pii_scan
import pii_text

_Span = tuple[int, int]
_Edit = tuple[int, int, str]  # Start and end in a text, and what takes the place.
_Encode = Callable[[str], str]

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
        # Of an item without a cell for this document, and of a format that nobody registered, no rest is reported.
        self._reported = dataclasses.replace(policy, items=tuple(blocked), unregistered_formats=())
        self._search = dataclasses.replace(policy, items=(*policy.items, *stand_in_items))
        self._writes_stand_ins = stand_ins

    # --- Texts without markup ---------------------------------------------------------------------

    def text(self, text: str, file: str | None = None, where: str = "") -> str:
        """Returns a text without markup, searched as one block: a line break is a space, as in a paragraph.

        Without `file` the replacements are not recorded.
        """
        return self._replaced_plain(text, str, file, where)

    def file_name(self, text: str, file: str, where: str) -> str:
        """Returns a name for a file or folder; a replacement loses the characters that no name can hold."""
        return self._replaced_plain(text, _as_file_name, file, where)

    def css(self, text: str, file: str | None, where: str) -> str:
        return self._replaced_plain(text, _css_string, file, where, borders=None)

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
                return self._replaced_plain(value, str, file, where, borders=None)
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
            self._record(place.item, file, self.masked(where))
        new_runs: list[Any] = []
        start = 0
        for run, text in zip(runs, texts):
            end = start + len(text)
            new = pii_markdown.edited(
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
        where: str,
        borders: Sequence[int] | None = (),
    ) -> str:
        """Returns a text without markup; with `borders` None it is code, which is searched line by line."""
        places = self._chosen(pii_text.plain_readings(pii_text.Reading.of(text)), borders)
        for place in places:
            self._record(place.item, file, self.masked(where))
        return pii_markdown.edited(text, [(place.start, place.end, encode(self._new(place))) for place in places])

    # --- Markdown ---------------------------------------------------------------------------------

    def markdown(self, source: str, file: str, pictures: _PictureFiles | None = None) -> str:
        """Returns Markdown for Pandoc.

        Args:
            source: The Markdown.
            file: Its name in the records.
            pictures: Copies the files that the source refers to; None to leave the references.

        Raises:
            ValueError: Pandoc cannot read the source, or a replacement cannot be written in it.
        """
        source = self._with_drawings(source, file)
        page = pii_markdown.Page(kami_ko.pandoc(self._program), source)
        changes = [
            change
            for number, unit in enumerate(page.units)
            for change in self._changes(page, number, unit, file, pictures)
        ]
        written = pii_text.find_places(self._search, pii_text.plain_readings(pii_text.split_embedded(source)[0]))
        written = [place for place in written if self._replaces(place.item.id)]
        if not changes and not written:
            return source
        page.locate(((change.unit, change.start, change.end) for change in changes), map(_span, written))
        self._record_left_in_page(page, changes, written, file)
        unseen = self._longest(place for place in written if page.is_unseen(_span(place)))
        # Nobody sees it, so it only has to be one word that is no sign.
        edits = {(*_span(place), pii_markdown.percent(self._new(place))): place.item for place in unseen}
        new_source, done = page.changed(changes, edits)
        for item, line in done:
            if item:
                self._record(item, file, line)
        return new_source

    def _changes(
        self, page: pii_markdown.Page, number: int, unit: pii_markdown.Unit, file: str, pictures: _PictureFiles | None
    ) -> Iterator[pii_markdown.Change]:
        """Yields the changes of one text of a manuscript."""
        name = pictures.copied(unit) if pictures else None
        if name is not None:
            path = unit.text.strip()
            if name != _file_of(path):
                yield pii_markdown.Change(number, unit.text.index(path), len(unit.text.rstrip()), name, is_written=True)
            return
        reading = pii_text.Reading.of(unit.text)
        if unit.kind not in pii_markdown.SHOWN:
            reading, _ = pii_text.split_embedded(unit.text)
        if unit.kind == "html":
            places = self._chosen(pii_text.markup_readings(reading), pii_text.block_borders(reading))
            for (start, end, new), item in self._markup_edits(unit.text, reading, places):
                yield pii_markdown.Change(number, start, end, new, is_written=True, item=item)
        elif "mermaid" in unit.classes and not self._writes_stand_ins:
            for place, new in self._mermaid(unit.text, lambda place: f"{page.lines(place)} of {file}"):
                yield pii_markdown.Change(number, *_span(place), new, is_written=True, item=place.item)
        else:
            readings = list(pii_text.plain_readings(reading))
            if unit.label:  # "password: ..." needs the name of the field, which stays.
                label = [0] * len(unit.label)
                readings.append(
                    pii_text.Reading(unit.label + reading.text, [*label, *reading.starts], [*label, *reading.ends])
                )
            for place in self._chosen(readings, None if unit.kind in ("code", "tex") else ()):
                if place.start < place.end:
                    yield pii_markdown.Change(number, *_span(place), self._new(place), item=place.item)

    def _record_left_in_page(
        self,
        page: pii_markdown.Page,
        changes: Iterable[pii_markdown.Change],
        written: Iterable[pii_text.Place],
        file: str,
    ) -> None:
        """Records the rests of items that run over two texts, also with the signs that are written between them."""
        shown = [number for number, unit in enumerate(page.units) if unit.kind in pii_markdown.SHOWN]
        reading, borders, starts = _joined([page.units[number].text for number in shown])
        offsets = dict(zip(shown, starts))
        chosen = [
            pii_text.Place(change.item, ((offsets[change.unit] + change.start, offsets[change.unit] + change.end),))
            for change in changes
            if change.item and change.unit in offsets
        ]
        over = pii_text.find_over_borders(self._reported, pii_text.plain_readings(reading), borders)
        for place in written:
            ends = page.ends_of(_span(place)) if place.item.id in self._blocked else None
            if ends and ends[0][0] != ends[1][0] and ends[0][0] in offsets and ends[1][0] in offsets:
                first, last = (offsets[unit] + position for unit, position in ends)
                over.append(pii_text.Place(place.item, ((first, last + 1),)))
        parts = []
        for item, position in self._rests(reading, pii_text.united_places(over), chosen):
            index = bisect.bisect_right(starts, position) - 1
            word = re.compile(r"\w+").match(reading.text, position)
            start = position - starts[index]
            parts.append((item, (shown[index], start, start + len(word[0]))))
        page.locate(part for _, part in parts)
        for item, part in parts:
            self.left.add(item, file, page.line_of(*part))

    def _mermaid(self, code: str, where: Callable[[str], str]) -> list[tuple[pii_text.Place, str]]:
        """Returns the places in Mermaid with what draws the replacements there.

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
            return []
        for place in places:
            self.changed[place.item.id] = None
        prefix = "hidden"
        while prefix in code:
            prefix += "x"

        def written(news: Sequence[str]) -> str:
            return pii_markdown.edited(code, [(place.start, place.end, new) for place, new in zip(places, news)])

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
                    f"Mermaid cannot draw a replacement in the picture at {where(phrases[0])}; "
                    "give the node or participant a label, or write the picture without the phrase"
                )
            for word in dict.fromkeys(plain):
                tried = [old if own == word else new for old, own, new in zip(literal, plain, news)]
                better = draws(tried) if tried != news else None
                if better is not None:
                    news, drawing = tried, better
        self._mermaid_drawings[self._draw_mermaid(code)] = drawing
        return list(zip(places, news))

    def _draw_mermaid(self, code: str) -> str:
        return self._drawn("mermaid", "drawing.mmd", code)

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
            borders = pii_text.block_borders(reading)
            places = self._chosen(pii_text.markup_readings(reading), borders)
            if number == 0:
                over = pii_text.find_over_borders(self._reported, pii_text.markup_readings(reading), borders)
                for item, position in self._rests(next(pii_text.markup_readings(reading)), over, places):
                    self.left.add(item, file, _line(source, position))
            if not places:
                break
            for place in places:
                self._record(place.item, file, _line(source, place.start))
            source = pii_markdown.edited(source, [edit for edit, _ in self._markup_edits(source, reading, places)])
        return source

    def _markup_edits(
        self, source: str, reading: pii_text.Reading, places: Iterable[pii_text.Place]
    ) -> list[tuple[_Edit, pii_policy.Item | None]]:
        """Returns the edits of HTML or SVG for some places, with the item that each one replaces."""
        pairs = pii_text.tag_pairs(reading)
        tags = _Tags(source)
        edits: list[tuple[_Edit, pii_policy.Item | None]] = []
        for place in places:
            encode = tags.encoder(place.start) or (lambda new: html.escape(new, quote=False))
            edits += self._with_pairs(source, place, pairs, encode)
        kept: list[tuple[_Edit, pii_policy.Item | None]] = []
        for edit, item in sorted(edits, key=lambda entry: entry[0]):
            if not kept or kept[-1][0][1] <= edit[0]:  # The next pass finds what overlaps.
                kept.append((edit, item))
        return kept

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
        return pii_markdown.edited(new_source, embedded_edits(new_source))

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
        copy = folder / self._replaced_plain(manuscript.name, _as_file_name, None, "")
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
        return self._longest(place for place in places if self._replaces(place.item.id))

    def _longest(self, places: Iterable[pii_text.Place]) -> list[pii_text.Place]:
        chosen: list[pii_text.Place] = []
        rank = {item.id: number for number, item in enumerate(self._search.items)}
        for place in sorted(places, key=lambda place: (place.start - place.end, rank[place.item.id])):
            if all(place.end <= other.start or other.end <= place.start for other in chosen):
                chosen.append(place)
        return sorted(chosen, key=lambda place: place.start)

    def _replaces(self, item_id: str) -> bool:
        return item_id in self._blocked or (item_id in self._stand_ins and not self._writes_stand_ins)

    def _new(self, place: pii_text.Place) -> str:
        return _stand_in(place.item.replacement) if self._writes_stand_ins else place.item.replacement

    def _record(self, item: pii_policy.Item, file: str | None, where: str) -> None:
        if item.id not in self._blocked:
            return
        self.changed[item.id] = None
        if file is not None:
            self.found.add(item, file, where)

    def _rests(
        self, shown: pii_text.Reading, over: Iterable[pii_text.Place], chosen: Sequence[pii_text.Place]
    ) -> Iterator[tuple[pii_policy.Item, int]]:
        """Yields the items that run over two blocks and stay in part, and where in the source their rest starts.

        "Name | Title" can lose the title and keep the name, which nothing finds alone. An item that the finished
        document still shows is left out, because the check of the finished files finds it.
        """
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
            if rest and all(hit.item.id != place.item.id for hit in pii_policy.find(self._reported, text)):
                yield place.item, rest[0]

    def _record_left_in_list(self, value: Any, file: str, where: str) -> None:
        """Records the rests in the texts of a list in facts.json, such as the cells of a table."""
        texts = list(_texts(value)) if isinstance(value, list) else []
        if len(texts) < 2:
            return
        reading, borders, _ = _joined(texts)
        chosen = self._chosen(pii_text.plain_readings(reading), borders)
        over = pii_text.find_over_borders(self._reported, pii_text.plain_readings(reading), borders)
        for item, _ in self._rests(reading, over, chosen):
            self.left.add(item, file, where)

    def _with_pairs(
        self, source: str, place: pii_text.Place, pairs: Sequence[tuple[_Span, _Span]], encode: _Encode
    ) -> Iterator[tuple[_Edit, pii_policy.Item | None]]:
        """Yields the edits for one place in HTML, so that no tag loses the one it belongs to.

        A tag inside the place whose partner is outside stays: "<b>A</b>B" becomes "<b>[AB]</b>".
        """

        def inside(tag: _Span) -> bool:
            return place.start <= tag[0] and tag[1] <= place.end

        openers = sorted(opener for opener, closer in pairs if inside(opener) and not inside(closer))
        closers = sorted((closer, opener) for opener, closer in pairs if inside(closer) and not inside(opener))
        before = "".join(source[slice(*opener)] for opener in openers)
        after = "".join(source[slice(*closer)] for closer, _ in closers)
        if openers and closers:
            # "<i>A</i><s>B C</s>" cannot hold the new text on both sides. It goes to the second pair.
            before, after = after + before, ""
        yield (place.start, place.end, f"{before}{encode(self._new(place))}{after}"), place.item


# --- Small helpers -------------------------------------------------------------------------------


def read_text(path: Path) -> str:
    """Reads a file without changing its line ends, because kami-ko compares pictures byte by byte."""
    return path.read_bytes().decode("utf-8")


def write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def _write_json(path: Path, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _as_file_name(text: str) -> str:
    return _NOT_IN_FILE_NAMES.sub("", text)


def _span(place: pii_text.Place) -> _Span:
    return place.start, place.end


def _joined(texts: Sequence[str]) -> tuple[pii_text.Reading, list[int], list[int]]:
    """Returns texts as one reading, the borders between them, and where each one starts."""
    starts = [0, *itertools.accumulate(len(text) + len(pii_text.BREAK) for text in texts)][:-1]
    borders = [side for start in starts[1:] for side in (start - 1, start)]
    return pii_text.Reading.of(pii_text.BREAK.join(texts)), borders, starts


def _line(text: str, position: int) -> str:
    return f"line {text.count(chr(10), 0, position) + 1}"


def _stand_in(replacement: str) -> str:
    """Returns the replacement with private characters for its signs, and spaces at which no line breaks."""
    if not pii_markdown.PUNCTUATION.search(replacement):
        return replacement
    signs = pii_markdown.PUNCTUATION.sub(lambda match: chr(ord(match.group()) + _PRIVATE), replacement)
    return signs.replace(" ", "\u00a0")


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



def _references_without_spaces(text: str) -> str:
    return pii_markdown.references(text).replace(" ", "&#32;")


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
            return pii_markdown.percent
        return html.escape if attribute[2] or attribute[3] else _references_without_spaces


# --- The pictures of a manuscript ----------------------------------------------------------------

_PICTURE_SUFFIXES = {".svg", ".png", ".jpg", ".jpeg", ".webp"}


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

    def copied(self, unit: pii_markdown.Unit) -> str | None:
        """Copies the file that a text of the manuscript names for kami-ko, and returns the path of the copy."""
        path = self._source / _file_of(unit.text.strip())
        if "kami-visual" in unit.classes and path.is_file():
            return self._copied(path, self._copy_contract)
        if unit.kind == "picture" and path.suffix.lower() in _PICTURE_SUFFIXES and path.is_file():
            return self._copied(path, self._copy_picture)
        return None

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
    return target.replace("%20", " ").removeprefix("file://")
