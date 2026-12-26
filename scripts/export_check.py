"""Check the Office file of one round against its HTML, PDF and form before it is delivered.

    ROUND/
      report.html  report.pdf  report.docx | report.pptx
      facts.json               tables named by report[].tables or slides[].tables are the ones shown
      rfm/form.json            the form; `outputs`, `tables`, `orientation` and `page_limit` are read
      rfm/export_review.json   {schema_version, reviewer, renderer, pages: [{page, verdict, note?}]},
                               verdict is "ok", "clipped" or "overlap", renderer the `renderer` of
                               the result whose pictures were seen; read for the final check only,
                               and refused when it is older than a report.* file or when this check
                               used another renderer
      rfm/export_check.json    the result, written here; an older one is removed first
      rfm/export_pages/        one picture per rendered page, for the reviewer

A draft is rendered with LibreOffice, the final file with Word or PowerPoint when this PC has them.
"""
from __future__ import annotations

import collections
import dataclasses
import itertools
import json
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import glyph_outlines
import kami_ko
import office_files
import office_render
import pdf_reader
import report_html

OFFICE_KINDS = ("docx", "pptx")
_VERDICTS = ("ok", "clipped", "overlap")
_DEFAULT_TIMEOUT_S = 120
_TOOL_KEYS = {"kami_ko", "libreoffice", "powershell", "timeout_s"}

# Words may stick out of the page by the empty edge of their box.
_PAGE_MARGIN_PT = 1.0
# Boxes of words on normal neighbouring lines share up to a fifth of their height.
_OVERLAP_SHARE = 0.4
_OVERLAP_WIDTH_PT = 1.0
# A word box is about 1.2 times the font size, which is the height that letters need.
_LETTER_SHARE = 0.8
_MAX_EXAMPLES = 5
_MAX_EXAMPLE_LENGTH = 60

_HANGUL_RE = re.compile(r"[가-힣ㄱ-ㆎ]")
_LATIN_RE = re.compile(r"[A-Za-z0-9]")
_INVISIBLE_RE = re.compile(r"[\s\u00ad\u200b-\u200d\u2060\ufeff]+")
_FONT_FAMILY = "Pretendard"
# The names PDF files use for the Korean names of Windows fonts.
_FONT_ALIASES = {"맑은고딕": "malgungothic", "바탕": "batang", "돋움": "dotum", "굴림": "gulim", "궁서": "gungsuh"}


@dataclasses.dataclass
class _Findings:
    """The blocks and warnings found so far."""

    blocks: list[dict[str, str]] = dataclasses.field(default_factory=list)
    warnings: list[dict[str, str]] = dataclasses.field(default_factory=list)

    def block(self, code: str, detail: str) -> None:
        self.blocks.append({"code": code, "detail": detail})

    def warn(self, code: str, detail: str) -> None:
        self.warnings.append({"code": code, "detail": detail})


@dataclasses.dataclass(frozen=True)
class _Round:
    """The files that an Office file is compared with."""

    folder: Path
    form: dict[str, Any]
    report: report_html.ReportText
    table_count: int
    pdf_pages: list[pdf_reader.Page]


@dataclasses.dataclass(frozen=True)
class _Rendering:
    pdf: Path
    pages: list[pdf_reader.Page]


@dataclasses.dataclass(frozen=True)
class _Tools:
    """Programs to render with; None means this PC does not have it."""

    libreoffice: str | None
    powershell: str | None
    timeout_s: int


