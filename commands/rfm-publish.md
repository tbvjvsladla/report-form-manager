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
2. Choose the form and document classification as described in `SKILL.md` and tell the user in one line. If the active culture has a missing or corrupt brand profile, form, or logo, stop (Fail-Closed; never fall back to `KAMI · REPORT`).
3. Run `python3 -B scripts/rfm.py build <polished.md> --original <original.md> --polish-report <polish_report.json> --form <form> --classification <internal|confidential|external> --set <key>=<value>`. Fix every item of `blocks` in the manuscript or the form and build a new round; never edit the documents of a round.
4. Run `python3 -B scripts/rfm.py finalize <round> --subject "<title>"`. The first run stops with `review-missing`.
5. Look at every picture listed in `check.pages` of that result yourself and write `<round>/rfm/export_review.json` with its `check.renderer` as `renderer` and one verdict per page (`ok`, `clipped`, `overlap`). The draft pictures of `build` do not count. Then run `finalize` again; add `--with-plain` only when the user asks for the document without interference. A defect needs a new round.
6. Show the PDF and DOCX or PPTX of the package and the remaining `warnings` to the user and ask for approval.
7. After approval run `python3 -B scripts/rfm.py publish-check --build-json <package>/build.json --polish-report <package>/rfm/polish_report.json --user-approved` (pass `--allow-deliver-warn-reason "<reason>"` only when the user explicitly approves a `visuals_coverage`/`table_svg_coverage` exception). This skill does not copy documents to a publication folder; the calling project does that when `allowed` is `true`.
