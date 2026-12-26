"""Check files against a PII matrix: Markdown, HTML, SVG, other text, DOCX, PPTX and PDF.

The check changes nothing. It reports places and never the value that it found, and it lists what it could
not read, so that nobody takes an unread file for a clean one.
"""
from __future__ import annotations

import dataclasses
import io
import itertools
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import kami_ko
import pii_drawings
import pii_markdown
import pii_policy
import pii_text

_OFFICE = {".docx", ".docm", ".dotx", ".dotm", ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"}
_MARKUP = {".html", ".htm", ".xhtml", ".svg", ".xml"}
_MARKDOWN = {".md", ".markdown"}
_MARKUP_START = re.compile(r"\s*<(?:!doctype|\?xml|html|svg)\b", re.IGNORECASE)
_PICTURES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".ico", ".emf", ".wmf", ".avif"}
# Fonts hold no text of the document. ".odttf" and ".fntdata" are the fonts inside DOCX and PPTX.
_FONTS = {".woff", ".woff2", ".ttf", ".otf", ".ttc", ".eot", ".odttf", ".fntdata"}
_FONT_STARTS = (b"wOFF", b"wOF2", b"OTTO", b"ttcf", b"\0\1\0\0")
_OLE_START = b"\xd0\xcf\x11\xe0"
# Parts that say something about a document but are not its content.
_ABOUT_PARTS = ("[Content_Types].xml", "docProps/", "customXml/")
_MASK = "***"

_PICTURE = "a picture: text inside it cannot be read"
_OUTLINE = "a picture of shapes without text: words that are drawn as shapes cannot be read"
_NO_TEXT = "not a text in UTF-8"
_NEVER_READ_IN_PDF = "comments, bookmarks, alternative texts of pictures, and words that are drawn as shapes"
# kami-ko puts a drawing into a document as shapes or pixels, and keeps it beside them as it was.
_SHAPES_SUFFIX = ".print.svg"


def check(
    target: Path, policy: pii_policy.Policy, classification: str, export_tools: Mapping[str, Any]
) -> dict[str, Any]:
    """Checks a file, or a folder with everything below it, for a classification that is not internal.

    The Pandoc of the kami-ko that `export_tools` of the user config names reads the Markdown.

    Returns:
        not_replaced: Findings {id, name, count, locations} of the blocked items.
        warnings: Findings of the items that only warn.
        inspected: The number of files whose content was read, also in part.
        not_inspected: Entries {file, where, reason, count} for what could not be read, one for each file
            and reason. `where` is the first place. The picture files of a folder share an entry.
        result: "found", "none_found" or "nothing_inspected".

    Raises:
        FileNotFoundError: The target does not exist.
    """
    if not target.exists():
        raise FileNotFoundError(f"File or folder not found: {target}")
    scan = _Scan(policy, classification)
    scan.export_tools = export_tools
    name = os.path.basename(os.path.abspath(target))
    if target.is_dir():
        scan.drawings = _drawings(target)
        scan.search_plain(name, ".", "folder name")
        _check_folder(scan, target)
    else:
        file = scan.masked(name)
        scan.search_plain(name, file, "file name")
        _check_file(scan, target, file)
    return scan.report()


def check_document(
    files: Sequence[Path],
    title: str | None,
    policy: pii_policy.Policy,
    classification: str,
    *,
    assets: Path | None = None,
) -> dict[str, Any]:
    """Checks the files of one document and, unless it is None, the title in the name of its folder.

    Args:
        files: The files of the document.
        title: The title, or None.
        policy: The matrix.
        classification: A classification that is not internal.
        assets: The folder where kami-ko keeps the drawings of the document. Their words are read there,
            because the files show them as shapes or pixels.

    Returns:
        The same as `check`. The folder is named "." there.
    """
    scan = _Scan(policy, classification)
    if title is not None:
        scan.search_plain(title, ".", "folder name")
    if assets:
        scan.drawings = _drawings(assets)
        scan.has_all_drawings = True
    for path in files:
        _check_file(scan, path, path.name)
        if path.suffix == ".pdf":
            # A PDF does not tell which drawing it shows, but it shows all of them.
            for drawing in dict.fromkeys(scan.drawings.values()):
                _check_content(scan, drawing.data, ".svg", path.name, drawing.label(scan))
    return scan.report()