def run_export_check(folder: Path, *, final: bool, export_tools: Mapping[str, Any]) -> dict[str, Any]:
    """Check one round, write rfm/export_check.json and the page pictures, and return the result.

    Args:
        folder: Folder of the round.
        final: Render with Word or PowerPoint if possible and require the reviewer's verdicts.
        export_tools: `export_tools` of the user config.

    Raises:
        FileNotFoundError: A file of the round, poppler or the fonts of kami-ko are missing.
        ValueError: A file of the round or export_tools is malformed.
        kami_ko.KamiKoError: kami-ko does not run, so its fonts are unknown.
    """
    record = folder / "rfm/export_check.json"
    # A check that stops halfway must not leave the result of an earlier one.
    record.unlink(missing_ok=True)
    tools = _resolve_tools(export_tools)
    pdf_reader.require_poppler()
    fonts = kami_ko.fonts_folder(export_tools)
    current = _read_round(folder)
    pictures = folder / "rfm/export_pages"
    if pictures.exists():
        shutil.rmtree(pictures)
    findings = _Findings()
    renderer = "none"
    images: list[Path] = []
    kinds = _office_kinds(current)
    if kinds:
        _warn_missing_tools(tools, final, findings)
    for kind in kinds:
        path = folder / f"report.{kind}"
        try:
            office = office_files.read_office_file(path)
        except office_files.UnreadableFileError as exc:
            findings.block("unreadable", str(exc))
            continue
        _check_structure(office, path.name, current, findings)
        with tempfile.TemporaryDirectory(prefix="rfm-export-check-") as work:
            renderer, rendering = _render(path, Path(work), tools, fonts, final, findings)
            if rendering:
                _check_rendering(office, path.name, rendering, current, fonts, findings)
                pictures.mkdir(exist_ok=True)
                images += pdf_reader.write_images(rendering.pdf, pictures, kind)
    if final:
        _check_review(folder / "rfm/export_review.json", len(images), renderer, findings)
    result = {
        "ok": not findings.blocks,
        "mode": "final" if final else "draft",
        "renderer": renderer,
        "blocks": findings.blocks,
        "warnings": findings.warnings,
        "pages": [image.relative_to(folder).as_posix() for image in images],
    }
    record.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


# Input


def _resolve_tools(settings: Mapping[str, Any]) -> _Tools:
    unknown = sorted(set(settings) - _TOOL_KEYS)
    if unknown:
        raise ValueError(f"Unknown keys in export_tools: {unknown}. Allowed keys: {sorted(_TOOL_KEYS)}")
    timeout_s = settings.get("timeout_s", _DEFAULT_TIMEOUT_S)
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or timeout_s <= 0:
        raise ValueError(f"export_tools.timeout_s must be a positive whole number: {timeout_s!r}")
    return _Tools(
        _find_program(settings, "libreoffice", "soffice"),
        _find_program(settings, "powershell", "powershell.exe"),
        timeout_s,
    )


def _find_program(settings: Mapping[str, Any], key: str, command: str) -> str | None:
    """Return the program a setting names; without a setting, look on PATH."""
    value = settings.get(key)
    if value is None:
        return shutil.which(command)
    if value == "none":
        return None
    program = shutil.which(str(value))
    if program is None:
        raise FileNotFoundError(f"export_tools.{key} is not a program: {value}")
    return program


def _read_round(folder: Path) -> _Round:
    if not folder.is_dir():
        raise FileNotFoundError(f"Round folder not found: {folder}")
    names = ("rfm/form.json", "report.html", "report.pdf", "facts.json")
    missing = [name for name in names if not (folder / name).is_file()]
    if missing:
        raise FileNotFoundError(f"The round {folder} has no {', '.join(missing)}")
    form = _read_object(folder / "rfm/form.json")
    limit = form.get("page_limit")
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
        raise ValueError(f"form.json: page_limit {limit!r} must be a positive whole number")
    report = report_html.read_report_html((folder / "report.html").read_text(encoding="utf-8"))
    if not report.texts and not report.tables:
        raise ValueError(f"report.html shows no text: {folder / 'report.html'}")
    facts = _read_object(folder / "facts.json")
    shown = [*(facts.get("report") or []), *(facts.get("slides") or [])]
    table_count = sum(len(item.get("tables") or []) for item in shown if isinstance(item, dict))
    pages = pdf_reader.read_pages(folder / "report.pdf")
    return _Round(folder, form, report, max(table_count, len(report.tables)), pages)


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    return value


def _office_kinds(current: _Round) -> list[str]:
    outputs = current.form.get("outputs")
    if outputs is None:
        return [kind for kind in OFFICE_KINDS if (current.folder / f"report.{kind}").is_file()]
    return [kind for kind in OFFICE_KINDS if kind in outputs]


# Checks that need only the file


