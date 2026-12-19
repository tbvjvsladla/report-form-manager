"""Project Culture Layer domain terminology lexicon manager and applier."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))


def load_lexicon(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Domain lexicon file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1 or not isinstance(data.get("entries"), list):
        raise ValueError(f"Invalid domain lexicon schema: {path}")
    for entry in data["entries"]:
        if entry.get("confidence") not in ("confirmed", "uncertain"):
            raise ValueError(f"Invalid confidence in lexicon entry {entry.get('id')!r}")
        if not entry.get("source_terms") or not entry.get("target_term"):
            raise ValueError(f"Missing source_terms or target_term in entry {entry.get('id')!r}")
    return data


def add_or_update_entry(
    path: Path,
    source_terms: list[str],
    target_term: str,
    confidence: str,
    evidence: str,
    context_rule: str = "",
    entry_id: str | None = None,
    added_by: str = "user",
) -> dict[str, Any]:
    if confidence not in ("confirmed", "uncertain"):
        raise ValueError(f"confidence must be 'confirmed' or 'uncertain', got {confidence!r}")
    clean_sources = [s.strip() for s in source_terms if s.strip()]
    if not clean_sources or not target_term.strip() or not evidence.strip():
        raise ValueError("source_terms, target_term, and evidence must be non-empty")

    if path.is_file():
        data = load_lexicon(path)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"schema_version": 1, "domain": path.parent.name, "entries": []}

    now_kst = datetime.now(KST).isoformat(timespec="seconds")
    existing_ids = {item.get("id") for item in data["entries"]}
    if entry_id:
        resolved_id = entry_id
    else:
        seq = len(data["entries"]) + 1
        while f"term-{seq:03d}" in existing_ids:
            seq += 1
        resolved_id = f"term-{seq:03d}"

    new_entry = {
        "id": resolved_id,
        "source_terms": clean_sources,
        "target_term": target_term.strip(),
        "confidence": confidence,
        "context_rule": context_rule.strip(),
        "evidence": evidence.strip(),
        "added_at": now_kst,
        "added_by": added_by,
    }

    existing_idx = next(
        (
            i
            for i, item in enumerate(data["entries"])
            if item.get("id") == resolved_id or set(item.get("source_terms", [])) == set(clean_sources)
        ),
        None,
    )
    if existing_idx is not None:
        data["entries"][existing_idx] = new_entry
    else:
        data["entries"].append(new_entry)

    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return new_entry


def apply_domain_lexicon(
    masked_text: str,
    lexicon: dict[str, Any],
    *,
    apply_confirmed: bool = True,
    keep_uncertain_original: bool = True,
    emit_review_flags: bool = True,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply confirmed domain terms and emit review flags for uncertain terms without blind replacement."""
    working = masked_text
    applied: list[dict[str, Any]] = []
    uncertain_flags: list[dict[str, Any]] = []

    def _sort_key(entry: dict[str, Any]) -> tuple[int, int]:
        first_src = (entry.get("source_terms") or [""])[0]
        is_suffix_compound = 0 if (" " not in first_src and first_src.endswith(("당", "별", "마다"))) else 1
        return (is_suffix_compound, -len(first_src))

    for entry in sorted(lexicon.get("entries", []), key=_sort_key):
        entry_id = entry["id"]
        target = entry["target_term"]
        confidence = entry["confidence"]
        for raw_src in entry["source_terms"]:
            pattern = re.compile(re.escape(raw_src))
            matches = list(pattern.finditer(working))
            if not matches:
                continue
            if confidence == "confirmed" and apply_confirmed:
                working = pattern.sub(lambda _: target, working)
                applied.append(
                    {
                        "id": entry_id,
                        "source": raw_src,
                        "target": target,
                        "count": len(matches),
                        "evidence": entry.get("evidence", ""),
                    }
                )
            elif confidence == "uncertain" and keep_uncertain_original:
                if emit_review_flags:
                    uncertain_flags.append(
                        {
                            "id": entry_id,
                            "status": "uncertain",
                            "source": raw_src,
                            "suggested_target": target,
                            "count": len(matches),
                            "context_rule": entry.get("context_rule", ""),
                            "evidence": entry.get("evidence", ""),
                            "action": "kept_original_for_review",
                        }
                    )

    return working, applied, uncertain_flags
