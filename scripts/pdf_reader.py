"""Read a PDF with the poppler command line tools: words, drawn letters, fonts and page pictures."""
from __future__ import annotations

import dataclasses
import html
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

_TOOLS = ("pdftotext", "pdftocairo", "pdffonts", "pdftoppm")
_IMAGE_DPI = 110
_PAGE_RE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', re.DOTALL)
_WORD_RE = re.compile(
    r'<word xMin="(-?[\d.]+)" yMin="(-?[\d.]+)" xMax="(-?[\d.]+)" yMax="(-?[\d.]+)">(.*?)</word>', re.DOTALL
)
_FONT_TYPE_RE = re.compile(r"\s+(?:Type|TrueType|CID)")
_SVG = "{http://www.w3.org/2000/svg}"
_HREF = "{http://www.w3.org/1999/xlink}href"

Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Matrix = (1, 0, 0, 1, 0, 0)


@dataclasses.dataclass(frozen=True)
class Word:
    """A word and its box in points from the top left corner of the page."""

    text: str
    left: float
    top: float
    right: float
    bottom: float

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


@dataclasses.dataclass(frozen=True)
class Page:
    """A page; its words keep the order in which the PDF draws them."""

    width: float
    height: float
    words: tuple[Word, ...]


@dataclasses.dataclass(frozen=True)
class Glyph:
    """One drawn letter: the SVG path of its shape and the point where it was placed."""

    path: str
    x: float
    y: float


def require_poppler() -> None:
    """Raise FileNotFoundError when a poppler tool is not on PATH."""
    missing = [tool for tool in _TOOLS if not shutil.which(tool)]
    if missing:
        raise FileNotFoundError(f"poppler-utils is required for export-check; not on PATH: {missing}")


def read_pages(pdf: Path) -> list[Page]:
    """Return the pages of a PDF.

    Raises:
        ValueError: poppler cannot read the file.
    """
    output = _run(["pdftotext", "-raw", "-bbox", str(pdf), "-"])
    pages = []
    for width, height, body in _PAGE_RE.findall(output):
        words = [Word(html.unescape(text), *map(float, box)) for *box, text in _WORD_RE.findall(body)]
        pages.append(Page(float(width), float(height), tuple(words)))
    if not pages:
        raise ValueError(f"The PDF has no pages: {pdf.name}")
    return pages


def font_names(pdf: Path) -> list[str]:
    """Return the names of the fonts in a PDF without their subset prefix."""
    rows = _run(["pdffonts", str(pdf)]).splitlines()[2:]
    return [_FONT_TYPE_RE.split(row, maxsplit=1)[0].strip().rpartition("+")[2] for row in rows]


def write_images(pdf: Path, folder: Path, prefix: str) -> list[Path]:
    """Write one PNG per page and return the files in page order."""
    _run(["pdftoppm", "-r", str(_IMAGE_DPI), "-png", str(pdf), str(folder / prefix)])
    return sorted(folder.glob(f"{prefix}-*.png"))


def read_glyphs(pdf: Path, page_number: int) -> list[Glyph]:
    """Return every letter drawn on a page (the first page is 1)."""
    number = str(page_number)
    root = ET.fromstring(_run(["pdftocairo", "-svg", "-f", number, "-l", number, str(pdf), "-"]))
    named = {name: element for element in root.iter() if (name := element.get("id"))}
    return [glyph for child in root if child.tag != f"{_SVG}defs" for glyph in _glyphs_in(child, _IDENTITY, named)]


def _glyphs_in(element: ET.Element, matrix: Matrix, named: dict[str, ET.Element]) -> Iterator[Glyph]:
    matrix = _multiply(matrix, _transform(element))
    if element.tag != f"{_SVG}use":
        for child in element:
            yield from _glyphs_in(child, matrix, named)
        return
    name = element.get(_HREF, "").removeprefix("#")
    x, y = float(element.get("x", 0)), float(element.get("y", 0))
    if name.startswith("glyph"):
        a, b, c, d, e, f = matrix
        shape = named[name].find(f"{_SVG}path")
        if shape is not None and shape.get("d"):
            yield Glyph(shape.get("d", ""), a * x + c * y + e, b * x + d * y + f)
    elif name in named:
        yield from _glyphs_in(named[name], _multiply(matrix, (1, 0, 0, 1, x, y)), named)


def _transform(element: ET.Element) -> Matrix:
    text = element.get("transform", "")
    if not text.startswith("matrix("):
        return _IDENTITY
    a, b, c, d, e, f = (float(value) for value in re.split(r"[,\s]+", text[7:-1].strip()))
    return (a, b, c, d, e, f)


def _multiply(outer: Matrix, inner: Matrix) -> Matrix:
    a, b, c, d, e, f = outer
    g, h, i, j, k, m = inner
    return (a * g + c * h, b * g + d * h, a * i + c * j, b * i + d * j, a * k + c * m + e, b * k + d * m + f)


def _run(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, check=False)
    if done.returncode != 0:
        reason = done.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"{command[0]} failed with exit code {done.returncode}: {reason}")
    return done.stdout.decode("utf-8", errors="replace")
