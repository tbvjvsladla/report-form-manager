"""Read what a DOCX or PPTX file says about itself: text, tables, page shape and fonts."""
from __future__ import annotations

import dataclasses
import itertools
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

_EMU_PER_PT = 12700
_TWIPS_PER_PT = 20
_HANGUL_RE = re.compile(r"[가-힣ㄱ-ㆎ]")
# Copies of the same content for old readers, and content that is not shown.
_NOT_SHOWN = {f"{_MC}Fallback", f"{_W}del", f"{_W}moveFrom"}
# The styles kami-ko gives its banner and its terminal window: tables for layout only, whose text
# belongs to the body.
_LAYOUT_STYLES = {"KamiBanner", "KamiTerminal"}


class UnreadableFileError(ValueError):
    """An Office file is missing, damaged or not of its type."""


@dataclasses.dataclass(frozen=True)
class TextBox:
    """A PPTX text box; the edges are in points from the top left corner of the slide."""

    slide: int
    left: float
    right: float
    top: float
    bottom: float
    paragraphs: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class FixedRow:
    """A DOCX table row whose height does not grow with its text."""

    height: float
    paragraphs: tuple[str, ...]


@dataclasses.dataclass
class OfficeFile:
    """What the checks need to know about one Office file.

    Attributes:
        paragraphs: Text outside editable tables, in document order, footnotes last.
        tables: The cell texts of each editable table.
        header_texts: Text of the DOCX headers and footers in use, without page numbers and other
            fields; the value says whether a page is sure to show it.
        math: Text of the formulas, which is not part of the paragraphs.
        pictures: Number of pictures.
        orientations: "portrait" or "landscape" per section, or one value for all slides.
        slides: Number of slides; None for a DOCX.
        text_boxes: Text boxes whose place on the slide is known.
        table_bottoms: Lower edge of each PPTX table as a share of the slide height.
        fixed_rows: Table rows with an exact height, those of headers and footers included.
        fonts_by_character: The fonts asked for wherever a character occurs.
        hangul_fonts: The fonts asked for by text with Hangul.
        embedded_fonts: The fonts inside the file.
    """

    paragraphs: list[str] = dataclasses.field(default_factory=list)
    tables: list[list[str]] = dataclasses.field(default_factory=list)
    header_texts: dict[str, bool] = dataclasses.field(default_factory=dict)
    math: str = ""
    pictures: int = 0
    orientations: list[str] = dataclasses.field(default_factory=list)
    slides: int | None = None
    text_boxes: list[TextBox] = dataclasses.field(default_factory=list)
    table_bottoms: list[float] = dataclasses.field(default_factory=list)
    fixed_rows: list[FixedRow] = dataclasses.field(default_factory=list)
    fonts_by_character: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    hangul_fonts: set[str] = dataclasses.field(default_factory=set)
    embedded_fonts: set[str] = dataclasses.field(default_factory=set)

    def add_fonts(self, text: str, latin: set[str], east_asian: set[str]) -> None:
        """Record the fonts one run asks for."""
        for character in set(text):
            self.fonts_by_character.setdefault(character, set()).update(latin | east_asian)
        if _HANGUL_RE.search(text):
            self.hangul_fonts |= east_asian or latin


def read_office_file(path: Path) -> OfficeFile:
    """Read a DOCX or PPTX file.

    Raises:
        UnreadableFileError: The file is missing, is not a complete package or holds broken XML.
    """
    if not path.is_file():
        raise UnreadableFileError(f"{path.name} does not exist")
    try:
        with zipfile.ZipFile(path) as package:
            parts = {name: package.read(name) for name in package.namelist()}
        trees = {name: ET.fromstring(data) for name, data in parts.items() if name.endswith((".xml", ".rels"))}
        return _read_docx(trees) if path.suffix == ".docx" else _read_pptx(trees)
    except KeyError as exc:
        raise UnreadableFileError(f"{path.name} has no part or attribute {exc}") from exc
    except (zipfile.BadZipFile, zlib.error, EOFError, ET.ParseError, ValueError) as exc:
        raise UnreadableFileError(f"{path.name} is damaged: {exc}") from exc


