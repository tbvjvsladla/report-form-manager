"""Fail-Closed Culture Layer brand profile validator and kami-ko --form-spec emitter."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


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


def build_form_spec(brand_profile_path: Path, output_spec_path: Path | None = None) -> dict[str, Any]:
    """Validate brand_profile.json Fail-Closed and produce kami-ko --form-spec schema_version=1."""
    if not brand_profile_path.is_file():
        raise FileNotFoundError(f"Brand profile missing (Fail-Closed): {brand_profile_path}")

    profile = json.loads(brand_profile_path.read_text(encoding="utf-8"))
    if profile.get("schema_version") != 1:
        raise ValueError(f"Unsupported brand_profile schema_version: {profile.get('schema_version')}")

    org = profile.get("organization")
    if not isinstance(org, dict) or not org.get("name_ko") or not org.get("name_en"):
        raise ValueError("brand_profile.organization requires non-empty name_ko and name_en")

    cover = profile.get("cover")
    if not isinstance(cover, dict) or not cover.get("eyebrow") or not cover.get("logo_path"):
        raise ValueError("brand_profile.cover requires non-empty eyebrow and logo_path")

    raw_logo = Path(cover["logo_path"])
    resolved_logo = raw_logo if raw_logo.is_absolute() else (brand_profile_path.parent / raw_logo).resolve()
    _validate_logo_file(resolved_logo)

    form_spec: dict[str, Any] = {
        "schema_version": 1,
        "cover": {
            "eyebrow": str(cover["eyebrow"]),
            "logo_path": str(resolved_logo),
            "logo_alt": str(cover.get("logo_alt") or f"{org['name_ko']} ({org['name_en']})"),
        },
    }
    if cover.get("show_organization", True):
        form_spec["cover"]["organization"] = f"{org['name_ko']} ({org['name_en']})"
    if cover.get("logo_max_height_mm") is not None:
        form_spec["cover"]["logo_max_height_mm"] = float(cover["logo_max_height_mm"])
    if cover.get("subtitle"):
        form_spec["cover"]["subtitle"] = str(cover["subtitle"])
    if cover.get("meta_extra"):
        form_spec["cover"]["meta_extra"] = [str(item) for item in cover["meta_extra"]]

    if isinstance(profile.get("page"), dict) and profile["page"]:
        form_spec["page"] = {k: v for k, v in profile["page"].items() if v is not None}

    if isinstance(profile.get("style"), dict) and profile["style"]:
        style = dict(profile["style"])
        if style.get("extra_css_path"):
            css_p = Path(style["extra_css_path"])
            resolved_css = css_p if css_p.is_absolute() else (brand_profile_path.parent / css_p).resolve()
            if not resolved_css.is_file():
                raise FileNotFoundError(f"Brand extra_css_path missing (Fail-Closed): {resolved_css}")
            style["extra_css_path"] = str(resolved_css)
        form_spec["style"] = {k: v for k, v in style.items() if v is not None}

    if isinstance(profile.get("docx"), dict) and profile["docx"]:
        form_spec["docx"] = {k: v for k, v in profile["docx"].items() if v is not None}

    if isinstance(profile.get("output"), dict) and profile["output"].get("stem"):
        form_spec["output"] = {"stem": str(profile["output"]["stem"])}

    if output_spec_path is not None:
        output_spec_path.parent.mkdir(parents=True, exist_ok=True)
        output_spec_path.write_text(json.dumps(form_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return form_spec