def masked(name: str, policy: pii_policy.Policy, classification: str) -> str:
    """Returns a name without the values that are found in it."""
    return _Scan(policy, classification).masked(name)


@dataclasses.dataclass
class _Finding:
    item: pii_policy.Item
    count: int = 0
    locations: dict[tuple[str, str], None] = dataclasses.field(default_factory=dict)


class Findings:
    """The places of items, collected by item."""

    def __init__(self) -> None:
        self._findings: dict[str, _Finding] = {}

    def add(self, item: pii_policy.Item, file: str, where: str) -> None:
        finding = self._findings.setdefault(item.id, _Finding(item))
        finding.count += 1
        finding.locations[file, where] = None

    def listed(self) -> list[tuple[pii_policy.Item, dict[str, Any]]]:
        """Returns each item with its finding {id, name, count, locations}."""
        return [
            (
                finding.item,
                {
                    "id": finding.item.id,
                    "name": finding.item.name,
                    "count": finding.count,
                    "locations": [{"file": file, "where": where} for file, where in finding.locations],
                },
            )
            for finding in self._findings.values()
        ]


@dataclasses.dataclass(frozen=True)
class _Drawing:
    """A drawing with its words, as it was before it became shapes or pixels."""

    name: str
    data: bytes

    def label(self, scan: _Scan) -> str:
        return f"picture from {scan.masked(self.name)}"


class _Scan:
    """What a check has found, and what it could not read.

    Attributes:
        inspected: The number of files that were read.
        drawings: Drawings by the content of a file that shows them as shapes or pixels.
        has_all_drawings: Whether every drawing of the document is there.
        export_tools: Names the kami-ko to use.
    """

    def __init__(self, policy: pii_policy.Policy, classification: str) -> None:
        self.inspected = 0
        self.drawings: Mapping[bytes, _Drawing] = {}
        self.has_all_drawings = False
        self.export_tools: Mapping[str, Any] = {}
        self._policy = policy
        self._classification = classification
        self._findings = Findings()
        self._missed: dict[tuple[str, str], dict[str, Any]] = {}

    def search(self, readings: Iterable[pii_text.Reading], file: str, where: Callable[[int], str]) -> None:
        """Records the items in the readings of one source; `where` names a position in the source."""
        for place in self.places(readings):
            self.add(place.item, file, where(place.start))

    def add(self, item: pii_policy.Item, file: str, where: str) -> None:
        self._findings.add(item, file, where)

    def search_plain(self, text: str, file: str, where: str) -> None:
        self.search([pii_text.Reading.of(text)], file, lambda _: where)

    def masked(self, name: str) -> str:
        """Returns the name of a file, folder or part without the values that are found in it."""
        spans: list[tuple[int, int]] = []
        for place in self.places([pii_text.Reading.of(name)]):
            if spans and place.start < spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], place.end))
            else:
                spans.append((place.start, place.end))
        for start, end in reversed(spans):
            name = f"{name[:start]}{_MASK}{name[end:]}"
        return name

    def miss(self, file: str, where: str, reason: str) -> None:
        """Records something that could not be read; `where` is empty for a whole file."""
        is_picture_file = reason in (_PICTURE, _OUTLINE) and not where
        group = str(PurePosixPath(file).parent) if is_picture_file else f"file {file}"
        entry = self._missed.setdefault((group, reason), {"file": file, "where": where, "reason": reason, "count": 0})
        entry["count"] += 1

    def report(self) -> dict[str, Any]:
        blocked = self._listed("block")
        warnings = self._listed("warn")
        if blocked or warnings:
            result = "found"
        else:
            result = "none_found" if self.inspected else "nothing_inspected"
        return {
            "not_replaced": blocked,
            "warnings": warnings,
            "inspected": self.inspected,
            "not_inspected": list(self._missed.values()),
            "result": result,
        }

    def places(self, readings: Iterable[pii_text.Reading]) -> list[pii_text.Place]:
        """Returns the places of the items that the matrix does not allow."""
        places = pii_text.find_places(self._policy, readings)
        return [place for place in places if pii_policy.action(place.item, self._classification) != "allow"]

    def _listed(self, action: str) -> list[dict[str, Any]]:
        return [
            finding
            for item, finding in self._findings.listed()
            if pii_policy.action(item, self._classification) == action
        ]