def _shown(element: ET.Element) -> Iterator[ET.Element]:
    return (child for child in element if child.tag not in _NOT_SHOWN)


def _orientation(width: str, height: str) -> str:
    return "landscape" if int(width) > int(height) else "portrait"


def _targets(relations: ET.Element, folder: str) -> dict[str, str]:
    """Return the names of the parts that the relations of a part in a folder point to, by ID."""
    return {
        relation.attrib["Id"]: posixpath.normpath(posixpath.join("/", folder, relation.attrib["Target"]))[1:]
        for relation in relations.iter(f"{_REL}Relationship")
        if relation.get("TargetMode") != "External"
    }


def _theme_fonts(theme: ET.Element | None) -> dict[str, str]:
    """Return the typefaces of a theme by the names that text uses for them."""
    names: dict[str, str] = {}
    if theme is None:
        return names
    for size, short in (("major", "mj"), ("minor", "mn")):
        for script, word_names, slide_name in (
            ("latin", ("Ascii", "HAnsi"), "lt"),
            ("ea", ("EastAsia",), "ea"),
        ):
            face = theme.find(f".//{_A}{size}Font/{_A}{script}")
            typeface = face.get("typeface", "") if face is not None else ""
            names[f"+{short}-{slide_name}"] = typeface
            names.update({f"{size}{word_name}": typeface for word_name in word_names})
    return names


# DOCX


def _read_docx(trees: dict[str, ET.Element]) -> OfficeFile:
    result = OfficeFile()
    theme = next((tree for name, tree in trees.items() if name.startswith("word/theme/")), None)
    fonts = _DocxFonts(trees.get("word/styles.xml"), _theme_fonts(theme))
    reader = _DocxReader(result, fonts)
    document = trees["word/document.xml"]
    reader.read(document, None, ())
    if "word/footnotes.xml" in trees:
        reader.read(trees["word/footnotes.xml"], None, ())
    for part, is_sure in _headers_in_use(trees).items():
        _read_header(trees[part], result, fonts, is_sure=is_sure)
    for size in document.iter(f"{_W}pgSz"):
        result.orientations.append(_orientation(size.attrib[f"{_W}w"], size.attrib[f"{_W}h"]))
    result.pictures = sum(1 for _ in document.iter(f"{_A}blip"))
    result.math = "".join(text.text or "" for text in document.iter(f"{_M}t"))
    if "word/fontTable.xml" in trees:
        for font in trees["word/fontTable.xml"]:
            if any(child.tag.startswith(f"{_W}embed") for child in font):
                result.embedded_fonts.add(font.attrib[f"{_W}name"])
    return result


def _headers_in_use(trees: dict[str, ET.Element]) -> dict[str, bool]:
    """Return the header and footer parts that pages may show, and whether a page is sure to."""
    if "word/_rels/document.xml.rels" not in trees:
        return {}
    targets = _targets(trees["word/_rels/document.xml.rels"], "word")
    has_even = "word/settings.xml" in trees and _is_on(trees["word/settings.xml"], "evenAndOddHeaders")
    found: dict[str, bool] = {}
    # A section without a reference of its own uses the one of the section before it.
    current: dict[tuple[str, str], str] = {}
    for number, section in enumerate(trees["word/document.xml"].iter(f"{_W}sectPr")):
        for tag in (f"{_W}headerReference", f"{_W}footerReference"):
            for reference in section.findall(tag):
                current[tag, reference.attrib[f"{_W}type"]] = targets[reference.attrib[f"{_R}id"]]
        has_first = _is_on(section, "titlePg")
        start = section.find(f"{_W}type")
        # Such a section may lie on a page that shows the header of the section before it.
        shares_page = number > 0 and start is not None and start.get(f"{_W}val") in ("continuous", "nextColumn")
        for (_, pages), part in current.items():
            if (pages == "first" and not has_first) or (pages == "even" and not has_even):
                continue
            is_sure = not shares_page and (pages == "first" or not (has_first or has_even))
            found[part] = found.get(part, False) or is_sure
    return found


