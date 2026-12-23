"""Company forms: culture/local/<slug>/forms/<id>/form.json and the interference layer each one declares.

culture/schema/form.schema.json describes the file. A form states only what differs from the company's
brand_profile.json, and nothing that needs a higher layer than the one it declares.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

LAYERS = ("L1", "L2", "L3", "L4")
# A round has one Office file; only `kami-ko compose` makes slides.
OUTPUTS = (["html", "pdf", "docx"], ["html", "pdf", "pptx"])
REQUIRED_FIELDS = ("schema_version", "id", "name", "layer", "outputs", "values")

# Lowest layer that may use each optional field; "overrides" is L1 except its extra_css.
FIELD_LAYERS = {
    "overrides": "L1",
    "page_limit": "L1",
    "css": "L2",
    "tables": "L2",
    "cover_page": "L2",
    "writer": "L3",
    "orientation": "L3",
    "composer": "L4",
}
OVERRIDE_FIELDS = {
    "cover": {"eyebrow", "logo_path", "logo_alt", "logo_max_height_mm", "show_organization", "subtitle", "meta_extra"},
    "page": {"header_left", "header_right", "footer_center", "footer_right"},
    "style": {"brand_color", "extra_css"},
    "docx": {"heading_color", "author", "company"},
}
VALUE_TARGETS = {
    "cover.eyebrow", "cover.subtitle",
    "page.header_left", "page.header_right", "page.footer_center", "page.footer_right",
    "docx.author",
}
_FORM_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,48}")


def form_ids(company_dir: Path) -> list[str]:
    """Return the names of the form folders of one company."""
    forms_dir = company_dir / "forms"
    if not forms_dir.is_dir():
        return []
    return sorted(p.name for p in forms_dir.iterdir() if p.is_dir() and _FORM_ID_RE.fullmatch(p.name))


def list_forms(company_dir: Path) -> list[dict[str, Any]]:
    return [load_form(company_dir, form_id) for form_id in form_ids(company_dir)]


def load_form(company_dir: Path, form_id: str) -> dict[str, Any]:
    """Read and check one form.

    Raises:
        ValueError: The form is unknown, malformed, or interferes above its declared layer.
        FileNotFoundError: form.json or a file it names is missing.
    """
    known = form_ids(company_dir)
    if form_id not in known:
        raise ValueError(f"Unknown form {form_id!r}. Forms of {company_dir.name}: {known}")
    folder = company_dir / "forms" / form_id
    path = folder / "form.json"
    if not path.is_file():
        raise FileNotFoundError(f"form.json missing: {path}")
    form = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(form, dict):
        raise ValueError(f"{path}: must be a JSON object")
    try:
        _check_fields(form, form_id)
        _check_layer(form)
        _check_values(form["values"])
        _check_overrides(form.get("overrides", {}))
        _check_files(form, folder)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return form


def _check_fields(form: dict[str, Any], form_id: str) -> None:
    missing = [name for name in REQUIRED_FIELDS if name not in form]
    if missing:
        raise ValueError(f"missing fields {missing}")
    unknown = sorted(set(form) - set(REQUIRED_FIELDS) - set(FIELD_LAYERS))
    if unknown:
        raise ValueError(f"unknown fields {unknown}")
    if form["schema_version"] != 1:
        raise ValueError(f"unsupported schema_version {form['schema_version']!r} (expected 1)")
    if form["id"] != form_id:
        raise ValueError(f"id {form['id']!r} differs from the folder name {form_id!r}")
    if not _is_text(form["name"]):
        raise ValueError("name must be a non-empty string")
    if form["layer"] not in LAYERS:
        raise ValueError(f"layer {form['layer']!r} is not one of {list(LAYERS)}")
    outputs = form["outputs"]
    if outputs not in OUTPUTS:
        raise ValueError(f"outputs {outputs!r} must be one of {list(OUTPUTS)}")
    if "pptx" in outputs and "composer" not in form:
        raise ValueError("outputs with pptx need a composer, which writes the slides")
    if form.get("tables", "native") != "native":
        raise ValueError(f"tables {form['tables']!r} must be 'native'")
    if form.get("orientation", "portrait") not in ("portrait", "landscape"):
        raise ValueError(f"orientation {form['orientation']!r} must be 'portrait' or 'landscape'")
    page_limit = form.get("page_limit", 1)
    if not isinstance(page_limit, int) or isinstance(page_limit, bool) or page_limit < 1:
        raise ValueError(f"page_limit {page_limit!r} must be a positive whole number")
    if not isinstance(form.get("cover_page", True), bool):
        raise ValueError("cover_page must be true or false")


def _check_layer(form: dict[str, Any]) -> None:
    used = {name: lowest for name, lowest in FIELD_LAYERS.items() if name in form}
    style = form["overrides"].get("style") if isinstance(form.get("overrides"), dict) else None
    if isinstance(style, dict) and "extra_css" in style:
        used["overrides.style.extra_css"] = "L2"
    too_wide = [f"{name} needs {lowest}" for name, lowest in used.items() if lowest > form["layer"]]
    if too_wide:
        raise ValueError(f"interference above the declared layer {form['layer']}: {', '.join(too_wide)}")


def _check_values(values: Any) -> None:
    if not isinstance(values, dict):
        raise ValueError("values must be an object")
    for key, value in values.items():
        if (
            not isinstance(value, dict)
            or set(value) - {"description", "required", "target"}
            or not _is_text(value.get("description"))
            or not isinstance(value.get("required"), bool)
        ):
            raise ValueError(f"values.{key} must hold description, required (true or false) and optionally target")
        if "target" in value and value["target"] not in VALUE_TARGETS:
            raise ValueError(f"values.{key}.target {value['target']!r} is not one of {sorted(VALUE_TARGETS)}")


def _check_overrides(overrides: Any) -> None:
    if not isinstance(overrides, dict) or not all(isinstance(fields, dict) for fields in overrides.values()):
        raise ValueError("overrides must be an object of objects")
    for section, fields in overrides.items():
        unknown = sorted(set(fields) - OVERRIDE_FIELDS.get(section, set()))
        if section not in OVERRIDE_FIELDS or unknown:
            hint = " (the document classification sets footer_left)" if "footer_left" in unknown else ""
            raise ValueError(f"overrides.{section} cannot set {unknown or sorted(fields)}{hint}")
    if not isinstance(overrides.get("style", {}).get("extra_css", ""), str):
        raise ValueError("overrides.style.extra_css must be a string")


def _check_files(form: dict[str, Any], folder: Path) -> None:
    css = form.get("css", [])
    if not isinstance(css, list):
        raise ValueError("css must be a list of file names")
    for name in [*css, *(form[field] for field in ("writer", "composer") if field in form)]:
        if not _is_text(name) or Path(name).name != name:
            raise ValueError(f"{name!r} must name a file inside the form folder")
        if not (folder / name).is_file():
            raise FileNotFoundError(f"File named by form.json is missing: {folder / name}")


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())