def _check_folder(scan: _Scan, folder: Path) -> None:
    def shown(path: str) -> str:
        parts = Path(path).relative_to(folder).parts
        # A value can be one of the names, or run over two of them.
        return scan.masked("/".join(map(scan.masked, parts))) or "."

    def miss_folder(error: OSError) -> None:
        scan.miss(shown(error.filename), "", f"the folder cannot be opened ({error.strerror})")

    for parent, folders, files in os.walk(folder, onerror=miss_folder):
        folders.sort()
        for name in folders:
            path = os.path.join(parent, name)
            scan.search_plain(name, shown(path), "folder name")
            if os.path.islink(path):
                scan.miss(shown(path), "", "a link to a folder, which is not followed")
        for name in sorted(files):
            path = os.path.join(parent, name)
            scan.search_plain(name, shown(path), "file name")
            _check_file(scan, Path(path), shown(path))


def _drawings(folder: Path) -> dict[bytes, _Drawing]:
    """Finds the drawings below a folder that kami-ko also wrote as shapes and pixels."""
    found: dict[bytes, _Drawing] = {}
    for shapes in sorted(folder.rglob(f"*{_SHAPES_SUFFIX}")):
        source = shapes.with_name(shapes.name.removesuffix(_SHAPES_SUFFIX) + ".svg")
        try:
            drawing = _Drawing(f"{folder.name}/{source.relative_to(folder).as_posix()}", source.read_bytes())
            for copy in (shapes, source.with_suffix(".png")):
                found[copy.read_bytes()] = drawing
        except OSError:
            continue  # What has no source is listed as not inspected where it is met.
    return found


def _check_file(scan: _Scan, path: Path, file: str) -> None:
    suffix = path.suffix.lower()
    if suffix in _FONTS:
        return
    if not path.is_file():
        scan.miss(file, "", "not a regular file, or a link to nothing")
        return
    try:
        data = path.read_bytes()
    except OSError as exc:
        scan.miss(file, "", f"the file cannot be opened ({exc.strerror})")
        return
    if suffix in _OFFICE:
        read = _check_office(scan, data, file)
    elif suffix == ".pdf" or data.startswith(b"%PDF-"):
        read = _check_pdf(scan, path, file)
    else:
        read = _check_content(scan, data, suffix, file, "")
    scan.inspected += read


def _check_content(scan: _Scan, data: bytes, suffix: str, file: str, where: str) -> bool:
    """Checks a file, or a file inside another one, and returns whether it was read."""
    if suffix in _FONTS or data.startswith(_FONT_STARTS):
        return False
    drawing = scan.drawings.get(data)
    if drawing:
        data, suffix = drawing.data, ".svg"
        where = f"{where}, {drawing.label(scan)}".removeprefix(", ")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        scan.miss(file, where, _PICTURE if suffix in _PICTURES else _NO_TEXT)
        return False

    def named(position: int) -> str:
        return where or pii_text.line_at(text, position)

    reading, embedded = pii_text.split_embedded(text)
    is_markup = suffix in _MARKUP or _MARKUP_START.match(text)
    pictures = pii_drawings.drawings(reading, text) if is_markup else []
    readings = (pii_text.markup_readings if is_markup else pii_text.text_readings)(reading)
    if suffix not in _MARKDOWN or not _check_markdown(scan, text, readings, file):
        scan.search(itertools.chain(readings, *(picture.joined for picture in pictures)), file, named)
    for picture in pictures:
        if picture.is_outline:
            scan.miss(file, where if suffix == ".svg" else named(picture.start), _OUTLINE)
    for inner in embedded:
        inner_where = f"{named(inner.start)}, embedded {scan.masked(inner.media_type)}"
        if inner.data is None:
            scan.miss(file, inner_where, "the embedded file is damaged")
        elif "font" not in inner.media_type:
            kind = ""
            if inner.media_type.startswith("image/"):
                kind = ".svg" if "svg" in inner.media_type else ".png"
            _check_content(scan, inner.data, kind, file, inner_where)
    # The title of a picture of shapes says nothing about its words.
    return suffix != ".svg" or not any(picture.is_outline for picture in pictures)