def _is_on(element: ET.Element, name: str) -> bool:
    switch = element.find(f"{_W}{name}")
    return switch is not None and switch.get(f"{_W}val") not in ("0", "false", "off")


def _read_header(part: ET.Element, result: OfficeFile, fonts: _DocxFonts, *, is_sure: bool) -> None:
    """Add the text, fonts and fixed rows of a header or footer; its text is not part of the body."""
    header = OfficeFile(fonts_by_character=result.fonts_by_character, hangul_fonts=result.hangul_fonts)
    _DocxReader(header, fonts, cut_fields=True).read(part, None, ())
    for text in _lines([*header.paragraphs, *itertools.chain(*header.tables)]):
        result.header_texts[text] = result.header_texts.get(text, False) or is_sure
    for row in header.fixed_rows:
        # A line with a page number is found on the page only by the parts around the number.
        result.fixed_rows.append(FixedRow(row.height, (*row.paragraphs, *_lines(row.paragraphs))))


def _lines(paragraphs: Iterable[str]) -> list[str]:
    return [line for paragraph in paragraphs for line in paragraph.split("\n") if line.strip()]


class _DocxFonts:
    """Finds the fonts a run asks for, through its styles."""

    def __init__(self, styles: ET.Element | None, theme: dict[str, str]) -> None:
        self._theme = theme
        self._styles: dict[str, ET.Element] = {}
        self._defaults: list[ET.Element] = []
        self._default_paragraph_style: str | None = None
        if styles is None:
            return
        self._defaults = styles.findall(f"{_W}docDefaults/{_W}rPrDefault/{_W}rPr/{_W}rFonts")
        for style in styles.findall(f"{_W}style"):
            style_id = style.get(f"{_W}styleId", "")
            self._styles[style_id] = style
            if style.get(f"{_W}type") == "paragraph" and style.get(f"{_W}default") in ("1", "true"):
                self._default_paragraph_style = style_id

    def of_run(self, run: ET.Element, outer_styles: tuple[str, ...]) -> tuple[set[str], set[str]]:
        """Return the Latin and the East Asian fonts; the nearest outer style comes first."""
        sources = run.findall(f"{_W}rPr/{_W}rFonts")
        run_style = run.find(f"{_W}rPr/{_W}rStyle")
        names = [run_style.get(f"{_W}val")] if run_style is not None else []
        for name in [*names, *(outer_styles or (self._default_paragraph_style,))]:
            sources += self._of_style(name)
        sources += self._defaults
        latin = {self._first(sources, "ascii"), self._first(sources, "hAnsi")}
        return latin - {""}, {self._first(sources, "eastAsia")} - {""}

    def _of_style(self, name: str | None) -> list[ET.Element]:
        found: list[ET.Element] = []
        seen: set[str | None] = set()
        while name in self._styles and name not in seen:
            seen.add(name)
            style = self._styles[name]
            found += style.findall(f"{_W}rPr/{_W}rFonts")
            parent = style.find(f"{_W}basedOn")
            name = parent.get(f"{_W}val") if parent is not None else None
        return found

    def _first(self, sources: list[ET.Element], slot: str) -> str:
        for source in sources:
            theme_name = source.get(f"{_W}{slot}Theme")
            if theme_name:
                return self._theme.get(theme_name, "")
            if source.get(f"{_W}{slot}"):
                return source.get(f"{_W}{slot}", "")
        return ""


