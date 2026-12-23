"""Read what a DOCX or PPTX file says about itself: text, tables, page shape and fonts."""
from __future__ import annotations

import dataclasses
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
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
    """A PPTX text box; the vertical edges are in points from the top of the slide."""

    slide: int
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
        math: Text of the formulas, which is not part of the paragraphs.
        pictures: Number of pictures.
        orientations: "portrait" or "landscape" per section, or one value for all slides.
        slides: Number of slides; None for a DOCX.
        text_boxes: Text boxes whose place on the slide is known.
        table_bottoms: Lower edge of each PPTX table as a share of the slide height.
        fixed_rows: Table rows with an exact height.
        fonts_by_character: The fonts asked for wherever a character occurs.
        hangul_fonts: The fonts asked for by text with Hangul.
        embedded_fonts: The fonts inside the file.
    """

    paragraphs: list[str] = dataclasses.field(default_factory=list)
    tables: list[list[str]] = dataclasses.field(default_factory=list)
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
    reader = _DocxReader(result, _DocxFonts(trees.get("word/styles.xml"), _theme_fonts(theme)))
    document = trees["word/document.xml"]
    reader.read(document, None, ())
    if "word/footnotes.xml" in trees:
        reader.read(trees["word/footnotes.xml"], None, ())
    for size in document.iter(f"{_W}pgSz"):
        result.orientations.append(_orientation(size.attrib[f"{_W}w"], size.attrib[f"{_W}h"]))
    result.pictures = sum(1 for _ in document.iter(f"{_A}blip"))
    result.math = "".join(text.text or "" for text in document.iter(f"{_M}t"))
    if "word/fontTable.xml" in trees:
        for font in trees["word/fontTable.xml"]:
            if any(child.tag.startswith(f"{_W}embed") for child in font):
                result.embedded_fonts.add(font.attrib[f"{_W}name"])
    return result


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
    """Collects paragraphs and tables into an OfficeFile."""

    def __init__(self, result: OfficeFile, fonts: _DocxFonts) -> None:
        self._result = result
        self._fonts = fonts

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
                pieces.append(text)
                self._result.add_fonts(text, *self._fonts.of_run(child, styles))
                self._read_runs(child, pieces, styles)
            elif child.tag != f"{_W}r":
                self._read_runs(child, pieces, styles)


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
    targets = {
        relation.attrib["Id"]: posixpath.normpath(posixpath.join("ppt", relation.attrib["Target"]))
        for relation in trees["ppt/_rels/presentation.xml.rels"].iter(f"{_REL}Relationship")
        if relation.get("TargetMode") != "External"
    }
    slides = presentation.findall(f"{_P}sldIdLst/{_P}sldId")
    result.slides = len(slides)
    for number, slide in enumerate(slides, 1):
        tree = trees[targets[slide.attrib[f"{_R}id"]].removeprefix("/")]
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
        top, height = int(offset.attrib["y"]), int(extent.attrib["cy"])
        self._result.text_boxes.append(
            TextBox(self._number, top / _EMU_PER_PT, (top + height) / _EMU_PER_PT, tuple(paragraphs))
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