def _check_markdown(scan: _Scan, source: str, readings: Iterable[pii_text.Reading], file: str) -> bool:
    """Checks what Pandoc reads in Markdown, and what it shows nowhere, and returns whether Pandoc could read it."""
    try:
        page = pii_markdown.Page(kami_ko.pandoc(kami_ko.find_kami_ko(scan.export_tools)), source)
    except (FileNotFoundError, kami_ko.KamiKoError, ValueError) as exc:
        reason = f"read without Pandoc, so a phrase with signs of Markdown in it can be missed: {exc}"
        scan.miss(file, "", scan.masked(reason))
        return False
    parts: list[tuple[int, pii_text.Place]] = []
    for number, unit in enumerate(page.units):
        ways = unit.readings()
        if unit.kind in ("code", "html", "tex"):
            ways += pii_text.text_readings(ways[0])
        parts += [(number, place) for place in scan.places(ways) if place.start < place.end]
    written = scan.places(readings)
    page.locate(
        ((number, place.start, place.end) for number, place in parts), ((place.start, place.end) for place in written)
    )
    found = [place for place in written if not page.ends_of((place.start, place.end))]
    known = {place.item.id for place in found}
    for number, place in parts:
        span = page.span_of(number, place.start, place.end)
        if span:
            found.append(pii_text.Place(place.item, (span,)))
        elif page.units[number].kind not in pii_markdown.FOLLOWING and place.item.id not in known:
            scan.add(place.item, file, page.line_of(number, place.start, place.end))
    for place in pii_text.united_places(found):
        scan.add(place.item, file, page.line(place.start))
    return True


def _check_office(scan: _Scan, data: bytes, file: str) -> bool:
    try:
        package = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        old = data.startswith(_OLE_START)
        scan.miss(file, "", "encrypted or in the format of an old Office" if old else "the file is damaged")
        return False
    with package:
        parts = [part for part in package.infolist() if not part.is_dir()]
        if any(part.flag_bits & 1 for part in parts):
            scan.miss(file, "", "the file is encrypted")
            return False
        read = False
        for part in parts:
            name = scan.masked(part.filename)
            scan.search_plain(part.filename, file, f"{name} (part name)")
            is_content = not part.filename.startswith(_ABOUT_PARTS) and not part.filename.endswith(".rels")
            read |= _check_part(scan, package, part, file, name) and is_content
    if not read:
        scan.miss(file, "", "no content could be read")
    return read


def _check_part(scan: _Scan, package: zipfile.ZipFile, part: zipfile.ZipInfo, file: str, where: str) -> bool:
    try:
        data = package.read(part)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, OSError, ValueError):
        scan.miss(file, where, "the part is damaged")
        return False
    if not part.filename.endswith((".xml", ".rels", ".vml")):
        return _check_content(scan, data, PurePosixPath(part.filename).suffix.lower(), file, where)
    try:
        texts = list(_office_texts(ET.fromstring(data), None))
    except (ET.ParseError, ValueError, LookupError, RecursionError):
        scan.miss(file, where, "the part is no valid XML")
        return False
    scan.search_plain(pii_text.BREAK.join(texts), file, where)
    return True


def _office_texts(element: ET.Element, pieces: dict[str, list[str]] | None) -> Iterator[str]:
    """Yields the attributes and texts of an element and everything in it.

    Args:
        element: An element of an Office part.
        pieces: The texts of the paragraph around it by the element that holds them, so that shown text
            is not mixed with field codes and deleted text; None outside a paragraph.
    """
    name = element.tag.rpartition("}")[2]
    # With their names, because "password" is what tells that a value is a secret.
    attributes = [
        f'{key.rpartition("}")[2]}="{value}"' for key, value in element.items() if not pii_text.is_vocabulary(value)
    ]
    if attributes:
        yield " ".join(attributes)

    own: dict[str, list[str]] | None = {} if name == "p" else pieces
    if own is None:
        yield element.text or ""
    elif name in ("br", "cr", "tab"):
        own.setdefault("t", []).append("\n")
    elif name == "noBreakHyphen":
        own.setdefault("t", []).append("-")
    elif element.text:
        own.setdefault(name, []).append(element.text)
    for child in element:
        yield from _office_texts(child, own)
        if child.tail and not child.tail.isspace():
            yield child.tail
    if name == "p" and own:
        yield from map("".join, own.values())


