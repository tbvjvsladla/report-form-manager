"""Fail-Closed kami-ko --form-spec emitter: company profile, form, document values, then classification."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from company_forms import load_form

CLASSIFICATIONS = ("internal", "confidential", "external")
_MARK = "CONFIDENTIAL"
_CLASSIFICATION_LINE_RE = re.compile(r"\s*문서\s*분류")


def _validate_logo_file(logo_path: Path) -> None:
    if not logo_path.is_file():
        raise FileNotFoundError(f"Brand logo file missing (Fail-Closed): {logo_path}")
    raw = logo_path.read_bytes()
    if not raw:
        raise ValueError(f"Brand logo file is empty (Fail-Closed): {logo_path}")

    ext = logo_path.suffix.lower()
    if ext == ".png":
        if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR" or b"IEND" not in raw:
            raise ValueError(f"Corrupt PNG logo file (Fail-Closed): {logo_path}")
    elif ext in (".jpg", ".jpeg"):
        if len(raw) < 16 or not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
            raise ValueError(f"Corrupt JPEG logo file (Fail-Closed): {logo_path}")
    elif ext == ".webp":
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            raise ValueError(f"Corrupt WebP logo file (Fail-Closed): {logo_path}")
    elif ext == ".svg":
        text = raw.decode("utf-8")
        low = text.lower()
        if "<svg" not in low or "</svg>" not in low:
            raise ValueError(f"Corrupt SVG logo file (Fail-Closed): {logo_path}")
    else:
        raise ValueError(f"Unsupported logo extension {ext!r} (Fail-Closed): {logo_path}")


def build_form_spec(
    company_dir: Path,
    form_id: str,
    *,
    classification: str = "internal",
    mark_confidential: bool = False,
    values: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compose the kami-ko --form-spec (schema_version 1) of one document.

    Args:
        company_dir: Folder that holds brand_profile.json and forms/.
        form_id: Name of the form folder.
        classification: One of CLASSIFICATIONS. It sets the last cover line and the left footer.
        mark_confidential: Use the confidential footer on an external document, and allow the mark
            in its other wording too.
        values: The document values the form asks for, by key.

    Raises:
        ValueError: The profile, form, values or classification cannot be applied as given.
        FileNotFoundError: A file the profile or form names is missing.
    """
    profile = _load_profile(company_dir)
    form = load_form(company_dir, form_id)
    form_css = _form_css(profile, form, company_dir / "forms" / form_id)
    for section, fields in form.get("overrides", {}).items():
        profile[section] = {**profile.get(section, {}), **fields}
    wording = _classification_wording(profile, classification, mark_confidential)

    spec = {
        "schema_version": 1,
        "cover": _cover(profile, company_dir),
        "page": _present(profile.get("page", {})),
        "style": _style(profile, form_css, company_dir),
        "docx": _present(profile.get("docx", {})),
    }
    _apply_values(spec, form, values or {})
    _refuse_fixed_classification(spec)
    if not mark_confidential:
        _refuse_mark(spec)
    _apply_classification(spec, wording, has_cover_page=form.get("cover_page", True))
    return spec


def _load_profile(company_dir: Path) -> dict[str, Any]:
    path = company_dir / "brand_profile.json"
    if not path.is_file():
        raise FileNotFoundError(f"Brand profile missing (Fail-Closed): {path}")
    profile = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profile, dict) or profile.get("schema_version") != 1:
        raise ValueError(f"brand_profile must be a JSON object with schema_version 1: {path}")
    org = profile.get("organization")
    if not isinstance(org, dict) or not org.get("name_ko") or not org.get("name_en"):
        raise ValueError("brand_profile.organization requires non-empty name_ko and name_en")
    for section in ("cover", "page", "style", "docx", "classifications"):
        if not isinstance(profile.get(section, {}), dict):
            raise ValueError(f"brand_profile.{section} must be an object")
    return profile


