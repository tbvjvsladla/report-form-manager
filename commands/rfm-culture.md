---
description: Manage multi-company Culture Layer profiles (list, init, switch, show)
argument-hint: "[list|init|switch|show] [slug]"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Manage `report-form-manager` Culture Layer profiles by delegating to `scripts/rfm.py` and `SKILL.md` as the single source of truth. Do not hardcode company names or bypass Fail-Closed checks.

Full argument string: `$ARGUMENTS`

## Routing
- No arguments or `list` → run `python3 -B scripts/rfm.py culture list` and report the active culture from `python3 -B scripts/rfm.py config`.
- `init <slug>` → run `python3 -B scripts/rfm.py culture init <slug>` to scaffold `culture/local/<slug>/` (`brand_profile.json`, `domain_lexicon.json`, `publish_policy.json`, `report_guidelines.md`, `company_polish_rules.json`, `forms/report/form.json`, `assets/`, `styles/`). It creates no `pii_policy.json`; `rfm.py pii add` does when the user registers the first private item.
- `switch <slug|none>` → update `active_culture` inside the Git-excluded `configs/user_config.local.yaml` (never in tracked `configs/user_config.yaml`), then verify with `python3 -B scripts/rfm.py config`.
- `show [slug]` → inspect `brand_profile.json`, `report_guidelines.md`, and `assets/` readiness for the active or named culture, list its forms with `python3 -B scripts/rfm.py forms list --culture <slug>`, and show its matrix of private items with `python3 -B scripts/rfm.py pii show --culture <slug>`. Run `pii add` or `pii remove` only when the user explicitly says so, and report the change in one line.