class _DocxReader:
    """Collects paragraphs and tables into an OfficeFile.

    With `cut_fields`, a line break stands for each field, whose stored result (a page number, for
    example) may differ from what a page shows.
    """

    def __init__(self, result: OfficeFile, fonts: _DocxFonts, *, cut_fields: bool = False) -> None:
        self._result = result
        self._fonts = fonts
        self._cut_fields = cut_fields
        self._open_fields = 0

    def read(self, element: ET.Element, cell: list[str] | None, styles: tuple[str, ...]) -> None:
        """Read the blocks inside an element; paragraphs go to the given table cell, if any."""
        for child in _shown(element):
            if child.tag == f"{_W}tbl":
                self._read_table(child)
            elif child.tag == f"{_W}p":
                self._read_paragraph(child, cell, styles)
            else:
                self.read(child, cell, styles)

    def _read_table(self, table: ET.Element) -> None:
        style = table.find(f"{_W}tblPr/{_W}tblStyle")
        styles = (style.get(f"{_W}val", ""),) if style is not None else ()
        if _LAYOUT_STYLES.intersection(styles):
            self.read(table, None, styles)
            return
        cells: list[str] = []
        self._result.tables.append(cells)
        for row in _own(table, f"{_W}tr"):
            texts: list[str] = []
            for cell in _own(row, f"{_W}tc"):
                paragraphs: list[str] = []
                self.read(cell, paragraphs, styles)
                cells.append("".join(paragraphs))
                texts += paragraphs
            height = row.find(f"{_W}trPr/{_W}trHeight")
            if height is not None and height.get(f"{_W}hRule") == "exact":
                points = float(height.attrib[f"{_W}val"]) / _TWIPS_PER_PT
                self._result.fixed_rows.append(FixedRow(points, tuple(texts)))

    def _read_paragraph(self, paragraph: ET.Element, cell: list[str] | None, styles: tuple[str, ...]) -> None:
        own_style = paragraph.find(f"{_W}pPr/{_W}pStyle")
        if own_style is not None:
            styles = (own_style.get(f"{_W}val", ""), *styles)
        pieces: list[str] = []
        self._read_runs(paragraph, pieces, styles)
        target = self._result.paragraphs if cell is None else cell
        target.append("".join(pieces))

    def _read_runs(self, element: ET.Element, pieces: list[str], styles: tuple[str, ...]) -> None:
        for child in _shown(element):
            if child.tag == f"{_W}txbxContent":
                self.read(child, None, ())
            elif child.tag == f"{_W}r" and child.find(f"{_W}rPr/{_W}vanish") is None:
                text = "".join(_docx_run_text(child))
                pieces.append("\n" if self._is_in_field(child) and self._cut_fields else text)
                self._result.add_fonts(text, *self._fonts.of_run(child, styles))
                self._read_runs(child, pieces, styles)
            elif child.tag == f"{_W}fldSimple" and self._cut_fields:
                pieces.append("\n")
            elif child.tag != f"{_W}r":
                self._read_runs(child, pieces, styles)

    def _is_in_field(self, run: ET.Element) -> bool:
        marks = [mark.get(f"{_W}fldCharType") for mark in run.findall(f"{_W}fldChar")]
        self._open_fields += marks.count("begin") - marks.count("end")
        return bool(marks) or self._open_fields > 0


def _own(element: ET.Element, tag: str) -> Iterator[ET.Element]:
    """Yield the rows or cells of a table without those of the tables inside it."""
    for child in _shown(element):
        if child.tag == tag:
            yield child
        elif child.tag != f"{_W}tbl":
            yield from _own(child, tag)


def _docx_run_text(run: ET.Element) -> Iterator[str]:
    for child in run:
        if child.tag == f"{_W}t":
            yield child.text or ""
        elif child.tag in (f"{_W}tab", f"{_W}br", f"{_W}cr"):
            yield "\n"


# PPTX


def _read_pptx(trees: dict[str, ET.Element]) -> OfficeFile:
    result = OfficeFile()
    presentation = trees["ppt/presentation.xml"]
    size = presentation.find(f"{_P}sldSz")
    if size is None:
        raise KeyError("sldSz")
    result.orientations = [_orientation(size.attrib["cx"], size.attrib["cy"])]
    theme = _theme_fonts(trees.get("ppt/theme/theme1.xml"))
    targets = _targets(trees["ppt/_rels/presentation.xml.rels"], "ppt")
    slides = presentation.findall(f"{_P}sldIdLst/{_P}sldId")
    result.slides = len(slides)
    for number, slide in enumerate(slides, 1):
        tree = trees[targets[slide.attrib[f"{_R}id"]]]
        _PptxSlideReader(result, number, int(size.attrib["cy"]), theme).read(tree, in_group=False)
        result.pictures += sum(1 for _ in tree.iter(f"{_P}pic"))
        result.math += "".join(text.text or "" for text in tree.iter(f"{_M}t"))
    for font in presentation.findall(f"{_P}embeddedFontLst/{_P}embeddedFont/{_P}font"):
        result.embedded_fonts.add(font.attrib["typeface"])
    return result