def _check_structure(
    office: office_files.OfficeFile, name: str, current: _Round, findings: _Findings
) -> None:
    expected, native = current.table_count, len(office.tables)
    if current.form.get("tables") == "native" and native < expected:
        findings.block("table-as-image", f"{name} has {native} editable tables; the document shows {expected}")
    lost = [*_lost_texts(current.report.texts, office.paragraphs), *_lost_cells(current.report, office)]
    if lost:
        findings.block("content-missing", f"{name} lacks text of report.html: {_examples(lost)}")
    _check_orientation(office, name, current, findings)
    limit = current.form.get("page_limit")
    if limit is not None:
        counts = {"report.pdf": len(current.pdf_pages), name: office.slides or 0}
        for file_name, count in counts.items():
            if count > limit:
                findings.block("page-overflow", f"{file_name} has {count} pages; the form allows {limit}")
        if any(bottom > 1 for bottom in office.table_bottoms):
            findings.block("page-overflow", f"A table in {name} reaches below the slide")
    not_embedded = sorted(office.hangul_fonts - office.embedded_fonts)
    if not_embedded:
        findings.warn("font-not-embedded", f"{name} uses Hangul fonts it does not contain: {not_embedded}")


def _lost_texts(expected: Iterable[str], paragraphs: Iterable[str]) -> list[str]:
    """Return the texts that the paragraphs do not hold, counting repeated ones."""
    remaining = "".join(map(_compact, paragraphs))
    lost = []
    for text in sorted(expected, key=lambda item: len(_compact(item)), reverse=True):
        compact = _compact(text)
        if compact and compact not in remaining:
            lost.append(text)
        # The separator keeps the text on both sides from forming a new match.
        remaining = remaining.replace(compact, "\0", 1) if compact else remaining
    return lost


def _lost_cells(report: report_html.ReportText, office: office_files.OfficeFile) -> list[str]:
    actual = collections.Counter(_compact(cell) for table in office.tables for cell in table)
    expected = [collections.Counter(filter(None, map(_compact, table))) for table in report.tables]
    # A picture that is not one of the report's own may stand for a table; the form decides whether
    # that is allowed.
    missing_tables = max(len(report.tables) - len(office.tables), 0)
    in_pictures = min(missing_tables, max(office.pictures - report.pictures, 0))
    expected.sort(key=lambda cells: (cells & actual).total() / max(cells.total(), 1))
    lost = sum(expected[in_pictures:], collections.Counter()) - actual
    return list(lost.elements())


def _check_orientation(
    office: office_files.OfficeFile, name: str, current: _Round, findings: _Findings
) -> None:
    wanted = current.form.get("orientation")
    if wanted is not None and wanted not in office.orientations:
        findings.block("orientation", f"{name} is {'/'.join(office.orientations)}; the form asks for {wanted}")
    in_pdf = _without_repeats("landscape" if page.width > page.height else "portrait" for page in current.pdf_pages)
    in_office = _without_repeats(office.orientations)
    # The cover is only in the PDF.
    accepted = [in_pdf, in_pdf[1:]] if current.report.has_cover else [in_pdf]
    if in_office not in accepted:
        findings.block("orientation", f"{name} is {' > '.join(in_office)}; report.pdf is {' > '.join(in_pdf)}")


def _without_repeats(values: Iterable[str]) -> list[str]:
    return [value for value, _ in itertools.groupby(values)]


# Rendering


def _warn_missing_tools(tools: _Tools, final: bool, findings: _Findings) -> None:
    """Warn before any file is read, so that a damaged file does not hide what was not checked."""
    if final and not tools.powershell:
        _warn_office_missing("powershell.exe is not available", findings)
    if not tools.libreoffice and not (final and tools.powershell):
        _warn_renderer_missing(findings)


def _warn_office_missing(reason: str, findings: _Findings) -> None:
    findings.warn("office-missing", f"The file was not opened with Microsoft Office: {reason}")


def _warn_renderer_missing(findings: _Findings) -> None:
    findings.warn("renderer-missing", "LibreOffice is not available; no page was seen")


def _render(
    path: Path, work: Path, tools: _Tools, fonts: Path, final: bool, findings: _Findings
) -> tuple[str, _Rendering | None]:
    """Return the name of the program that rendered the file and what it drew."""
    renderer = "none"
    try:
        if final and tools.powershell:
            renderer = "office"
            try:
                pdf = office_render.render_with_office(tools.powershell, path, work, tools.timeout_s)
                return renderer, _Rendering(pdf, pdf_reader.read_pages(pdf))
            except office_render.OfficeMissingError as exc:
                renderer = "none"
                _warn_office_missing(str(exc), findings)
                if not tools.libreoffice:
                    _warn_renderer_missing(findings)
        if not tools.libreoffice:
            return renderer, None
        renderer = "libreoffice"
        pdf = office_render.render_with_libreoffice(tools.libreoffice, fonts, path, work, tools.timeout_s)
        return renderer, _Rendering(pdf, pdf_reader.read_pages(pdf))
    except office_render.RenderError as exc:
        findings.block("unreadable", str(exc))
        return renderer, None


