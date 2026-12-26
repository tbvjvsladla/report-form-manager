"""Multi-company Culture Layer resolver and scaffolder (culture/local/<company_slug>/)."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from config_loader import normalize_culture_slug

_TEMPLATE_MAP = {
    "brand_profile.example.json": "brand_profile.json",
    "domain_lexicon.example.json": "domain_lexicon.json",
    "publish_policy.example.json": "publish_policy.json",
    "report_guidelines.example.md": "report_guidelines.md",
    "company_polish_rules.example.json": "company_polish_rules.json",
    "pii_policy.example.json": "pii_policy.json",
    "report_form.example.json": "forms/report/form.json",
}


def list_cultures(rfm_root: Path) -> list[dict[str, Any]]:
    local_root = rfm_root / "culture" / "local"
    if not local_root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(local_root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        entries.append(
            {
                "slug": child.name,
                "path": str(child.resolve()),
                "has_brand_profile": (child / "brand_profile.json").is_file(),
                "has_domain_lexicon": (child / "domain_lexicon.json").is_file(),
                "has_publish_policy": (child / "publish_policy.json").is_file(),
                "has_report_guidelines": (child / "report_guidelines.md").is_file(),
                "has_company_polish_rules": (child / "company_polish_rules.json").is_file(),
                "has_pii_policy": (child / "pii_policy.json").is_file(),
            }
        )
    return entries


def init_culture(slug: str, rfm_root: Path) -> dict[str, Any]:
    clean_slug = normalize_culture_slug(slug)
    if clean_slug is None:
        raise ValueError("Cannot initialize Culture Layer with null/none slug")

    templates_dir = rfm_root / "culture" / "templates"
    target_dir = rfm_root / "culture" / "local" / clean_slug
    if target_dir.exists():
        raise FileExistsError(f"Culture Layer already exists (overwrite forbidden): {target_dir}")

    target_dir.mkdir(parents=True, exist_ok=False)
    (target_dir / "assets").mkdir(parents=True, exist_ok=True)
    (target_dir / "styles").mkdir(parents=True, exist_ok=True)
    created_files: list[str] = []
    for src_name, dst_name in _TEMPLATE_MAP.items():
        src_file = templates_dir / src_name
        if not src_file.is_file():
            raise FileNotFoundError(f"Culture template missing: {src_file}")
        dst_file = target_dir / dst_name
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        created_files.append(str(dst_file.resolve()))

    return {
        "slug": clean_slug,
        "path": str(target_dir.resolve()),
        "created_files": created_files,
        "ready_for_publish": False,
        "next_steps": [
            f"Fill real organization name & logo in {target_dir / 'brand_profile.json'} and place logo in {target_dir / 'assets'}",
            f"Update domain terms in {target_dir / 'domain_lexicon.json'}",
            f"Word the document classifications in {target_dir / 'brand_profile.json'}",
            f"Add company forms next to {target_dir / 'forms' / 'report'}",
        ],
    }


def resolve_culture(
    active_culture: str | None,
    rfm_root: Path,
    *,
    auto_scaffold: bool = True,
) -> dict[str, Any]:
    """Resolve active_culture -> OFF or culture/local/<slug>/ paths (auto-scaffolding unregistered slugs with typo warning)."""
    clean_slug = normalize_culture_slug(active_culture)
    if clean_slug is None:
        return {
            "mode": "off",
            "company": None,
            "dir": None,
            "brand_path": None,
            "lexicon_path": None,
            "policy_path": None,
            "guidelines_path": None,
            "polish_rules_path": None,
            "pii_policy_path": None,
            "scaffolded": False,
            "warning": None,
            "existing_companies": [item["slug"] for item in list_cultures(rfm_root)],
        }

    existing_companies = [item["slug"] for item in list_cultures(rfm_root)]
    target_dir = rfm_root / "culture" / "local" / clean_slug
    scaffolded = False
    warning: str | None = None

    if not target_dir.is_dir():
        if not auto_scaffold:
            raise FileNotFoundError(
                f"Unregistered active_culture {clean_slug!r}. Existing companies: {existing_companies}. "
                f"Run 'rfm.py culture init {clean_slug}' to create it."
            )
        init_culture(clean_slug, rfm_root)
        scaffolded = True
        warning = (
            f"Unregistered active_culture {clean_slug!r} was auto-scaffolded at {target_dir}. "
            f"Existing registered companies: {existing_companies}. "
            "Verify for typos and fill brand_profile.json + logo before form-spec/publish (Fail-Closed)."
        )

    brand_p = target_dir / "brand_profile.json"
    lex_p = target_dir / "domain_lexicon.json"
    pol_p = target_dir / "publish_policy.json"
    guide_p = target_dir / "report_guidelines.md"
    rules_p = target_dir / "company_polish_rules.json"
    pii_p = target_dir / "pii_policy.json"
    return {
        "mode": "active",
        "company": clean_slug,
        "dir": str(target_dir.resolve()),
        "brand_path": str(brand_p.resolve()) if brand_p.is_file() else None,
        "lexicon_path": str(lex_p.resolve()) if lex_p.is_file() else None,
        "policy_path": str(pol_p.resolve()) if pol_p.is_file() else None,
        "guidelines_path": str(guide_p.resolve()) if guide_p.is_file() else None,
        "polish_rules_path": str(rules_p.resolve()) if rules_p.is_file() else None,
        "pii_policy_path": str(pii_p.resolve()) if pii_p.is_file() else None,
        "scaffolded": scaffolded,
        "warning": warning,
        "existing_companies": existing_companies,
    }
