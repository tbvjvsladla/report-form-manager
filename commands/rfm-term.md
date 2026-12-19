---
description: Research awkward translated or internal terms and register them into the active Culture Layer domain lexicon
argument-hint: "[research|add|list] <expression or instruction>"
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

Research and register domain terminology for the active Culture Layer by delegating to `scripts/rfm.py lexicon` and `SKILL.md`.

Full argument string: `$ARGUMENTS`

## Routing
- `list` → inspect the active culture's `domain_lexicon.json` and summarize `confirmed` vs `uncertain` entries.
- `research <term or sentence>` (or natural-language correction request) →
  1. Investigate standard domain/academic terminology (using web search or Perplexity MCP if available) and present 1–3 evidence-backed replacement candidates.
  2. Distinguish `confirmed` (unambiguous deterministic replacement) vs `uncertain` (context-dependent review flag that keeps original text).
  3. Wait for user confirmation before writing.
- `add` (or after user approves a research recommendation) → run `python3 -B scripts/rfm.py lexicon add --source <src> --target <tgt> --confidence <confirmed|uncertain> --evidence <reason>`, and add context-disambiguation notes to `report_guidelines.md` when needed.