def _check_rendering(
    office: office_files.OfficeFile,
    name: str,
    rendering: _Rendering,
    current: _Round,
    fonts: Path,
    findings: _Findings,
) -> None:
    pages = rendering.pages
    limit = current.form.get("page_limit")
    if limit is not None and office.slides is None and len(pages) > limit:
        findings.block("page-overflow", f"{name} takes {len(pages)} pages; the form allows {limit}")
    if len(pages) != len(current.pdf_pages):
        findings.warn("page-count", f"{name} takes {len(pages)} pages and report.pdf {len(current.pdf_pages)}")
    outside = [*_undrawn_texts(office, pages), *_undrawn_headers(office, pages), *_words_past_the_edge(pages)]
    if outside:
        one_sheet = limit is not None and office.slides is not None
        code = "page-overflow" if one_sheet else "clipped"
        findings.block(code, f"{name} has text outside the page or not drawn: {_examples(outside)}")
    known = _compact("".join([*office.paragraphs, *itertools.chain(*office.tables)]))
    drawn_words = _drawn_words(rendering, known + _compact("".join(office.header_texts)))
    cut = [
        *_texts_past_their_box(office, pages),
        *_texts_cut_by_their_row(office, pages),
        *(word for word, shapes in drawn_words if not shapes),
    ]
    if cut:
        findings.block("clipped", f"{name} has text cut by its box or table row: {_examples(cut)}")
    overlapping = [pair for page in pages for pair in _overlapping_words(page, known)]
    if overlapping:
        findings.block("overlap", f"{name} draws words on each other: {_examples(overlapping)}")
    judge = _FontJudge(office.fonts_by_character, pdf_reader.font_names(rendering.pdf), fonts)
    _check_fonts(office, name, drawn_words, judge, findings)


def _undrawn_texts(office: office_files.OfficeFile, pages: Sequence[pdf_reader.Page]) -> list[str]:
    """Return the texts of the file with letters that no page shows."""
    texts = [*office.paragraphs, *itertools.chain(*office.tables)]
    drawn = _letters(word.text for page in pages for word in page.words)
    missing = collections.Counter(_letters(texts)) - collections.Counter(drawn)
    if not missing:
        return []
    return [text for text in texts if _letters([text]) not in drawn] or ["".join(missing.elements())]


def _undrawn_headers(office: office_files.OfficeFile, pages: Sequence[pdf_reader.Page]) -> list[str]:
    drawn = _letters(word.text for page in pages for word in page.words)
    return [text for text, is_sure in office.header_texts.items() if is_sure and _letters([text]) not in drawn]


def _letters(texts: Iterable[str]) -> str:
    folded = unicodedata.normalize("NFKC", "".join(texts)).casefold()
    return "".join(filter(str.isalnum, folded))


def _words_past_the_edge(pages: Sequence[pdf_reader.Page]) -> list[str]:
    return [
        word.text
        for page in pages
        for word in page.words
        if min(word.left, word.top) < -_PAGE_MARGIN_PT
        or word.right > page.width + _PAGE_MARGIN_PT
        or word.bottom > page.height + _PAGE_MARGIN_PT
    ]


def _places_of(text: str, page: pdf_reader.Page) -> list[list[pdf_reader.Word]]:
    """Return the runs of whole words that spell a text, in the order in which the page draws them."""
    compact = _compact(text)
    if not compact:
        return []
    words = [word for word in page.words if _compact(word.text)]
    lengths = [len(_compact(word.text)) for word in words]
    drawn = "".join(_compact(word.text) for word in words)
    # The number of words before each offset at which a word starts or ends.
    edges = {offset: count for count, offset in enumerate(itertools.accumulate(lengths, initial=0))}
    return [
        words[count:edges[offset + len(compact)]]
        for offset, count in edges.items()
        if offset + len(compact) in edges and drawn.startswith(compact, offset)
    ]


def _texts_past_their_box(office: office_files.OfficeFile, pages: Sequence[pdf_reader.Page]) -> list[str]:
    """Return PPTX texts with a line that lies more than half outside its text box."""
    found = []
    for box in office.text_boxes:
        if box.slide > len(pages):
            continue
        for text in box.paragraphs:
            places = _places_of(text, pages[box.slide - 1])
            if places and _lines_past_the_box(box, places):
                found.append(text)
    return found


