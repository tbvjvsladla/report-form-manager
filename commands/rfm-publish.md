---
description: Emit Fail-Closed form-spec, render via kami-ko --form-spec, and verify the 4-condition publish gate
argument-hint: "<polished.md> <out_dir>"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Execute the Fail-Closed brand overlay render and publication gate check by delegating to `scripts/rfm.py` and the installed `kami-ko` binary.

Full argument string: `$ARGUMENTS`

## Required workflow
1. Choose the form and document classification as described in `SKILL.md`, tell the user in one line, then emit `--form-spec` with `python3 -B scripts/rfm.py form-spec --form <form> --classification <internal|confidential|external> --set <key>=<value> --output <work>/form-spec.json`. If the active culture has a missing/corrupt brand profile, form, or logo, abort immediately (Fail-Closed; never fall back to `KAMI · REPORT`).
2. Render PDF, HTML, and DOCX via `kami-ko report <polished.md> <out_dir> --form-spec <work>/form-spec.json`.
3. Evaluate the Fail-Closed publication gate (`brand_applied`, `deliver.ready`, `deliver_warnings_resolved`, `unresolved_aborts == []`, `user_approved`) via `python3 -B scripts/rfm.py publish-check --build-json <out_dir>/build.json --polish-report <work>/polish_report.json` (pass `--allow-deliver-warn-reason "<reason>"` only when the user explicitly approves a `visuals_coverage`/`table_svg_coverage` exception).
4. Present the rendered PDF/DOCX and gate summary to the user. This skill does not copy documents to a publication folder; the calling project does that after explicit user approval and `allowed: true`.