def _check_pdf(scan: _Scan, path: Path, file: str) -> bool:
    if not shutil.which("pdftotext"):
        scan.miss(file, "", "pdftotext (poppler-utils) is not installed")
        return False
    text = _poppler("pdftotext", "-enc", "UTF-8", path, "-")
    if text is None:
        scan.miss(file, "", "pdftotext cannot read the file: it is damaged or encrypted")
        return False

    scan.search(_pdf_readings(text), file, lambda position: f"page {text.count(chr(12), 0, position) + 1}")
    _check_pdf_information(scan, path, file)
    _check_pdf_extras(scan, path, file)
    if not text.strip():
        scan.miss(file, "", "the pages hold no text that can be read, as in a scan")
        return False
    where = _NEVER_READ_IN_PDF
    if scan.has_all_drawings:
        where += " in pictures other than the drawings in assets/"
    scan.miss(file, where, "never read, and whether the file has any is not known")
    return True


def _pdf_readings(text: str) -> Iterator[pii_text.Reading]:
    """Yields the text of a PDF, and once more with the words that a line end cuts put together."""
    reading = pii_text.Reading.of(text)
    reading = reading.edited(
        (*match.span(), pii_text.BREAK) for match in re.finditer(r"\n[ \t]*\n\s*", reading.text)
    )
    yield reading
    joined = reading.edited((*match.span(), "") for match in re.finditer(r"[ \t]*[\r\n\f]+", reading.text))
    yield dataclasses.replace(joined, phrases_only=True)


def _check_pdf_information(scan: _Scan, path: Path, file: str) -> None:
    where = "document information"
    information = _poppler("pdfinfo", "-enc", "UTF-8", path)
    if information is None:
        scan.miss(file, where, "pdfinfo (poppler-utils) is not installed or cannot read it")
    else:
        scan.search_plain(information, file, where)
        for label, option in (("Custom Metadata", "-custom"), ("Metadata Stream", "-meta")):
            if not re.search(rf"^{label}:\s+yes", information, re.MULTILINE):
                continue
            metadata = _poppler("pdfinfo", "-enc", "UTF-8", option, path)
            if metadata is None:
                scan.miss(file, label.lower(), f"pdfinfo {option} cannot read it")
            else:
                reading, _ = pii_text.split_embedded(metadata)
                scan.search(pii_text.markup_readings(reading), file, lambda _, label=label: label.lower())


def _check_pdf_extras(scan: _Scan, path: Path, file: str) -> None:
    """Checks the link addresses, and lists the pictures and attached files."""
    links = _poppler("pdfinfo", "-enc", "UTF-8", "-url", path)
    if links is None:
        scan.miss(file, "link addresses", "pdfinfo -url (poppler-utils) is missing or cannot read them")
    else:
        scan.search_plain(links, file, "link addresses")

    attached = _poppler("pdfdetach", "-enc", "UTF-8", "-list", path)
    if attached is None:
        scan.miss(file, "attached files", "pdfdetach (poppler-utils) is missing or cannot read them")
    else:
        for name in re.findall(r"^\d+: (.*)", attached, re.MULTILINE):
            where = f"attached file {scan.masked(name)}"
            scan.search_plain(name, file, where)
            scan.miss(file, where, "an attached file is not read")

    pictures = _poppler("pdfimages", "-list", path)
    if pictures is None:
        scan.miss(file, "pictures", "pdfimages (poppler-utils) is missing or cannot list them")
    else:
        for page in re.findall(r"^\s*(\d+)\s+\d+\s+image\s", pictures, re.MULTILINE):
            scan.miss(file, f"pictures on page {page}", _PICTURE)


def _poppler(tool: str, *arguments: str | Path) -> str | None:
    """Returns what a poppler tool prints, or None when it is missing or fails."""
    # An absolute path never looks like an option.
    command = [tool, *(str(part.absolute()) if isinstance(part, Path) else part for part in arguments)]
    try:
        done = subprocess.run(command, capture_output=True, check=False)
    except FileNotFoundError:
        return None
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else None