def _lines_past_the_box(box: office_files.TextBox, places: Sequence[Sequence[pdf_reader.Word]]) -> bool:
    """Judge the place that lies in the box with the most words, then the one closest to its upper edge."""

    def closeness(words: Sequence[pdf_reader.Word]) -> tuple[int, float]:
        inside = sum(
            box.left <= (word.left + word.right) / 2 <= box.right and box.top <= word.middle <= box.bottom
            for word in words
        )
        return inside, -abs(words[0].top - box.top)

    return any(not box.top <= word.middle <= box.bottom for word in max(places, key=closeness))


def _texts_cut_by_their_row(office: office_files.OfficeFile, pages: Sequence[pdf_reader.Page]) -> list[str]:
    """Return DOCX cell texts that need more height than their fixed row has."""
    found = []
    for row in office.fixed_rows:
        for text in row.paragraphs:
            places = next(filter(None, (_places_of(text, page) for page in pages)), [])
            words = min(places, key=lambda words: words[0].top, default=[])
            needed = max((word.bottom for word in words), default=0) - min((word.top for word in words), default=0)
            if needed * _LETTER_SHARE > row.height:
                found.append(text)
    return found


def _overlapping_words(page: pdf_reader.Page, known: str) -> list[str]:
    """Return pairs of words of the text that are drawn on each other.

    Letters of formulas and pictures are close to each other by design, so only text counts.
    """
    words = [word for word in page.words if _is_text(word.text) and _compact(word.text) in known]
    words.sort(key=lambda word: word.top)
    pairs = []
    for index, upper in enumerate(words):
        for lower in words[index + 1:]:
            if lower.top >= upper.bottom:
                break
            height = min(upper.bottom, lower.bottom) - lower.top
            width = min(upper.right, lower.right) - max(upper.left, lower.left)
            smaller = min(upper.bottom - upper.top, lower.bottom - lower.top)
            if width > _OVERLAP_WIDTH_PT and height > _OVERLAP_SHARE * smaller:
                pairs.append(f"{upper.text} / {lower.text}")
    return pairs


def _is_text(word: str) -> bool:
    return bool(_HANGUL_RE.search(word)) or len(_LATIN_RE.findall(word)) > 1


# Fonts


def _drawn_words(rendering: _Rendering, known: str) -> list[tuple[str, list[str]]]:
    """Return the words of the text that have letters or digits, with the shapes drawn for them.

    A word has no shapes when a clipping frame hides all of it: the PDF still holds its text.
    """
    found = []
    for number, page in enumerate(rendering.pages, 1):
        glyphs = pdf_reader.read_glyphs(rendering.pdf, number)
        for word in page.words:
            text = _compact(word.text)
            if text in known and (_HANGUL_RE.search(text) or _LATIN_RE.search(text)):
                shapes = [
                    glyph.path
                    for glyph in glyphs
                    if word.left - 1 <= glyph.x <= word.right + 1 and word.top <= glyph.y <= word.bottom
                ]
                found.append((text, shapes))
    return found


def _check_fonts(
    office: office_files.OfficeFile,
    name: str,
    drawn_words: Iterable[tuple[str, list[str]]],
    judge: _FontJudge,
    findings: _Findings,
) -> None:
    """Compare every visible Hangul letter, Latin letter and digit with the fonts the file asks for."""
    math = _compact(office.math)
    hangul, latin = [], []
    for word, shapes in drawn_words:
        if not shapes:
            continue
        if any(not judge.accepts(letter, shapes) for letter in _HANGUL_RE.findall(word)):
            hangul.append(word)
        # A formula has its own font, and its numbers also occur in the text.
        if word not in math and any(not judge.accepts(letter, shapes) for letter in _LATIN_RE.findall(word)):
            latin.append(word)
    fonts = f"fonts in the rendering: {judge.pdf_fonts}"
    if hangul:
        findings.block("font-substituted", f"{name} shows Hangul in another font: {_examples(hangul)}; {fonts}")
    if latin:
        findings.warn(
            "latin-font-substituted", f"{name} shows letters or digits in another font: {_examples(latin)}; {fonts}"
        )


