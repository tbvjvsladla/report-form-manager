---
description: Polish a Markdown report with im-not-ai diagnostics, host-LLM rewriting, domain lexicon, and 5-axis preservation gates
argument-hint: "<input.md> [--preset conservative|balanced|assertive]"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Run the 3-step `report-form-manager` Markdown polishing workflow by delegating to `scripts/rfm.py` and `SKILL.md`.

Full argument string: `$ARGUMENTS`

## Required workflow
1. Run `python3 -B scripts/rfm.py prepare --input <input.md> --out-dir <work>/prep` (passing `--preset` if specified).
2. Read `<work>/prep/polish_brief.md` (which includes active preset rules, `style_profile` exceptions, `im-not-ai` hints, the active culture's `report_guidelines.md`, and the company polishing section listing sentences to delete or rewrite).
3. Polish `<work>/prep/masked_source.md` into `<work>/prep/candidate_masked.md` while keeping every `⟪RFM_MASK_NNNN⟫` token and 100% of numbers, units, facts, and modality intact, except in sentences the company polishing section lists.
4. Run `python3 -B scripts/rfm.py polish --input <input.md> --candidate-md <work>/prep/candidate_masked.md --output <work>/polished.md --report <work>/polish_report.json --diff <work>/polish.diff`.
5. Report the 5-axis gate verdict, change rate, applied `confirmed` domain terms, `uncertain` review flags (`terminology_review`), remaining `company_polish` hits, rollbacks, and Before/After diff.
