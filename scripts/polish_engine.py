"""Markdown-safe Korean report polishing engine with 2-tier config, host LLM prepare bundle, and im-not-ai gates."""
from __future__ import annotations

import difflib
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from company_polish import brief_section, drop_hits, find_hits, load_rules
from config_loader import load_config
from culture_resolver import resolve_culture
from domain_lexicon import apply_domain_lexicon, load_lexicon
from markdown_mask import mask_markdown, unmask_markdown
import pii_middleware

_HERE = Path(__file__).resolve().parent
_RFM_ROOT = _HERE.parent
_VENDOR_SCRIPTS = _RFM_ROOT / "vendor" / "im_not_ai" / "scripts"
_VENDOR_REFS = _RFM_ROOT / "vendor" / "im_not_ai" / "references"

for _p in (str(_VENDOR_SCRIPTS), str(_VENDOR_REFS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lexical_layer as _im_lex
import metrics_v2 as _im_metrics
import restore_modality as _im_modality
import strip_injected_commas as _im_commas

# Offline/prepass deterministic Korean AI-tell phrase polish rules (deterministic_tiers: T1/T2/T3)
_DETERMINISTIC_RULES: list[tuple[str, str, str, str]] = [
    ("T1", "FILL-01", r"이에\s+있어서\s+중요한\s+점은", "여기서 중요한 점은"),
    ("T1", "FILL-02", r"결론적으로\s+말씀드리자면", "결론적으로"),
    ("T1", "FILL-03", r"매우\s+중요한\s+역할을\s+수행한다", "핵심 역할을 한다"),
    ("T1", "FILL-04", r"매우\s+중요한\s+역할을\s+담당한다", "핵심 역할을 맡는다"),
    ("T1", "FILL-05", r"지속적으로\s+향상시키고\s+있다", "꾸준히 높이고 있다"),
    ("T1", "FILL-06", r"효과적으로\s+개선할\s+수\s+있다", "개선할 수 있다"),
    ("T2", "VERB-01", r"에\s+대하여\s+살펴보면", "을 살펴보면"),
    ("T2", "VERB-02", r"하는\s+것이\s+가능하다", "할 수 있다"),
    ("T2", "VERB-03", r"하는\s+것이\s+필요하다", "해야 한다"),
    ("T2", "VERB-04", r"에\s+대한\s+검증을\s+수행하였다", "을 검증했다"),
    ("T2", "VERB-05", r"에\s+대한\s+분석을\s+수행하였다", "을 분석했다"),
    ("T2", "VERB-06", r"확인할\s+수\s+있었다", "확인했다"),
    ("T3", "CONC-01", r"뿐만\s+아니라\s+또한", "뿐 아니라"),
    ("T3", "CONC-02", r"전반적인\s+측면에서\s+볼\s+때", "전반적으로"),
    ("T3", "CONC-03", r"다양한\s+관점에서\s+고려해\s+볼\s+때", "여러 관점에서 보면"),
]

_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+(?:,\d{3})*(?:\.\d+)?")
_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+")
_HEADING_NUMBER_RE = re.compile(r"^([ \t]*#{1,6}[ \t]+)\d+(?:\.\d+)*\.?(?=\s)", re.M)
_MASK_ONLY_RE = re.compile(r"^[ \t]*⟪RFM_MASK_\d{4}⟫[ \t]*$")
_MASK_TOKEN_RE = re.compile(r"⟪RFM_MASK_\d{4}⟫")


def _extract_numbers(text: str) -> list[str]:
    return [re.sub(r"\s+", "", m.group(0)) for m in _NUMBER_TOKEN_RE.finditer(text)]


def _strip_masks(text: str) -> str:
    return _MASK_TOKEN_RE.sub("", text).strip()


def _numbers_preserved(before: str, floor: str, after: str) -> bool:
    """Exact match, or (when company rules removed sentences) between the floor and the original."""
    if before == floor:
        return _extract_numbers(before) == _extract_numbers(after)
    # Removing a section renumbers the headings after it, so heading numbers are not facts here
    b, f, a = (_extract_numbers(_HEADING_NUMBER_RE.sub(r"\1", x)) for x in (before, floor, after))
    return not (Counter(f) - Counter(a)) and not (Counter(a) - Counter(b))


def _char_change_rate(before: str, after: str) -> float:
    if not before:
        return 0.0
    ratio = difflib.SequenceMatcher(None, before, after).ratio()
    return round(1.0 - ratio, 4)


def _apply_deterministic_rules(
    text: str,
    tiers: list[str],
    *,
    polish_headings: bool,
) -> tuple[str, list[dict[str, Any]]]:
    active_tiers = set(tiers)
    lines = text.splitlines(keepends=True)
    hits: list[dict[str, Any]] = []
    out_lines: list[str] = []

    for line in lines:
        if _MASK_ONLY_RE.match(line.strip()):
            out_lines.append(line)
            continue
        if not polish_headings and _HEADING_RE.match(line):
            out_lines.append(line)
            continue
        current = line
        for tier, rule_id, pattern, replacement in _DETERMINISTIC_RULES:
            if tier not in active_tiers:
                continue
            compiled = re.compile(pattern)
            matches = list(compiled.finditer(current))
            if matches:
                current = compiled.sub(replacement, current)
                hits.append(
                    {
                        "tier": tier,
                        "rule_id": rule_id,
                        "replacement": replacement,
                        "count": len(matches),
                    }
                )
        out_lines.append(current)
    return "".join(out_lines), hits


def _split_paragraphs(text: str) -> list[str]:
    return re.split(r"(\r?\n\r?\n)", text)


def _detect_im_not_ai_lexicon(masked_text: str, genre: str) -> list[dict[str, Any]]:
    plain = _strip_masks(masked_text)
    raw_hits = _im_lex.find_hits(plain, genre=genre)
    return [
        {
            "id": h.get("id"),
            "headword": h.get("headword"),
            "tier": h.get("tier"),
            "match": h.get("match"),
        }
        for h in raw_hits[:50]
    ]


def _run_im_not_ai_gates(before_plain: str, after_plain: str, genre: str) -> dict[str, Any]:
    if not before_plain.strip():
        return {"exit_code": 0, "verdict": "PASS", "change_rate": 0.0, "raw": {}}
    with tempfile.TemporaryDirectory(prefix="rfm_gates_") as td:
        b_path = Path(td) / "before.txt"
        a_path = Path(td) / "after.txt"
        b_path.write_text(before_plain, encoding="utf-8")
        a_path.write_text(after_plain, encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(_VENDOR_SCRIPTS / "verify_gates.py"),
                "--before",
                str(b_path),
                "--after",
                str(a_path),
                "--genre",
                genre,
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    parsed: dict[str, Any] = {}
    parse_error: str | None = None
    stdout_text = proc.stdout.strip()
    if stdout_text:
        json_start = stdout_text.find("{")
        if json_start >= 0:
            try:
                parsed = json.loads(stdout_text[json_start:])
            except json.JSONDecodeError as exc:
                parse_error = str(exc)
    verdict_map = {0: "PASS", 1: "WARN", 2: "ABORT", 3: "ERROR"}
    return {
        "exit_code": proc.returncode,
        "verdict": parsed.get("verdict") or verdict_map.get(proc.returncode, f"EXIT_{proc.returncode}"),
        "change_rate": parsed.get("change_rate"),
        "raw": parsed,
        **({"parse_error": parse_error} if parse_error else {}),
    }


def _run_prepare_monolith_route_hint(plain_text: str, genre: str) -> dict[str, Any]:
    if not plain_text.strip():
        return {"exit_code": 0, "route_hint": "light", "raw_excerpt": ""}
    with tempfile.TemporaryDirectory(prefix="rfm_prep_") as td:
        td_path = Path(td)
        (td_path / "01_input.txt").write_text(plain_text, encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(_VENDOR_SCRIPTS / "prepare_monolith_input.py"),
                "--run-dir",
                str(td_path),
                "--genre",
                genre,
                "--no-sanitize",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"prepare_monolith_input.py failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        metrics_file = td_path / "00_metrics.json"
        route_hint: str | None = None
        if metrics_file.is_file():
            metrics_data = json.loads(metrics_file.read_text(encoding="utf-8"))
            raw_hint = metrics_data.get("route_hint")
            if isinstance(raw_hint, str) and raw_hint.strip():
                route_hint = raw_hint.strip().lower()
        prepared_file = td_path / "02_input_with_metrics.md"
        prepared_text = prepared_file.read_text(encoding="utf-8") if prepared_file.is_file() else proc.stdout
        if route_hint is None:
            route_match = re.search(r"route[_\s]*hint\s*[:=]\s*([A-Za-z0-9_-]+)", prepared_text, re.IGNORECASE)
            route_hint = route_match.group(1).lower() if route_match else "standard"
    return {
        "exit_code": proc.returncode,
        "route_hint": route_hint,
        "raw_excerpt": "\n".join(prepared_text.splitlines()[:40]),
    }


def prepare_polish_bundle(
    source_md: str,
    out_dir: Path,
    *,
    rfm_root: Path | None = None,
    user_config_path: Path | None = None,
    backend_config_path: Path | None = None,
    preset: str | None = None,
    style_profile: str | None = None,
    culture: str | None = None,
    culture_set: bool = False,
) -> dict[str, Any]:
    """Step 1 of host-LLM polishing loop: mask Markdown, run im-not-ai diagnostics, emit polish_brief.{json,md}."""
    root = (rfm_root or _RFM_ROOT).resolve()
    cfg = load_config(
        root,
        user_config_path=user_config_path,
        backend_config_path=backend_config_path,
        preset_override=preset,
        style_profile_override=style_profile,
        culture_override=culture,
        culture_override_set=culture_set,
    )
    p_cfg = cfg["polishing"]
    pres_cfg = cfg["preservation"]
    style_cfg = cfg["style"]
    llm_cfg = p_cfg.get("llm_intervention") or {}
    genre = str(p_cfg.get("genre") or "report")

    culture_info = resolve_culture(cfg["active_culture"], root, auto_scaffold=True)
    raw_protect = pres_cfg.get("protect_blocks")
    protect_blocks = list(raw_protect) if isinstance(raw_protect, list) else None
    masked_src, store = mask_markdown(source_md, protect_blocks=protect_blocks)

    rules_path = culture_info.get("polish_rules_path")
    company_rules = load_rules(Path(rules_path)) if rules_path else None
    company_hits = find_hits(source_md, company_rules) if company_rules else []

    pii_path = culture_info.get("pii_policy_path")
    pii_policy = pii_middleware.load_policy(Path(pii_path)) if pii_path else None
    pii_hits = (
        pii_middleware.scan_markdown(source_md, pii_policy, source_name="source.md")
        if pii_policy and pii_policy.enabled
        else []
    )

    plain = _strip_masks(masked_src)
    metrics = _im_metrics.compute_all_v2(plain) if plain else {}
    lex_hits = _detect_im_not_ai_lexicon(masked_src, genre)
    hint_block = _im_lex.hint_block_for(plain, genre=genre) if plain else ""
    monolith_diag = _run_prepare_monolith_route_hint(plain, genre)

    effective_route = (
        monolith_diag["route_hint"]
        if llm_cfg.get("route") == "auto"
        else str(llm_cfg.get("route") or "standard")
    )

    exceptions: list[str] = []
    if style_cfg.get("preserve_bullet_lists"):
        exceptions.append("C-2 예외: 연속 불릿 목록을 산문으로 강제 통합하지 말고 개조식 구조를 보존한다.")
    if style_cfg.get("prefer_concise_endings"):
        exceptions.append("개조식 보고서 문체에 맞춰 군더더기 없는 간결한 어미를 유지한다.")
    if not p_cfg.get("polish_headings", False):
        exceptions.append("Markdown 헤딩(#..######)은 원문을 그대로 유지한다.")

    brief: dict[str, Any] = {
        "schema_version": 2,
        "active_preset": cfg["active_preset"],
        "style_profile": cfg["style_profile"],
        "im_not_ai_genre": genre,
        "culture": culture_info,
        "llm_intervention": {
            **llm_cfg,
            "effective_route": effective_route,
            "monolith_route_hint": monolith_diag["route_hint"],
            "monolith_exit_code": monolith_diag["exit_code"],
        },
        "style_exceptions": exceptions,
        "thresholds": {
            "max_change_rate_warn": p_cfg.get("max_change_rate_warn"),
            "max_change_rate_abort": p_cfg.get("max_change_rate_abort"),
            "doc_change_rate_abort": p_cfg.get("doc_change_rate_abort"),
        },
        "masked_blocks_count": len(store.items),
        "masked_block_kinds": sorted(set(store.kinds.values())),
        "im_not_ai_lexicon_hits": lex_hits,
        "company_polish_hits": company_hits,
        "pii_hits": [m.to_finding_dict() for m in pii_hits],
        "metrics_before": {
            k: metrics.get(k)
            for k in ("char_count", "sentence_count", "comma_inclusion_rate", "hanja_nominalizer_density")
            if k in metrics
        },
        "reference_docs": [
            "vendor/im_not_ai/references/quick-rules.md",
            "vendor/im_not_ai/references/diagnosis-rules.md",
            "vendor/im_not_ai/references/roles/diagnostician.md",
            "vendor/im_not_ai/references/roles/monolith.md",
            "vendor/im_not_ai/references/roles/finalizer.md",
        ],
        "provenance": cfg["provenance"],
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "masked_source.md").write_text(masked_src, encoding="utf-8")
    (out_dir / "mask_store.json").write_text(
        json.dumps({"items": store.items, "kinds": store.kinds}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "polish_brief.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "# Host LLM Polish Brief (`report-form-manager`)",
        "",
        f"- **active_preset**: `{cfg['active_preset']}` (intensity: `{llm_cfg.get('intensity')}`, effective_route: `{effective_route}`, severities: `{llm_cfg.get('rule_severities')}`, max_dominant_patterns: `{llm_cfg.get('max_dominant_patterns')}`)",
        f"- **style_profile**: `{cfg['style_profile']}` (`genre: {genre}`)",
        f"- **active_culture**: `{culture_info['company']}` (`mode: {culture_info['mode']}`)",
        f"- **thresholds**: warn `{p_cfg.get('max_change_rate_warn')}`, paragraph abort `{p_cfg.get('max_change_rate_abort')}`, doc abort `{p_cfg.get('doc_change_rate_abort')}`",
        "",
        "## 필수 보존·예외 규칙",
        "- `⟪RFM_MASK_NNNN⟫` 토큰은 단 하나도 삭제·수정·재배치하지 않는다.",
        "- 모든 수치·단위·사실·양태를 보존한다.",
    ]
    for exc in exceptions:
        md_lines.append(f"- {exc}")
    if company_rules and company_rules["rules"]:
        md_lines.extend(brief_section(company_rules, company_hits))
    if pii_policy and pii_policy.enabled:
        md_lines.extend(pii_middleware.brief_section(pii_policy, pii_hits))
    if hint_block.strip():
        md_lines.extend(["", "## `im-not-ai` 어휘 힌트", hint_block.strip()])
    g_path = culture_info.get("guidelines_path")
    if g_path and Path(g_path).is_file():
        g_text = Path(g_path).read_text(encoding="utf-8").strip()
        if g_text:
            md_lines.extend(["", "## 도메인 특화 문서 작성 지침 (`report_guidelines.md`)", g_text])
    md_lines.extend(["", "## 참고 지침", *[f"- `{ref}`" for ref in brief["reference_docs"]]])
    (out_dir / "polish_brief.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return brief


def polish_markdown(
    source_md: str,
    *,
    rfm_root: Path | None = None,
    user_config_path: Path | None = None,
    backend_config_path: Path | None = None,
    preset: str | None = None,
    style_profile: str | None = None,
    culture: str | None = None,
    culture_set: bool = False,
    lexicon_path: Path | None = None,
    candidate_md: str | None = None,
    apply_deterministic_prepass: bool = False,
) -> dict[str, Any]:
    """Run Markdown-safe polishing, restoration, domain terminology, and preservation gates."""
    root = (rfm_root or _RFM_ROOT).resolve()
    cfg = load_config(
        root,
        user_config_path=user_config_path,
        backend_config_path=backend_config_path,
        preset_override=preset,
        style_profile_override=style_profile,
        culture_override=culture,
        culture_override_set=culture_set,
    )
    p_cfg = cfg["polishing"]
    pres_cfg = cfg["preservation"]
    term_cfg = cfg["terminology"]
    genre = str(p_cfg.get("genre") or "report")

    culture_info = resolve_culture(cfg["active_culture"], root, auto_scaffold=True)
    effective_lexicon_path: Path | None = lexicon_path
    if effective_lexicon_path is None and culture_info["mode"] == "active" and culture_info["lexicon_path"]:
        effective_lexicon_path = Path(culture_info["lexicon_path"])

    raw_protect = pres_cfg.get("protect_blocks")
    protect_blocks = list(raw_protect) if isinstance(raw_protect, list) else None
    masked_before, store = mask_markdown(source_md, protect_blocks=protect_blocks)

    # Company polishing: sentences matched by the active culture's rules may disappear, everything else is preserved
    rules_path = culture_info.get("polish_rules_path")
    company_rules = load_rules(Path(rules_path)) if rules_path else None
    company_before = find_hits(source_md, company_rules) if company_rules else []
    masked_ref = drop_hits(masked_before, company_rules) if company_before else masked_before
    kept_tokens = _MASK_TOKEN_RE.findall(masked_ref)
    droppable = set(store.items) - set(kept_tokens)

    rule_hits: list[dict[str, Any]] = []
    det_tiers = list(p_cfg.get("deterministic_tiers") or ["T1", "T2"])
    polish_headings = bool(p_cfg.get("polish_headings", False))

    if candidate_md is not None:
        if store.items and _MASK_TOKEN_RE.search(candidate_md):
            found_tokens = _MASK_TOKEN_RE.findall(candidate_md)
            if len(found_tokens) == len(set(found_tokens)) and set(kept_tokens) <= set(found_tokens) <= set(store.items):
                working = candidate_md
                mask_mismatch = False
            else:
                working = masked_before
                mask_mismatch = True
        else:
            masked_cand, cand_store = mask_markdown(candidate_md, protect_blocks=protect_blocks)
            if list(cand_store.items.values()) == [v for k, v in store.items.items() if k not in droppable] and droppable:
                remap = dict(zip(cand_store.items, [k for k in store.items if k not in droppable]))
                working = _MASK_TOKEN_RE.sub(lambda m: remap[m.group(0)], masked_cand)
                mask_mismatch = False
            elif list(cand_store.kinds.values()) != list(store.kinds.values()):
                working = masked_before
                mask_mismatch = True
            else:
                working = masked_cand
                mask_mismatch = False
        if not mask_mismatch and apply_deterministic_prepass:
            working, rule_hits = _apply_deterministic_rules(working, det_tiers, polish_headings=polish_headings)
    else:
        mask_mismatch = False
        working, rule_hits = _apply_deterministic_rules(
            masked_before,
            det_tiers,
            polish_headings=polish_headings,
        )

    # 2) Domain terminology lexicon (only when explicit --lexicon or active_culture is ON)
    domain_applied: list[dict[str, Any]] = []
    terminology_review: list[dict[str, Any]] = []
    num_baseline_masked = masked_before
    num_floor_masked = masked_ref
    if effective_lexicon_path is not None:
        lexicon = load_lexicon(effective_lexicon_path)
        num_baseline_masked, _, _ = apply_domain_lexicon(
            masked_before,
            lexicon,
            apply_confirmed=bool(term_cfg.get("apply_confirmed", True)),
            keep_uncertain_original=True,
            emit_review_flags=False,
        )
        num_floor_masked, _, _ = apply_domain_lexicon(
            masked_ref,
            lexicon,
            apply_confirmed=bool(term_cfg.get("apply_confirmed", True)),
            keep_uncertain_original=True,
            emit_review_flags=False,
        )
        working, domain_applied, terminology_review = apply_domain_lexicon(
            working,
            lexicon,
            apply_confirmed=bool(term_cfg.get("apply_confirmed", True)),
            keep_uncertain_original=bool(term_cfg.get("keep_uncertain_original", True)),
            emit_review_flags=bool(term_cfg.get("emit_review_flags", True)),
        )

    # 3) Local deterministic restoration from im-not-ai (read from preservation section)
    if pres_cfg.get("strip_injected_commas", True):
        working, _ = _im_commas.strip_injected(masked_ref, working)
    if pres_cfg.get("restore_modality", True):
        working, _, _ = _im_modality.restore(masked_ref, working)
    if pres_cfg.get("restore_lexicon", True):
        working, _, _ = _im_lex.restore(masked_ref, working)

    # 4) Paragraph-level & document-level preservation gate
    before_parts = _split_paragraphs(masked_before)
    num_baseline_parts = _split_paragraphs(num_baseline_masked)
    num_floor_parts = _split_paragraphs(num_floor_masked)
    ref_parts = _split_paragraphs(masked_ref)
    after_parts = _split_paragraphs(working)
    rollbacks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    unresolved_aborts: list[dict[str, Any]] = []

    if culture_info.get("warning"):
        warnings.append({"kind": "culture_scaffold", "message": culture_info["warning"]})

    strict_numbers = bool(pres_cfg.get("strict_number_preservation", True))
    allow_rollback = bool(pres_cfg.get("rollback_failed_paragraphs", True))
    warn_threshold = float(p_cfg.get("max_change_rate_warn", 0.30))
    abort_threshold = float(p_cfg.get("max_change_rate_abort", 0.50))
    doc_abort_threshold = float(p_cfg.get("doc_change_rate_abort", 0.50))

    if len(before_parts) == len(after_parts) == len(ref_parts):
        reconciled_parts: list[str] = []
        for idx, (b_seg, nb_seg, nf_seg, r_seg, a_seg) in enumerate(
            zip(before_parts, num_baseline_parts, num_floor_parts, ref_parts, after_parts)
        ):
            if idx % 2 == 1:
                reconciled_parts.append(b_seg)
                continue
            b_nums = _extract_numbers(nb_seg)
            a_nums = _extract_numbers(a_seg)
            seg_rate = min(_char_change_rate(_strip_masks(x), _strip_masks(a_seg)) for x in (b_seg, r_seg) if x == b_seg or x.strip() or not a_seg.strip())
            fail_reason: str | None = None

            if strict_numbers and not _numbers_preserved(nb_seg, nf_seg, a_seg):
                fail_reason = f"numeric_mismatch: before={b_nums} after={a_nums}"
            elif seg_rate >= abort_threshold and len(_strip_masks(b_seg)) >= 20:
                fail_reason = f"paragraph_change_rate_abort: {seg_rate:.2f} >= {abort_threshold:.2f}"

            if fail_reason is not None:
                record = {
                    "paragraph_index": idx // 2,
                    "reason": fail_reason,
                    "before_excerpt": b_seg.strip()[:120],
                    "after_excerpt": a_seg.strip()[:120],
                    "rolled_back": allow_rollback,
                }
                if allow_rollback:
                    reconciled_parts.append(b_seg)
                    rollbacks.append(record)
                else:
                    reconciled_parts.append(a_seg)
                    unresolved_aborts.append(record)
            else:
                if seg_rate >= warn_threshold and len(_strip_masks(b_seg)) >= 20:
                    warnings.append(
                        {
                            "kind": "paragraph_change_rate_warn",
                            "paragraph_index": idx // 2,
                            "change_rate": seg_rate,
                            "threshold": warn_threshold,
                        }
                    )
                reconciled_parts.append(a_seg)
        final_masked = "".join(reconciled_parts)
    else:
        b_nums = _extract_numbers(num_baseline_masked)
        a_nums = _extract_numbers(working)
        doc_rate = min(_char_change_rate(_strip_masks(x), _strip_masks(working)) for x in (masked_before, masked_ref))
        doc_fail_reason: str | None = None
        if strict_numbers and not _numbers_preserved(num_baseline_masked, num_floor_masked, working):
            doc_fail_reason = f"document_numeric_mismatch: before={b_nums} after={a_nums}"
        elif doc_rate >= doc_abort_threshold and len(_strip_masks(masked_before)) >= 20:
            doc_fail_reason = f"document_change_rate_abort: {doc_rate:.2f} >= {doc_abort_threshold:.2f}"

        if doc_fail_reason is not None:
            record = {
                "paragraph_index": -1,
                "reason": doc_fail_reason,
                "before_excerpt": masked_before.strip()[:120],
                "after_excerpt": working.strip()[:120],
                "rolled_back": allow_rollback,
            }
            if allow_rollback:
                final_masked = masked_before
                rollbacks.append(record)
            else:
                final_masked = working
                unresolved_aborts.append(record)
        else:
            if doc_rate >= warn_threshold and len(_strip_masks(masked_before)) >= 20:
                warnings.append(
                    {
                        "kind": "document_change_rate_warn",
                        "change_rate": doc_rate,
                        "threshold": warn_threshold,
                    }
                )
            final_masked = working

    if mask_mismatch:
        unresolved_aborts.append(
            {
                "paragraph_index": -1,
                "reason": "candidate_structural_mask_mismatch",
                "rolled_back": False,
            }
        )

    # 5) Unmask structural blocks byte-for-byte
    final_md, missing_masks = unmask_markdown(final_masked, store)
    missing_masks = [t for t in missing_masks if t not in droppable]
    if missing_masks:
        if allow_rollback:
            final_md = source_md
            final_masked = masked_before
            rollbacks.append(
                {
                    "paragraph_index": -1,
                    "reason": f"missing_mask_tokens: {missing_masks}",
                    "rolled_back": True,
                }
            )
        else:
            unresolved_aborts.append(
                {
                    "paragraph_index": -1,
                    "reason": f"missing_mask_tokens: {missing_masks}",
                    "rolled_back": False,
                }
            )

    # 6) Compute im-not-ai metrics_v2, 197-entry lexicon diagnostics, and 5-axis verify_gates
    company_remaining = find_hits(final_md, company_rules) if company_rules else []
    before_plain = _strip_masks(masked_ref if len(company_remaining) < len(company_before) else masked_before)
    after_plain = _strip_masks(final_masked)
    lex_diagnostics = _detect_im_not_ai_lexicon(masked_before, genre)
    m_before = _im_metrics.compute_all_v2(before_plain) if before_plain else {}
    m_after = _im_metrics.compute_all_v2(after_plain) if after_plain else {}
    gate_summary = _run_im_not_ai_gates(before_plain, after_plain, genre=genre)

    if gate_summary["exit_code"] in (2, 3):
        gate_record = {
            "paragraph_index": -1,
            "reason": f"im_not_ai_verify_gates_exit_{gate_summary['exit_code']}: {gate_summary['verdict']}",
            "rolled_back": bool(allow_rollback and gate_summary["exit_code"] == 2),
        }
        if allow_rollback and gate_summary["exit_code"] == 2:
            final_md = source_md
            final_masked = masked_before
            after_plain = before_plain
            m_after = m_before
            rollbacks.append(gate_record)
        else:
            unresolved_aborts.append(gate_record)

    # 7) Company polishing verdict: a matched sentence left in the final text blocks publication
    company_remaining = find_hits(final_md, company_rules) if company_rules else []
    for hit in company_remaining:
        unresolved_aborts.append(
            {
                "paragraph_index": -1,
                "reason": f"company_polish:{hit['id']} {hit['name']}",
                "before_excerpt": hit["sentence"][:120],
                "fix": hit["fix"],
                "rolled_back": False,
            }
        )

    # 8) Culture PII middleware verdict (full-surface: prose, frontmatter, code, tables, links)
    pii_path = culture_info.get("pii_policy_path")
    pii_policy = pii_middleware.load_policy(Path(pii_path)) if pii_path else None
    pii_remaining = (
        pii_middleware.scan_markdown(final_md, pii_policy, source_name="polished.md")
        if pii_policy and pii_policy.enabled
        else []
    )
    for match in pii_remaining:
        finding = match.to_finding_dict()
        unresolved_aborts.append(
            {
                "paragraph_index": -1,
                "reason": f"pii:{finding['rule_id']} [{finding['surface']}] {finding['rule_name']}",
                "location": finding["location"],
                "preview": finding["preview"],
                "fix": finding["fix"],
                "rolled_back": False,
            }
        )

    overall_change_rate = _char_change_rate(before_plain, after_plain)
    if overall_change_rate >= warn_threshold and len(before_plain) >= 20:
        if not any(w.get("kind") == "document_change_rate_warn" for w in warnings):
            warnings.append(
                {
                    "kind": "document_change_rate_warn",
                    "change_rate": overall_change_rate,
                    "threshold": warn_threshold,
                }
            )

    diff_text = "".join(
        difflib.unified_diff(
            source_md.splitlines(keepends=True),
            final_md.splitlines(keepends=True),
            fromfile="before.md",
            tofile="after.md",
            n=2,
        )
    )

    return {
        "polished_md": final_md,
        "diff": diff_text,
        "report": {
            "schema_version": 2,
            "preset": cfg["active_preset"],
            "style_profile": cfg["style_profile"],
            "im_not_ai_genre": genre,
            "llm_intervention": p_cfg.get("llm_intervention"),
            "culture_mode": culture_info["mode"],
            "active_culture": culture_info["company"],
            "masked_blocks_count": len(store.items),
            "masked_block_kinds": sorted(set(store.kinds.values())),
            "change_rate": overall_change_rate,
            "warnings": warnings,
            "deterministic_rules_applied": rule_hits,
            "im_not_ai_lexicon_diagnostics": lex_diagnostics,
            "domain_terminology_applied": domain_applied,
            "terminology_review": terminology_review,
            "company_polish": {
                "active": company_rules is not None,
                "before": company_before,
                "remaining": company_remaining,
            },
            "pii_scan": {
                "active": bool(pii_policy and pii_policy.enabled),
                "remaining_count": len(pii_remaining),
                "remaining": [m.to_finding_dict() for m in pii_remaining],
            },
            "rollbacks": rollbacks,
            "unresolved_aborts": unresolved_aborts,
            "im_not_ai_gates": gate_summary,
            "metrics_before": {
                k: m_before.get(k)
                for k in ("char_count", "sentence_count", "comma_inclusion_rate", "hanja_nominalizer_density")
                if k in m_before
            },
            "metrics_after": {
                k: m_after.get(k)
                for k in ("char_count", "sentence_count", "comma_inclusion_rate", "hanja_nominalizer_density")
                if k in m_after
            },
            "provenance": cfg["provenance"],
        },
    }
