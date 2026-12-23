"""Read the text and tables that report.html shows, so that the Office file can be compared with them."""
from __future__ import annotations

import dataclasses
from html.parser import HTMLParser

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_INLINE = {
    "a", "abbr", "b", "br", "cite", "code", "del", "em", "font", "i", "ins", "kbd", "label", "mark", "q", "s",
    "samp", "small", "span", "strong", "sub", "sup", "u", "var", "wbr",
}
# Not part of the text of the document, or drawn as a formula or picture in the Office file.
_SKIPPED_TAGS = {
    "script", "style", "template", "head", "nav", "button", "details", "math", "mjx-container",
}
_SKIPPED_CLASSES = {"footnote-ref", "footnote-back"}
_CELL_ROLES = {"cell", "columnheader", "rowheader"}


@dataclasses.dataclass(frozen=True)
class ReportText:
    """What a report shows.

    Attributes:
        texts: Text outside tables, one entry for each block or part between formulas.
        tables: The cell texts of each table.
        pictures: Number of pictures that are neither tables nor formulas.
        has_cover: Whether kami-ko's cover is there, which a DOCX does not have.
    """

    texts: list[str]
    tables: list[list[str]]
    pictures: int
    has_cover: bool


def read_report_html(text: str) -> ReportText:
    """Read the slides of a report, or its main part, or its whole body when it has neither."""
    parser = _ReportParser()
    parser.feed(text)
    parser.close()
    region = next((name for name in ("slide", "main") if parser.texts[name] or parser.tables[name]), "body")
    texts = parser.texts[region]
    if region != "slide":
        texts = parser.texts["title"] + texts
    # An element with the role of a table may only wrap the real one.
    tables = [cells for cells in parser.tables[region] if cells]
    return ReportText(texts, tables, parser.pictures[region], parser.has_cover)


@dataclasses.dataclass
class _Element:
    tag: str
    region: str
    skipped: bool
    in_table: bool = False
    is_cell: bool = False
    holds_pieces: bool = False


class _ReportParser(HTMLParser):
    """Sorts text and tables by the region of the page they are in."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.texts: dict[str, list[str]] = {name: [] for name in ("slide", "main", "title", "cover", "body")}
        self.tables: dict[str, list[list[str]]] = {name: [] for name in self.texts}
        self.pictures = dict.fromkeys(self.texts, 0)
        self.has_cover = False
        self._open = [_Element("", "body", skipped=False)]
        self._block: list[str] = []
        self._cell: list[str] | None = None
        # kami-ko cuts a long table into several drawings, each with the header row.
        self._pieces_drawn: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        classes = set(attributes.get("class", "").split())
        parent = self._open[-1]
        role = attributes.get("role", "")
        is_table = tag == "table" or role == "table"
        hidden = parent.skipped or attributes.get("aria-hidden") == "true"
        if not hidden and (tag == "img" or (tag == "svg" and not is_table)):
            self.pictures[parent.region] += 1
        skipped = (
            hidden
            or tag in _SKIPPED_TAGS
            or (tag in ("header", "footer") and parent.region == "body")
            or bool(classes & _SKIPPED_CLASSES)
            or (tag == "svg" and not is_table)
        )
        if tag not in _INLINE or skipped:
            self._end_block(parent.region)
        if tag in _VOID:
            return
        in_table = is_table or parent.in_table
        element = _Element(tag, self._region(tag, classes, parent.region), skipped, in_table)
        self._open.append(element)
        if skipped:
            return
        if "kami-table-pages" in classes:
            element.holds_pieces = True
            self._pieces_drawn = 0
        if is_table:
            self._start_table(element.region)
        elif in_table and (tag in ("td", "th") or role in _CELL_ROLES or (tag == "text" and self._cell is None)):
            element.is_cell = True
            element.skipped = role == "columnheader" and (self._pieces_drawn or 0) > 1
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID or all(element.tag != tag for element in self._open):
            return
        while True:
            element = self._open.pop()
            self._close(element)
            if element.tag == tag:
                return

    def handle_data(self, data: str) -> None:
        if self._open[-1].skipped:
            return
        if self._cell is not None:
            self._cell.append(data)
        else:
            self._block.append(data)

    def close(self) -> None:
        super().close()
        self._end_block(self._open[-1].region)

    def _region(self, tag: str, classes: set[str], parent: str) -> str:
        if tag == "section" and "slide" in classes:
            return "slide"
        # kami-ko puts the page before the contents list outside <main>; a DOCX has it in the body.
        if tag == "main" or "kami-before-toc" in classes:
            return "main"
        if tag == "section" and "cover" in classes:
            self.has_cover = True
            return "cover"
        return "title" if "cover-title" in classes else parent

    def _start_table(self, region: str) -> None:
        if self._pieces_drawn is not None:
            self._pieces_drawn += 1
        if self._pieces_drawn is None or self._pieces_drawn == 1:
            self.tables[region].append([])

    def _close(self, element: _Element) -> None:
        if element.is_cell and self._cell is not None:
            if not element.skipped:
                self.tables[element.region][-1].append("".join(self._cell))
            self._cell = None
        if element.tag not in _INLINE or element.skipped:
            self._end_block(element.region)
        if element.holds_pieces:
            self._pieces_drawn = None

    def _end_block(self, region: str) -> None:
        text = "".join(self._block)
        self._block = []
        if text.strip():
            self.texts[region].append(text)