class _FontJudge:
    """Decides whether a letter was drawn with a font that the file asks for."""

    def __init__(self, asked: Mapping[str, set[str]], pdf_fonts: Iterable[str], fonts: Path) -> None:
        self._asked = asked
        self.pdf_fonts = sorted(set(pdf_fonts))
        self._pdf_keys = {_font_key(name) for name in self.pdf_fonts}
        self._faces_by_family: dict[str, list[glyph_outlines.TrueTypeFont]] = {}
        for path in sorted(fonts.glob("*.ttf")):
            family_key = _font_key(path.stem.split("-", 1)[0])
            self._faces_by_family.setdefault(family_key, []).append(glyph_outlines.TrueTypeFont(path))
        self._drawn: dict[str, glyph_outlines.Outline] = {}
        self._matches: dict[tuple[str, str, str], bool] = {}

    def accepts(self, letter: str, shapes: Iterable[str]) -> bool:
        """Return whether one of the drawn shapes is the letter in a font it was given.

        The shapes of all bundled TrueType families (e.g. Pretendard, D2Coding) are matched
        per requested family. Another font counts as used when the PDF names it.
        """
        for name in self._asked.get(letter, ()):
            key = _font_key(name)
            bundled = next(
                ((fam_key, faces) for fam_key, faces in self._faces_by_family.items() if key.startswith(fam_key)),
                None,
            )
            if bundled is not None:
                fam_key, faces = bundled
                if any(self._is_bundled(fam_key, faces, letter, shape) for shape in shapes):
                    return True
            elif any(used.startswith(key) for used in self._pdf_keys):
                return True
        return False

    def _is_bundled(
        self,
        fam_key: str,
        faces: Sequence[glyph_outlines.TrueTypeFont],
        letter: str,
        shape: str,
    ) -> bool:
        cache_key = (fam_key, letter, shape)
        if cache_key not in self._matches:
            if shape not in self._drawn:
                self._drawn[shape] = glyph_outlines.read_svg_path(shape)
            drawn = self._drawn[shape]
            self._matches[cache_key] = any(
                glyph_outlines.same_shape(face.outline(letter), drawn) for face in faces
            )
        return self._matches[cache_key]


def _font_key(name: str) -> str:
    key = re.sub(r"[\s_-]", "", name).casefold()
    return _FONT_ALIASES.get(key, key)


# The reviewer's look at the pages


def _check_review(path: Path, page_count: int, renderer: str, findings: _Findings) -> None:
    if page_count == 0:
        return
    if not path.is_file():
        findings.block("review-missing", f"{path.name} does not exist; look at the {page_count} page pictures")
        return
    if path.stat().st_mtime_ns < max(report.stat().st_mtime_ns for report in path.parents[1].glob("report.*")):
        findings.block("review-missing", f"{path.name} is older than the files of the round; look at the pages again")
        return
    review = _read_object(path)
    if review.get("renderer") != renderer:
        findings.block(
            "review-missing",
            f"{path.name} is about pictures of renderer {review.get('renderer')!r}, but this check used "
            f"{renderer!r}; look at the new pictures",
        )
        return
    entries = review.get("pages")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f"{path.name}: pages must be a list of objects")
    verdicts = {entry.get("page"): entry.get("verdict") for entry in entries}
    unknown = sorted({str(verdict) for verdict in verdicts.values()} - set(_VERDICTS))
    if unknown:
        raise ValueError(f"{path.name}: verdicts {unknown} are not in {list(_VERDICTS)}")
    unseen = [number for number in range(1, page_count + 1) if number not in verdicts]
    if unseen:
        findings.block("review-missing", f"{path.name} has no verdict on pages {unseen}")
    for entry in entries:
        if entry["verdict"] != "ok":
            note = entry.get("note") or "no note"
            findings.block(entry["verdict"], f"The reviewer saw it on page {entry['page']}: {note}")


# Text


def _compact(text: str) -> str:
    """Remove spaces and invisible characters, which HTML and Office place differently."""
    return _INVISIBLE_RE.sub("", unicodedata.normalize("NFC", text))


def _examples(texts: Sequence[str]) -> str:
    shown = [" ".join(text.split())[:_MAX_EXAMPLE_LENGTH] for text in texts[:_MAX_EXAMPLES]]
    rest = len(texts) - len(shown)
    return json.dumps(shown, ensure_ascii=False) + (f" and {rest} more" if rest > 0 else "")