class _PptxSlideReader:
    """Collects the text boxes and tables of one slide into an OfficeFile."""

    def __init__(self, result: OfficeFile, number: int, height: int, theme: dict[str, str]) -> None:
        self._result = result
        self._number = number
        self._height = height
        self._theme = theme

    def read(self, element: ET.Element, *, in_group: bool) -> None:
        """Read the shapes inside an element. Shapes in a group have no known place on the slide."""
        for child in _shown(element):
            if child.tag == f"{_P}sp":
                self._read_shape(child, in_group=in_group)
            elif child.tag == f"{_P}graphicFrame":
                self._read_frame(child, in_group=in_group)
            else:
                self.read(child, in_group=in_group or child.tag == f"{_P}grpSp")

    def _read_shape(self, shape: ET.Element, *, in_group: bool) -> None:
        body = shape.find(f"{_P}txBody")
        if body is None:
            return
        paragraphs = self._read_body(body)
        self._result.paragraphs += paragraphs
        place = shape.find(f"{_P}spPr/{_A}xfrm")
        properties = body.find(f"{_A}bodyPr")
        turned = (place is not None and place.get("rot", "0") != "0") or (
            properties is not None and properties.get("vert", "horz") != "horz"
        )
        offset = place.find(f"{_A}off") if place is not None else None
        extent = place.find(f"{_A}ext") if place is not None else None
        if offset is None or extent is None or in_group or turned:
            return
        left, top = int(offset.attrib["x"]), int(offset.attrib["y"])
        edges = (left, left + int(extent.attrib["cx"]), top, top + int(extent.attrib["cy"]))
        self._result.text_boxes.append(
            TextBox(self._number, *(edge / _EMU_PER_PT for edge in edges), tuple(paragraphs))
        )

    def _read_frame(self, frame: ET.Element, *, in_group: bool) -> None:
        place = frame.find(f"{_P}xfrm/{_A}off")
        for table in frame.iter(f"{_A}tbl"):
            rows = table.findall(f"{_A}tr")
            bodies = [cell.find(f"{_A}txBody") for row in rows for cell in row.findall(f"{_A}tc")]
            self._result.tables.append(["".join(self._read_body(body)) for body in bodies if body is not None])
            if place is not None and not in_group:
                bottom = int(place.attrib["y"]) + sum(int(row.attrib["h"]) for row in rows)
                self._result.table_bottoms.append(bottom / self._height)

    def _read_body(self, body: ET.Element) -> list[str]:
        texts = []
        for paragraph in body.findall(f"{_A}p"):
            pieces = []
            level = paragraph.find(f"{_A}pPr")
            number = int(level.get("lvl", "0")) + 1 if level is not None else 1
            inherited = body.find(f"{_A}lstStyle/{_A}lvl{number}pPr/{_A}defRPr")
            for run in paragraph:
                if run.tag == f"{_A}br":
                    pieces.append("\n")
                text = run.findtext(f"{_A}t")
                if text:
                    pieces.append(text)
                    sources = [source for source in (run.find(f"{_A}rPr"), inherited) if source is not None]
                    self._result.add_fonts(text, self._font(sources, "latin", "lt"), self._font(sources, "ea", "ea"))
            texts.append("".join(pieces))
        return texts

    def _font(self, sources: list[ET.Element], slot: str, theme_slot: str) -> set[str]:
        """Return the font of one script; text that names none may use either theme font."""
        for source in sources:
            face = source.find(f"{_A}{slot}")
            if face is not None and face.get("typeface"):
                name = face.attrib["typeface"]
                return {self._theme.get(name, "") if name.startswith("+") else name} - {""}
        return {self._theme.get(f"+{size}-{theme_slot}", "") for size in ("mj", "mn")} - {""}
