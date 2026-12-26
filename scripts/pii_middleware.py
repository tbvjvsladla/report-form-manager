"""Culture-scoped PII middleware for report-form-manager (stdlib-only, Fail-Closed).

Adapts the LangChain PIIMiddleware architecture (typed detectors, span matches,
explicit strategies: block / redact / mask / hash, allowlist filtering, and
deterministic right-to-left overlap resolution) to a zero-dependency document
publishing pipeline covering Markdown (prose, frontmatter, fenced/inline code,
tables, links) and rendered release artifacts (HTML, PDF, DOCX body & metadata).
"""
from __future__ import annotations

import dataclasses
import hashlib
import html
import ipaddress
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ALL_SURFACES: tuple[str, ...] = (
    "frontmatter",
    "prose",
    "code_fenced",
    "code_inline",
    "table",
    "link",
    "html",
    "pdf",
    "docx_body",
    "docx_meta",
)
MARKDOWN_SURFACES: frozenset[str] = frozenset(
    {"frontmatter", "prose", "code_fenced", "code_inline", "table", "link"}
)
STRATEGIES: frozenset[str] = frozenset({"block", "redact", "mask", "hash"})
DEFAULT_FORBIDDEN_EXTERNAL_FILES: tuple[str, ...] = (
    "rfm/original.md",
    "rfm/sources.json",
    "rfm/form-spec.json",
    "build.json",
    "report.docx-source.html",
)
_INTERNAL_RENDER_INTERMEDIATES: frozenset[str] = frozenset(
    {"report.docx-source.html", "slides.pptx-source.html"}
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CC_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"(?<![A-Fa-f0-9:])(?:[A-Fa-f0-9]{1,4}:){2,7}[A-Fa-f0-9]{1,4}(?![A-Fa-f0-9:])")
_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
_URL_RE = re.compile(r"https?://[^\s<>)\"'\]]+")
_UNIX_HOME_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._-]+(?:/[^\s`\"'<>()\[\]{},;:]*)?"
    r"|/Users/[A-Za-z0-9._-]+(?:/[^\s`\"'<>()\[\]{},;:]*)?"
    r"|/mnt/[A-Za-z]/Users/[^\s`\"'<>()\[\]{},;:]*)"
)
_WIN_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\s`\"'<>()\[\]{},;:]+")
_KR_PHONE_RE = re.compile(r"(?<!\d)01[016789]-?\d{3,4}-?\d{4}(?!\d)")
_KR_RRN_RE = re.compile(r"(?<!\d)\d{6}-[1-4]\d{6}(?!\d)")

_FRONT_MATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class PIIDetectionError(ValueError):
    """Raised when strategy='block' detects disallowed PII."""

    def __init__(self, matches: Sequence[PIIMatch]) -> None:
        self.matches = list(matches)
        summary = ", ".join(f"{m.rule_id}@{m.location}" for m in self.matches[:5])
        super().__init__(f"Blocked PII detected ({len(self.matches)} finding(s)): {summary}")


@dataclasses.dataclass(frozen=True)
class PIIMatch:
    """One detected PII span (aligned with LangChain PIIMatch shape + surface metadata)."""

    rule_id: str
    pii_type: str
    rule_name: str
    value: str
    start: int
    end: int
    surface: str
    strategy: str
    location: str
    fix: str = ""
    replacement: str | None = None

    def to_finding_dict(self) -> dict[str, Any]:
        """Serialize a finding with bounded masked preview to avoid raw PII sprawl in logs."""
        return {
            "rule_id": self.rule_id,
            "pii_type": self.pii_type,
            "rule_name": self.rule_name,
            "surface": self.surface,
            "strategy": self.strategy,
            "location": self.location,
            "preview": _safe_preview(self.value),
            "length": len(self.value),
            "fix": self.fix,
        }


@dataclasses.dataclass(frozen=True)
class PIIRule:
    """Compiled rule entry from pii_policy.json."""

    id: str
    pii_type: str
    name: str
    strategy: str
    surfaces: frozenset[str]
    detector: Callable[[str], list[tuple[int, int, str]]]
    allowlist: frozenset[str]
    placeholder: str | None
    fix: str
    must_hit: tuple[str, ...]
    must_pass: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class PIIPolicy:
    """Validated Culture PII policy."""

    enabled: bool
    title: str
    description: str
    apply_to_classifications: frozenset[str]
    global_allowlist: frozenset[str]
    forbidden_external_files: tuple[str, ...]
    rules: tuple[PIIRule, ...]
    source_path: Path | None = None

    def applies_to_classification(self, classification: str | None) -> bool:
        if not self.enabled:
            return False
        if not self.apply_to_classifications or classification is None:
            return True
        return classification in self.apply_to_classifications


# Built-in detectors


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        num = ord(ch) - ord("0")
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _detect_regex(pattern: re.Pattern[str]) -> Callable[[str], list[tuple[int, int, str]]]:
    def _run(text: str) -> list[tuple[int, int, str]]:
        return [(m.start(), m.end(), m.group(0)) for m in pattern.finditer(text)]

    return _run


def _detect_credit_card(text: str) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for m in _CC_CANDIDATE_RE.finditer(text):
        raw = m.group(0).strip()
        digits = re.sub(r"[ -]", "", raw)
        if _luhn_valid(digits):
            out.append((m.start(), m.end(), raw))
    return out


def _detect_ip(text: str) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for pattern in (_IPV4_RE, _IPV6_RE):
        for m in pattern.finditer(text):
            val = m.group(0)
            try:
                ipaddress.ip_address(val)
            except ValueError:
                continue
            out.append((m.start(), m.end(), val))
    return out


_BUILTIN_DETECTORS: dict[str, Callable[[str], list[tuple[int, int, str]]]] = {
    "email": _detect_regex(_EMAIL_RE),
    "credit_card": _detect_credit_card,
    "ip": _detect_ip,
    "mac_address": _detect_regex(_MAC_RE),
    "url": _detect_regex(_URL_RE),
    "local_path_unix": _detect_regex(_UNIX_HOME_RE),
    "local_path_windows": _detect_regex(_WIN_HOME_RE),
    "kr_phone": _detect_regex(_KR_PHONE_RE),
    "kr_rrn": _detect_regex(_KR_RRN_RE),
}


# Policy loading


def load_policy(path: Path) -> PIIPolicy:
    """Load and validate a culture pii_policy.json file (Fail-Closed on schema violations)."""
    if not path.is_file():
        raise FileNotFoundError(f"PII policy file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"Invalid pii_policy.json (expected schema_version=1): {path}")
    if not isinstance(data.get("enabled"), bool):
        raise ValueError(f"pii_policy.json requires boolean 'enabled': {path}")
    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError(f"pii_policy.json requires list 'rules': {path}")

    global_allow: set[str] = set()
    for item in data.get("global_allowlist", []):
        if not isinstance(item, dict) or not item.get("value") or not item.get("reason"):
            raise ValueError(f"Invalid global_allowlist entry in {path}: {item!r}")
        global_allow.add(str(item["value"]).casefold())

    raw_classifications = data.get("apply_to_classifications") or []
    valid_cls = {"internal", "confidential", "external"}
    unknown_cls = set(raw_classifications) - valid_cls
    if unknown_cls:
        raise ValueError(f"Unknown apply_to_classifications {sorted(unknown_cls)} in {path}")

    forbidden_files = tuple(
        str(x) for x in (data.get("forbidden_external_files") or DEFAULT_FORBIDDEN_EXTERNAL_FILES)
    )

    compiled_rules: list[PIIRule] = []
    seen_ids: set[str] = set()
    for entry in raw_rules:
        rule = _compile_rule(entry, path)
        if rule.id in seen_ids:
            raise ValueError(f"Duplicate PII rule id {rule.id!r} in {path}")
        seen_ids.add(rule.id)
        compiled_rules.append(rule)

    return PIIPolicy(
        enabled=bool(data["enabled"]),
        title=str(data.get("title") or "Culture PII Policy"),
        description=str(data.get("description") or ""),
        apply_to_classifications=frozenset(raw_classifications),
        global_allowlist=frozenset(global_allow),
        forbidden_external_files=forbidden_files,
        rules=tuple(compiled_rules),
        source_path=path.resolve(),
    )


def _compile_rule(entry: Any, path: Path) -> PIIRule:
    if not isinstance(entry, dict):
        raise ValueError(f"PII rule entry must be an object in {path}")
    for key in ("id", "pii_type", "name", "strategy", "must_hit", "must_pass"):
        if key not in entry:
            raise ValueError(f"PII rule missing required key {key!r} in {path}: {entry.get('id')!r}")
    strategy = str(entry["strategy"])
    if strategy not in STRATEGIES:
        raise ValueError(
            f"Unsupported PII strategy {strategy!r} in rule {entry['id']!r}; allowed: {sorted(STRATEGIES)}"
        )

    builtin = entry.get("builtin")
    pattern_str = entry.get("pattern")
    if bool(builtin) == bool(pattern_str):
        raise ValueError(
            f"PII rule {entry['id']!r} must define exactly one of 'builtin' or 'pattern'"
        )
    if builtin is not None:
        if builtin not in _BUILTIN_DETECTORS:
            raise ValueError(f"Unknown builtin PII detector {builtin!r} in rule {entry['id']!r}")
        detector = _BUILTIN_DETECTORS[builtin]
    else:
        flags = re.IGNORECASE if entry.get("case_insensitive", False) else 0
        detector = _detect_regex(re.compile(str(pattern_str), flags))

    raw_surfaces = entry.get("surfaces") or list(ALL_SURFACES)
    bad_surfaces = set(raw_surfaces) - set(ALL_SURFACES)
    if bad_surfaces:
        raise ValueError(f"Unknown surfaces {sorted(bad_surfaces)} in rule {entry['id']!r}")

    must_hit = tuple(str(s) for s in entry["must_hit"])
    must_pass = tuple(str(s) for s in entry["must_pass"])
    if not must_hit or not must_pass:
        raise ValueError(f"PII rule {entry['id']!r} requires non-empty must_hit and must_pass")

    return PIIRule(
        id=str(entry["id"]),
        pii_type=str(entry["pii_type"]),
        name=str(entry["name"]),
        strategy=strategy,
        surfaces=frozenset(raw_surfaces),
        detector=detector,
        allowlist=frozenset(str(x).casefold() for x in entry.get("allowlist", [])),
        placeholder=str(entry["placeholder"]) if entry.get("placeholder") else None,
        fix=str(entry.get("fix") or "민감정보를 삭제하거나 비식별 표현으로 수정한다."),
        must_hit=must_hit,
        must_pass=must_pass,
    )


# Replacement / masking helpers


def _safe_preview(value: str) -> str:
    """Return a bounded masked preview so reports locate hits without dumping full secrets."""
    if len(value) <= 4:
        return "*" * len(value)
    if len(value) <= 10:
        return f"{value[:1]}{'*' * (len(value) - 2)}{value[-1:]}"
    return f"{value[:3]}***{value[-3:]}"


def compute_replacement(value: str, rule: PIIRule) -> str | None:
    """Compute strategy replacement text (None for strategy='block')."""
    if rule.strategy == "block":
        return None
    if rule.strategy == "redact":
        return rule.placeholder or f"[REDACTED_{rule.pii_type.upper()}]"
    if rule.strategy == "mask":
        if len(value) <= 4:
            return "****"
        return f"{value[:2]}****{value[-2:]}"
    if rule.strategy == "hash":
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
        return f"<{rule.pii_type.upper()}_HASH_{digest}>"
    raise ValueError(f"Unsupported strategy: {rule.strategy!r}")


# Core span detection and overlap resolution


def _is_allowed(value: str, rule: PIIRule, policy: PIIPolicy) -> bool:
    folded = value.casefold()
    return folded in rule.allowlist or folded in policy.global_allowlist


def _resolve_overlaps(matches: list[PIIMatch]) -> list[PIIMatch]:
    """Deterministically resolve overlapping spans: earlier start, then longer span, then rule_id."""
    if len(matches) <= 1:
        return matches
    ordered = sorted(matches, key=lambda m: (m.start, -(m.end - m.start), m.rule_id))
    kept: list[PIIMatch] = []
    for cand in ordered:
        if kept and cand.start < kept[-1].end:
            continue
        kept.append(cand)
    return kept


def scan_text(
    text: str,
    policy: PIIPolicy,
    *,
    surface: str,
    location_prefix: str,
    base_line: int = 1,
) -> list[PIIMatch]:
    """Scan one text segment belonging to a known surface."""
    if not policy.enabled or not text:
        return []
    raw_matches: list[PIIMatch] = []
    for rule in policy.rules:
        if surface not in rule.surfaces:
            continue
        for start, end, val in rule.detector(text):
            if not val or _is_allowed(val, rule, policy):
                continue
            line_no = base_line + text.count("\n", 0, start)
            loc = f"{location_prefix}:L{line_no}" if base_line > 0 else location_prefix
            raw_matches.append(
                PIIMatch(
                    rule_id=rule.id,
                    pii_type=rule.pii_type,
                    rule_name=rule.name,
                    value=val,
                    start=start,
                    end=end,
                    surface=surface,
                    strategy=rule.strategy,
                    location=loc,
                    fix=rule.fix,
                    replacement=compute_replacement(val, rule),
                )
            )
    return _resolve_overlaps(raw_matches)


def apply_redactions(text: str, policy: PIIPolicy, *, surface: str = "prose", location_prefix: str = "text") -> tuple[str, list[PIIMatch]]:
    """Apply redact/mask/hash strategies right-to-left; raise PIIDetectionError on any block match."""
    matches = scan_text(text, policy, surface=surface, location_prefix=location_prefix)
    blocked = [m for m in matches if m.strategy == "block"]
    if blocked:
        raise PIIDetectionError(blocked)
    if not matches:
        return text, []
    buf = text
    for match in reversed(matches):
        if buf[match.start : match.end] != match.value:
            raise ValueError(f"Span offset mismatch during PII mutation at {match.location}")
        if match.replacement is None:
            raise ValueError(f"Missing replacement for strategy={match.strategy!r} at {match.location}")
        buf = buf[: match.start] + match.replacement + buf[match.end :]
    return buf, matches


# Full-surface Markdown segmentation & scanning


@dataclasses.dataclass(frozen=True)
class _Segment:
    surface: str
    text: str
    base_line: int


def _segment_markdown(markdown_text: str) -> list[_Segment]:
    """Partition Markdown into typed surfaces without skipping frontmatter, code, tables, or links."""
    segments: list[_Segment] = []
    pos = 0
    line_no = 1

    fm = _FRONT_MATTER_RE.match(markdown_text)
    if fm:
        fm_text = fm.group(0)
        segments.append(_Segment("frontmatter", fm_text, 1))
        pos = fm.end()
        line_no += fm_text.count("\n")

    lines = markdown_text[pos:].splitlines(keepends=True)
    in_fence: str | None = None
    fence_buf: list[str] = []
    fence_start_line = line_no

    for raw_line in lines:
        if in_fence is not None:
            fence_buf.append(raw_line)
            if re.match(rf"^[ \t]*{re.escape(in_fence)}[ \t]*\r?\n?$", raw_line):
                segments.append(_Segment("code_fenced", "".join(fence_buf), fence_start_line))
                in_fence = None
                fence_buf = []
            line_no += 1
            continue

        fence_open = _FENCE_OPEN_RE.match(raw_line)
        if fence_open:
            in_fence = fence_open.group(1)
            fence_start_line = line_no
            fence_buf = [raw_line]
            line_no += 1
            continue

        stripped = raw_line.lstrip()
        if stripped.startswith("|"):
            segments.append(_Segment("table", raw_line, line_no))
            line_no += 1
            continue

        segments.extend(_segment_inline_line(raw_line, line_no))
        line_no += 1

    if fence_buf:
        segments.append(_Segment("code_fenced", "".join(fence_buf), fence_start_line))

    return segments


def _segment_inline_line(line: str, line_no: int) -> list[_Segment]:
    """Split one non-fence, non-table line into prose, inline code, and Markdown link targets."""
    spans: list[tuple[int, int, str]] = []
    for m in _INLINE_CODE_RE.finditer(line):
        spans.append((m.start(), m.end(), "code_inline"))
    for m in _MD_LINK_RE.finditer(line):
        u_start, u_end = m.start(1), m.end(1)
        if not any(s <= u_start < e for s, e, _ in spans):
            spans.append((u_start, u_end, "link"))
    if not spans:
        return [_Segment("prose", line, line_no)]

    spans.sort(key=lambda item: item[0])
    out: list[_Segment] = []
    cursor = 0
    for start, end, kind in spans:
        if start > cursor:
            out.append(_Segment("prose", line[cursor:start], line_no))
        out.append(_Segment(kind, line[start:end], line_no))
        cursor = end
    if cursor < len(line):
        out.append(_Segment("prose", line[cursor:], line_no))
    return out


def scan_markdown(
    markdown_text: str,
    policy: PIIPolicy,
    *,
    source_name: str = "manuscript.md",
) -> list[PIIMatch]:
    """Scan every surface of a Markdown document (frontmatter, code, tables, links, prose)."""
    if not policy.enabled:
        return []
    findings: list[PIIMatch] = []
    for seg in _segment_markdown(markdown_text):
        findings.extend(
            scan_text(
                seg.text,
                policy,
                surface=seg.surface,
                location_prefix=source_name,
                base_line=seg.base_line,
            )
        )
    return findings


# Artifact scanners: HTML, DOCX, PDF, and release folder hygiene


class _FullHTMLTextExtractor(HTMLParser):
    """Extract visible text, comments, metadata attributes, and SVG text from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[tuple[str, str]] = []
        self._in_style_or_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style"):
            self._in_style_or_script = True
        for name, val in attrs:
            if not val:
                continue
            attr = name.lower()
            if attr in ("content", "href", "src", "alt", "title", "aria-label"):
                # Skip huge inline data URIs (base64 images/fonts) while keeping SVG/text URIs bounded.
                if val.startswith("data:") and ";base64," in val[:64]:
                    continue
                self.chunks.append((f"<{low} @{attr}>", html.unescape(val)))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style"):
            self._in_style_or_script = False

    def handle_data(self, data: str) -> None:
        if not self._in_style_or_script and data.strip():
            self.chunks.append(("text", data))

    def handle_comment(self, data: str) -> None:
        if data.strip():
            self.chunks.append(("comment", data))


def scan_html_file(path: Path, policy: PIIPolicy) -> list[PIIMatch]:
    """Scan rendered HTML text, comments, metadata, and link/image attributes."""
    if not policy.enabled:
        return []
    raw = path.read_text(encoding="utf-8")
    parser = _FullHTMLTextExtractor()
    parser.feed(raw)
    parser.close()
    findings: list[PIIMatch] = []
    for ctx, chunk in parser.chunks:
        findings.extend(
            scan_text(
                chunk,
                policy,
                surface="html",
                location_prefix=f"{path.name}({ctx})",
                base_line=0,
            )
        )
    return findings


def scan_docx_file(path: Path, policy: PIIPolicy) -> list[PIIMatch]:
    """Scan DOCX XML body/headers/footers/comments (joined across runs) and docProps metadata."""
    if not policy.enabled:
        return []
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            parts = {name: archive.read(name) for name in names if name.endswith((".xml", ".rels"))}
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
        raise ValueError(f"Unreadable DOCX for PII scan (Fail-Closed): {path}: {exc}") from exc

    findings: list[PIIMatch] = []
    for part_name, payload in sorted(parts.items()):
        try:
            root = ET.fromstring(payload)
        except ET.ParseError as exc:
            raise ValueError(f"Malformed XML in {path.name}:{part_name} (Fail-Closed): {exc}") from exc

        if part_name.startswith("docProps/"):
            for elem in root.iter():
                text = (elem.text or "").strip()
                if text:
                    tag = elem.tag.rpartition("}")[2]
                    findings.extend(
                        scan_text(
                            text,
                            policy,
                            surface="docx_meta",
                            location_prefix=f"{path.name}:{part_name}#{tag}",
                            base_line=0,
                        )
                    )
        elif part_name.endswith(".rels"):
            for rel in root.iter(f"{_REL_NS}Relationship"):
                target = rel.get("Target", "")
                if target and rel.get("TargetMode") == "External":
                    findings.extend(
                        scan_text(
                            target,
                            policy,
                            surface="docx_meta",
                            location_prefix=f"{path.name}:{part_name}",
                            base_line=0,
                        )
                    )
        elif part_name.startswith("word/"):
            paragraphs = list(root.iter(f"{_W_NS}p"))
            if paragraphs:
                for idx, para in enumerate(paragraphs, start=1):
                    joined = "".join(para.itertext())
                    if joined.strip():
                        findings.extend(
                            scan_text(
                                joined,
                                policy,
                                surface="docx_body",
                                location_prefix=f"{path.name}:{part_name}#p{idx}",
                                base_line=0,
                            )
                        )
            else:
                joined = "".join(root.itertext())
                if joined.strip():
                    findings.extend(
                        scan_text(
                            joined,
                            policy,
                            surface="docx_body",
                            location_prefix=f"{path.name}:{part_name}",
                            base_line=0,
                        )
                    )
    return findings


def scan_pdf_file(path: Path, policy: PIIPolicy) -> list[PIIMatch]:
    """Scan PDF extracted text (pdftotext) and metadata (pdfinfo) Fail-Closed."""
    if not policy.enabled:
        return []
    if not shutil.which("pdftotext"):
        raise FileNotFoundError("pdftotext is required for PDF PII scan (Fail-Closed)")
    proc = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"pdftotext failed on {path.name} (Fail-Closed): {err}")
    text = proc.stdout.decode("utf-8", errors="replace")
    findings = scan_text(text, policy, surface="pdf", location_prefix=path.name, base_line=1)

    if shutil.which("pdfinfo"):
        info = subprocess.run(["pdfinfo", str(path)], capture_output=True, check=False)
        if info.returncode == 0:
            meta_text = info.stdout.decode("utf-8", errors="replace")
            findings.extend(
                scan_text(meta_text, policy, surface="pdf", location_prefix=f"{path.name}:pdfinfo", base_line=1)
            )
    return findings


def scan_artifact_path(
    target: Path,
    policy: PIIPolicy,
    *,
    strict_external: bool = False,
) -> dict[str, Any]:
    """Scan a single file (.md/.html/.pdf/.docx) or a directory of artifacts."""
    if not target.exists():
        raise FileNotFoundError(f"PII scan target does not exist: {target}")
    if not policy.enabled:
        return {
            "enabled": False,
            "clean": True,
            "scanned_files": [],
            "findings": [],
            "forbidden_files_present": [],
        }

    findings: list[PIIMatch] = []
    scanned_files: list[str] = []
    forbidden_present: list[str] = []

    if target.is_file():
        files = [target]
    else:
        if strict_external:
            for rel in policy.forbidden_external_files:
                if (target / rel).exists():
                    forbidden_present.append(rel)
        # Scan release artifacts at the folder root; skip kami-ko's internal Pandoc HTML
        # intermediate during package publish-check (while strict_external forbids its presence).
        files = sorted(
            p
            for p in target.iterdir()
            if p.is_file()
            and p.suffix.lower() in {".md", ".html", ".htm", ".pdf", ".docx"}
            and p.name not in _INTERNAL_RENDER_INTERMEDIATES
        )

    for file_path in files:
        ext = file_path.suffix.lower()
        scanned_files.append(file_path.name)
        if ext == ".md":
            findings.extend(scan_markdown(file_path.read_text(encoding="utf-8"), policy, source_name=file_path.name))
        elif ext in (".html", ".htm"):
            findings.extend(scan_html_file(file_path, policy))
        elif ext == ".docx":
            findings.extend(scan_docx_file(file_path, policy))
        elif ext == ".pdf":
            findings.extend(scan_pdf_file(file_path, policy))

    return {
        "enabled": True,
        "clean": not findings and not forbidden_present,
        "scanned_files": scanned_files,
        "finding_count": len(findings),
        "findings": [m.to_finding_dict() for m in findings],
        "forbidden_files_present": forbidden_present,
    }


# Brief formatting & selftest


def brief_section(policy: PIIPolicy, matches: Sequence[PIIMatch]) -> list[str]:
    """Emit a Markdown section for polish_brief.md summarizing PII policy and current hits."""
    lines = [
        "",
        f"## PII 보호 정책 — {policy.title}",
        "아래 PII 규칙은 본문뿐 아니라 YAML frontmatter, 펜스 코드블록, 인라인 코드, 표, 링크 및 최종 HTML·PDF·DOCX 산출물 전체에 Fail-Closed로 적용된다.",
        "구조 블록(코드·표·frontmatter) 안의 위반은 윤문 후보가 아니라 원고 자체에서 직접 제거·비식별화해야 한다.",
        "",
        "| 규칙 | 유형 | 전략 | 고치는 법 |",
        "|---|---|---|---|",
    ]
    for rule in policy.rules:
        lines.append(f"| {rule.id} | {rule.pii_type} ({rule.name}) | `{rule.strategy}` | {rule.fix} |")
    lines.extend(["", f"### 현재 원고에서 탐지된 PII: {len(matches)}건"])
    for match in matches:
        lines.append(
            f"- **{match.rule_id} [{match.surface}]** `{match.location}` (`{_safe_preview(match.value)}`) → {match.fix}"
        )
    return lines


def selftest(policy: PIIPolicy) -> list[str]:
    """Validate every rule's must_hit and must_pass fixtures (Fail-Closed)."""
    active_policy = dataclasses.replace(policy, enabled=True)
    failures: list[str] = []
    for rule in active_policy.rules:
        for sample in rule.must_hit:
            hit_ids = {m.rule_id for m in scan_markdown(sample, active_policy, source_name="selftest.md")}
            if rule.id not in hit_ids:
                failures.append(f"{rule.id} missed must_hit: {sample!r}")
        for sample in rule.must_pass:
            hits = scan_markdown(sample, active_policy, source_name="selftest.md")
            if hits:
                hit_ids = sorted({m.rule_id for m in hits})
                failures.append(f"{rule.id} false hit {hit_ids} on must_pass: {sample!r}")
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: pii_middleware.py <pii_policy.json>", file=sys.stderr)
        return 2
    policy = load_policy(Path(args[0]))
    failures = selftest(policy)
    if failures:
        print("\n".join(failures))
        return 1
    examples = sum(len(r.must_hit) + len(r.must_pass) for r in policy.rules)
    print(f"PII_POLICY OK rules={len(policy.rules)} examples={examples} enabled={policy.enabled}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
