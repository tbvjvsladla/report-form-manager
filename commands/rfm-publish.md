---
description: Build rounds of a polished report, finalize one as a Generation_docs package, and verify the publish gate
argument-hint: "<polished.md> <title>"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Make and check a deliverable document by delegating to `scripts/rfm.py`. `SKILL.md` (「문서 만들기」) is the single source of truth. Run every command in the root of the calling project, with `scripts/rfm.py` given by its absolute path in this skill's folder.

Full argument string: `$ARGUMENTS`

## Required workflow
1. Make sure the original manuscript, `polish_report.json` and, beside the polished manuscript, `facts.json` exist. `build` stops without them.
2. Choose the form as described in `SKILL.md`. Use the classification that the user gave; if there is none, ask the user which classification applies (`internal`, `confidential` or `external`) and never assume `internal`. Tell the user both in one line. When no culture is active, do not ask, and leave out `--form`, `--classification` and `--set`. If the active culture has a missing or corrupt brand profile, form, or logo, stop (Fail-Closed; never fall back to `KAMI · REPORT`).
3. Run `python3 -B scripts/rfm.py build <polished.md> --original <original.md> --polish-report <polish_report.json> --form <form> --classification <internal|confidential|external> --set <key>=<value>`. Fix every item of `blocks` in the manuscript or the form and build a new round; never edit the documents of a round. `build` replaces the blocked private items in copies; when an error names PII items, rewrite the lines that it gives, or the places of those items if it gives none, and build again. Never render the original wording instead.
4. Run `python3 -B scripts/rfm.py finalize <round> --subject "<title>"`. The first run stops with `review-missing`.
5. Look at every picture listed in `check.pages` of that result yourself and write `<round>/rfm/export_review.json` with its `check.renderer` as `renderer` and one verdict per page (`ok`, `clipped`, `overlap`). The draft pictures of `build` do not count. Then run `finalize` again; add `--with-plain` only when the user asks for the document without interference. A defect needs a new round.
6. Show the PDF and DOCX or PPTX of the package and the remaining `warnings` to the user. Report `pii` of the result: first `not_replaced` with its locations, then `replaced`, `warnings` and `not_inspected`. Say that only the files in `distributable` may be sent out, not the whole folder. Do not register an item or suggest to. Then ask for approval.
7. After approval run `python3 -B scripts/rfm.py publish-check --build-json <package>/build.json --polish-report <package>/rfm/polish_report.json --user-approved` (pass `--allow-deliver-warn-reason "<reason>"` only when the user explicitly approves a `visuals_coverage`/`table_svg_coverage` exception). This skill does not copy documents to a publication folder; the calling project does that when `allowed` is `true`.
