---
description: View or update the active Culture Layer's common report structure, cover, and writing guidelines
argument-hint: "[show|add] <cover, layout, or writing guideline>"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Manage the active Culture Layer's common report writing and layout guidelines (`report_guidelines.md`, `brand_profile.json`, `styles/cover.css`, `forms/<form>/form.json`) without modifying `kami-ko` core or tracked universal files.

Full argument string: `$ARGUMENTS`

## Routing
- No arguments or `show` → read and summarize the active culture's `report_guidelines.md`, `brand_profile.json`, and `styles/`.
- `add <guideline>` →
  1. Classify whether the rule belongs in deterministic overlay (`brand_profile.json` / `styles/cover.css` for every form, `forms/<form>/` for one form) or host-LLM authoring/polishing guidance (`report_guidelines.md`, automatically injected into `polish_brief.md` by `rfm.py prepare`).
  2. If the rule bans a kind of sentence, add it to `company_polish_rules.json` with `must_hit`/`must_pass` examples and run `python3 -B scripts/company_polish.py <file>`.
  3. Apply the update cleanly inside `culture/local/<active_culture>/` and verify with `rfm.py form-spec --classification internal` or `rfm.py prepare`.