def _present(fields: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def _cover(profile: dict[str, Any], company_dir: Path) -> dict[str, Any]:
    cover = profile.get("cover", {})
    if not cover.get("eyebrow") or not cover.get("logo_path"):
        raise ValueError("brand_profile.cover requires non-empty eyebrow and logo_path")
    logo = (company_dir / str(cover["logo_path"])).resolve()
    _validate_logo_file(logo)
    names = f"{profile['organization']['name_ko']} ({profile['organization']['name_en']})"
    result: dict[str, Any] = {
        "eyebrow": str(cover["eyebrow"]),
        "logo_path": str(logo),
        "logo_alt": str(cover.get("logo_alt") or names),
        "meta_extra": [str(item) for item in cover.get("meta_extra") or []],
    }
    if cover.get("show_organization", True):
        result["organization"] = names
    if cover.get("logo_max_height_mm") is not None:
        result["logo_max_height_mm"] = float(cover["logo_max_height_mm"])
    if cover.get("subtitle"):
        result["subtitle"] = str(cover["subtitle"])
    return result


def _form_css(profile: dict[str, Any], form: dict[str, Any], folder: Path) -> str:
    """Join the inline CSS so that the form's rules follow the company's."""
    parts = [profile.get("style", {}).get("extra_css")]
    parts += [(folder / name).read_text(encoding="utf-8") for name in form.get("css", [])]
    parts.append(form.get("overrides", {}).get("style", {}).get("extra_css"))
    return "\n".join(filter(None, parts))


def _style(profile: dict[str, Any], inline_css: str, company_dir: Path) -> dict[str, Any]:
    """Inline CSS comes after the CSS file in kami-ko, so every form keeps the company cover CSS."""
    style = _present(profile.get("style", {}))
    if style.get("extra_css_path"):
        company_css = (company_dir / str(style["extra_css_path"])).resolve()
        if not company_css.is_file():
            raise FileNotFoundError(f"Brand extra_css_path missing (Fail-Closed): {company_css}")
        style["extra_css_path"] = str(company_css)
    if inline_css:
        style["extra_css"] = inline_css
    return style


def _classification_wording(profile: dict[str, Any], classification: str, mark_confidential: bool) -> tuple[str, str]:
    """Return the cover line and the footer of one classification."""
    if classification not in CLASSIFICATIONS:
        raise ValueError(f"Unknown classification {classification!r}; available: {list(CLASSIFICATIONS)}")
    if mark_confidential and classification != "external":
        raise ValueError(f"--mark-confidential applies only to external, not to {classification}")
    wording = profile.get("classifications", {}).get(classification)
    footer_key = "footer_confidential" if mark_confidential else "footer"
    texts = [wording.get(key) if isinstance(wording, dict) else None for key in ("cover", footer_key)]
    if not all(isinstance(text, str) and text.strip() for text in texts):
        raise ValueError(f"brand_profile.classifications.{classification} requires non-empty cover and {footer_key}")
    if classification == "external" and not mark_confidential:
        marked = [f"classifications.external.{key}" for key in ("cover", "footer") if _MARK in wording[key].upper()]
        if marked:
            raise ValueError(f"{_MARK} is written in {marked}; an external document has it only with --mark-confidential")
    return texts[0], texts[1]


def _refuse_fixed_classification(spec: dict[str, Any]) -> None:
    """Refuse wording that would stay whatever classification the document has."""
    if "footer_left" in spec["page"]:
        raise ValueError("brand_profile.page.footer_left is set by the classification; move it to classifications")
    fixed_lines = [line for line in spec["cover"]["meta_extra"] if _CLASSIFICATION_LINE_RE.match(line)]
    if fixed_lines:
        raise ValueError(f"cover.meta_extra {fixed_lines} is set by the classification; move it to classifications")


def _refuse_mark(spec: dict[str, Any]) -> None:
    """Refuse the mark wherever the profile, the form or a document value wrote it."""
    css_path = spec["style"].get("extra_css_path")
    css = (Path(css_path).read_text(encoding="utf-8") if css_path else "") + spec["style"].get("extra_css", "")
    wording = {f"page.{key}": text for key, text in spec["page"].items()}
    wording.update({f"cover.{key}": spec["cover"].get(key, "") for key in ("eyebrow", "subtitle", "meta_extra")})
    marked = [place for place, text in wording.items() if _MARK in str(text).upper()]
    if _MARK in css.upper():
        marked.append("CSS")
    if marked:
        raise ValueError(f"{_MARK} is written in {marked}; only the classification or --mark-confidential may add it")


def _apply_values(spec: dict[str, Any], form: dict[str, Any], values: Mapping[str, str]) -> None:
    declared = form["values"]
    unknown = sorted(set(values) - set(declared))
    if unknown:
        raise ValueError(f"Form {form['id']!r} has no document values {unknown}; it takes {sorted(declared)}")
    missing = [
        f"{key} ({value['description']})"
        for key, value in declared.items()
        if value["required"] and not values.get(key, "").strip()
    ]
    if missing:
        raise ValueError(f"Form {form['id']!r} needs document values, give them with --set key=value: {missing}")
    for key, text in values.items():
        if "target" in declared[key]:
            section, field = declared[key]["target"].split(".")
            spec[section][field] = text


def _apply_classification(spec: dict[str, Any], wording: tuple[str, str], *, has_cover_page: bool) -> None:
    cover_line, footer = wording
    spec["cover"]["meta_extra"].append(cover_line)
    spec["page"]["footer_left"] = footer
    if not has_cover_page:
        # kami-ko empties the footer of the first page, which is the cover in its own templates.
        quoted = footer.replace("\\", "\\\\").replace('"', '\\"')
        rule = f'@page:first{{@bottom-left{{content:"{quoted}";}}}}'
        spec["style"]["extra_css"] = "\n".join(filter(None, [spec["style"].get("extra_css"), rule]))
