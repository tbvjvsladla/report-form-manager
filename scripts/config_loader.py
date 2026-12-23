"""Zero-dependency 2-tier YAML/JSON config loader (user_config[.local].yaml + backend_config.yaml)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_CULTURE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")

USER_CONFIG_ALLOWED_KEYS = frozenset({
    "schema_version",
    "active_preset",
    "style_profile",
    "active_culture",
    "export_tools",
})


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in ("null", "Null", "NULL", "~"):
        return None
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if _INT_RE.match(val):
        return int(val)
    if _FLOAT_RE.match(val):
        return float(val)
    return val


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def parse_simple_yaml(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("Config root must be a mapping")
        return parsed

    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.strip()))

    def parse_block(start: int, base_indent: int) -> tuple[Any, int]:
        if start >= len(lines):
            return {}, start
        if lines[start][1].startswith("- "):
            items: list[Any] = []
            idx = start
            while idx < len(lines) and lines[idx][0] == base_indent and lines[idx][1].startswith("- "):
                item_text = lines[idx][1][2:].strip()
                items.append(_parse_scalar(item_text))
                idx += 1
            return items, idx

        mapping: dict[str, Any] = {}
        idx = start
        while idx < len(lines) and lines[idx][0] == base_indent:
            content = lines[idx][1]
            if ":" not in content:
                raise ValueError(f"Invalid YAML line: {content}")
            key, rest = content.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            idx += 1
            if rest:
                mapping[key] = _parse_scalar(rest)
            elif idx < len(lines) and lines[idx][0] > base_indent:
                child, idx = parse_block(idx, lines[idx][0])
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, idx

    result, _ = parse_block(0, lines[0][0] if lines else 0)
    if not isinstance(result, dict):
        raise ValueError("Config root must be a mapping")
    return result


def normalize_culture_slug(raw: Any) -> str | None:
    """Normalize active_culture: null/~/''/'none' -> None (OFF); otherwise validate safe slug."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null", "~"):
        return None
    if not _CULTURE_SLUG_RE.match(text):
        raise ValueError(
            f"Invalid active_culture slug {raw!r}: must match ^[a-z0-9][a-z0-9_-]{{0,48}}$ (path traversal forbidden)"
        )
    return text


def resolve_user_config_path(rfm_root: Path, explicit_user_config: Path | None = None) -> tuple[Path, str]:
    """Resolve user_config with priority: --user-config > configs/user_config.local.yaml > configs/user_config.yaml."""
    if explicit_user_config is not None:
        if not explicit_user_config.is_file():
            raise FileNotFoundError(f"Explicit user_config not found: {explicit_user_config}")
        return explicit_user_config.resolve(), "explicit"
    local_cfg = rfm_root / "configs" / "user_config.local.yaml"
    if local_cfg.is_file():
        return local_cfg.resolve(), "local_override"
    default_cfg = rfm_root / "configs" / "user_config.yaml"
    if not default_cfg.is_file():
        raise FileNotFoundError(f"Default user_config not found: {default_cfg}")
    return default_cfg.resolve(), "default"


def load_config(
    rfm_root: Path | None = None,
    *,
    user_config_path: Path | None = None,
    backend_config_path: Path | None = None,
    preset_override: str | None = None,
    style_profile_override: str | None = None,
    culture_override: str | None = None,
    culture_override_set: bool = False,
) -> dict[str, Any]:
    """Load 2-tier config (user_config + backend_config) and return merged resolved_config with provenance."""
    root = (rfm_root or Path(__file__).resolve().parent.parent).resolve()
    u_path, u_source = resolve_user_config_path(root, user_config_path)
    b_path = (backend_config_path or (root / "configs" / "backend_config.yaml")).resolve()

    if not b_path.is_file():
        raise FileNotFoundError(f"Backend config not found: {b_path}")

    user_raw = parse_simple_yaml(u_path.read_text(encoding="utf-8"))
    unknown_keys = sorted(set(user_raw.keys()) - USER_CONFIG_ALLOWED_KEYS)
    if unknown_keys:
        raise ValueError(
            f"Unknown keys in user_config ({u_path.name}): {unknown_keys}. "
            f"Allowed keys: {sorted(USER_CONFIG_ALLOWED_KEYS)}"
        )
    if user_raw.get("schema_version") != 2:
        raise ValueError(f"Unsupported user_config schema_version: {user_raw.get('schema_version')} (expected 2)")

    backend_raw = parse_simple_yaml(b_path.read_text(encoding="utf-8"))
    if backend_raw.get("schema_version") != 2:
        raise ValueError(f"Unsupported backend_config schema_version: {backend_raw.get('schema_version')} (expected 2)")

    presets = backend_raw.get("presets") or {}
    style_profiles = backend_raw.get("style_profiles") or {}

    active_preset = preset_override or user_raw.get("active_preset")
    if active_preset not in presets:
        raise ValueError(f"Unknown active_preset {active_preset!r}; available: {sorted(presets)}")

    style_profile = style_profile_override or user_raw.get("style_profile")
    if style_profile not in style_profiles:
        raise ValueError(f"Unknown style_profile {style_profile!r}; available: {sorted(style_profiles)}")

    export_tools = user_raw.get("export_tools") or {}
    if not isinstance(export_tools, dict):
        raise ValueError(f"export_tools must be a mapping: {export_tools!r}")

    raw_culture = culture_override if culture_override_set else user_raw.get("active_culture")
    active_culture = normalize_culture_slug(raw_culture)

    preset_spec = json.loads(json.dumps(presets[active_preset]))
    style_spec = json.loads(json.dumps(style_profiles[style_profile]))

    resolved: dict[str, Any] = {
        "schema_version": 2,
        "active_preset": active_preset,
        "style_profile": style_profile,
        "active_culture": active_culture,
        "export_tools": export_tools,
        "style": style_spec,
        "polishing": {
            "genre": style_spec["im_not_ai_genre"],
            **preset_spec,
        },
        "preservation": json.loads(json.dumps(backend_raw.get("preservation") or {})),
        "terminology": json.loads(json.dumps(backend_raw.get("terminology") or {})),
        "overlay": json.loads(json.dumps(backend_raw.get("overlay") or {})),
        "publish_gate": json.loads(json.dumps(backend_raw.get("publish_gate") or {})),
        "presets": json.loads(json.dumps(presets)),
        "style_profiles": json.loads(json.dumps(style_profiles)),
        "provenance": {
            "user_config_path": str(u_path),
            "user_config_source": u_source,
            "backend_config_path": str(b_path),
            "cli_overrides": {
                "preset": preset_override,
                "style_profile": style_profile_override,
                "active_culture": active_culture if culture_override_set else None,
            },
        },
    }
    return resolved
