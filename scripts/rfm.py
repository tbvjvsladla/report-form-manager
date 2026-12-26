#!/usr/bin/env python3
"""Unified CLI entrypoint for report-form-manager (2-tier config, multi-culture, host LLM orchestration)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_RFM_ROOT = _HERE.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from company_forms import list_forms, load_form
from config_loader import load_config
from culture_resolver import init_culture, list_cultures, resolve_culture
from domain_lexicon import add_or_update_entry, load_lexicon
from form_overlay import CLASSIFICATIONS, build_form_spec
import pii_middleware
import pii_policy
import pii_scan
from polish_engine import polish_markdown, prepare_polish_bundle
from publish_gate import evaluate_publish_gate, refuse_retired_policy


def _add_common_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--user-config", default=None, help="Explicit path to user_config YAML")
    parser.add_argument("--backend-config", default=None, help="Explicit path to backend_config YAML")
    parser.add_argument("--preset", default=None, help="Override active_preset (conservative|balanced|assertive)")
    parser.add_argument("--style-profile", default=None, help="Override style_profile (bullet-concise|narrative)")
    parser.add_argument("--culture", default=None, help="Override active_culture (<slug>|none)")


def _add_form_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--form", default=None, help="Form name from 'forms list' (default: report)")
    parser.add_argument("--classification", choices=CLASSIFICATIONS, default=None, help="Default: internal")
    parser.add_argument("--mark-confidential", action="store_true", help="Confidential footer on an external document")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="Document value of the form")


def _cfg_kwargs(args: argparse.Namespace) -> dict:
    return {
        "rfm_root": _RFM_ROOT,
        "user_config_path": Path(args.user_config) if args.user_config else None,
        "backend_config_path": Path(args.backend_config) if args.backend_config else None,
        "preset_override": args.preset,
        "style_profile_override": args.style_profile,
        "culture_override": args.culture,
        "culture_override_set": args.culture is not None,
    }


def cmd_config(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(**_cfg_kwargs(args))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    src = Path(args.input)
    if not src.is_file():
        print(json.dumps({"error": f"Input Markdown not found: {src}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        brief = prepare_polish_bundle(
            src.read_text(encoding="utf-8"),
            Path(args.out_dir),
            rfm_root=_RFM_ROOT,
            user_config_path=Path(args.user_config) if args.user_config else None,
            backend_config_path=Path(args.backend_config) if args.backend_config else None,
            preset=args.preset,
            style_profile=args.style_profile,
            culture=args.culture,
            culture_set=args.culture is not None,
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 0


def cmd_polish(args: argparse.Namespace) -> int:
    src = Path(args.input)
    if not src.is_file():
        print(json.dumps({"error": f"Input Markdown not found: {src}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    candidate_text = Path(args.candidate_md).read_text(encoding="utf-8") if args.candidate_md else None
    try:
        result = polish_markdown(
            src.read_text(encoding="utf-8"),
            rfm_root=_RFM_ROOT,
            user_config_path=Path(args.user_config) if args.user_config else None,
            backend_config_path=Path(args.backend_config) if args.backend_config else None,
            preset=args.preset,
            style_profile=args.style_profile,
            culture=args.culture,
            culture_set=args.culture is not None,
            lexicon_path=Path(args.lexicon) if args.lexicon else None,
            candidate_md=candidate_text,
            apply_deterministic_prepass=bool(args.apply_deterministic_prepass),
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    out_md = Path(args.output)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(result["polished_md"], encoding="utf-8")

    if args.diff:
        diff_path = Path(args.diff)
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff_path.write_text(result["diff"], encoding="utf-8")

    if args.report:
        rep_path = Path(args.report)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        rep_path.write_text(json.dumps(result["report"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(result["report"], ensure_ascii=False, indent=2))
    return 2 if result["report"]["unresolved_aborts"] else 0


def cmd_culture_list(_args: argparse.Namespace) -> int:
    print(json.dumps({"cultures": list_cultures(_RFM_ROOT)}, ensure_ascii=False, indent=2))
    return 0


def cmd_culture_init(args: argparse.Namespace) -> int:
    try:
        info = init_culture(args.slug, _RFM_ROOT)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _resolve_lexicon_path(args: argparse.Namespace) -> Path:
    if args.lexicon:
        return Path(args.lexicon)
    cfg = load_config(**_cfg_kwargs(args))
    c_info = resolve_culture(cfg["active_culture"], _RFM_ROOT, auto_scaffold=True)
    if c_info["mode"] != "active" or not c_info["dir"]:
        raise ValueError("active_culture is OFF and --lexicon was not provided")
    return Path(c_info["dir"]) / "domain_lexicon.json"


def cmd_lexicon_add(args: argparse.Namespace) -> int:
    try:
        lex_path = _resolve_lexicon_path(args)
        entry = add_or_update_entry(
            lex_path,
            source_terms=args.source,
            target_term=args.target,
            confidence=args.confidence,
            evidence=args.evidence,
            context_rule=args.context_rule or "",
            entry_id=args.id,
            added_by=args.added_by,
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(entry, ensure_ascii=False, indent=2))
    return 0


def cmd_lexicon_list(args: argparse.Namespace) -> int:
    try:
        lex_path = _resolve_lexicon_path(args)
        data = load_lexicon(lex_path)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _active_company_dir(args: argparse.Namespace, *, auto_scaffold: bool = True) -> Path | None:
    """Return the company folder, or None when active_culture is off."""
    cfg = load_config(**_cfg_kwargs(args))
    c_info = resolve_culture(cfg["active_culture"], _RFM_ROOT, auto_scaffold=auto_scaffold)
    if c_info.get("warning"):
        print(json.dumps({"warning": c_info["warning"]}, ensure_ascii=False), file=sys.stderr)
    return Path(c_info["dir"]) if c_info["dir"] else None


def cmd_forms(args: argparse.Namespace) -> int:
    try:
        company_dir = _active_company_dir(args)
        if company_dir is None:
            raise ValueError("active_culture is OFF; forms belong to a company (use --culture <slug>)")
        if args.forms_cmd == "show":
            result = load_form(company_dir, args.form)
        else:
            result = {"company": company_dir.name, "forms": list_forms(company_dir)}
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _document_values(assignments: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for assignment in assignments:
        key, separator, text = assignment.partition("=")
        if not separator or not key:
            raise ValueError(f"--set {assignment!r} must be key=value")
        if key in values:
            raise ValueError(f"--set {key} is given twice")
        values[key] = text
    return values


def _refuse_form_options(args: argparse.Namespace) -> None:
    """Refuse what only a company can give, when active_culture is off."""
    if args.form or args.classification or args.mark_confidential or args.set:
        raise ValueError("active_culture is OFF; a form or classification needs a company")


def cmd_form_spec(args: argparse.Namespace) -> int:
    try:
        company_dir = Path(args.brand).resolve().parent if args.brand else _active_company_dir(args)
        if company_dir is None:
            _refuse_form_options(args)
            print(
                json.dumps(
                    {"culture_mode": "off", "form_spec_applied": False, "active_culture": None},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        spec = build_form_spec(
            company_dir,
            args.form or "report",
            classification=args.classification or "internal",
            mark_confidential=args.mark_confidential,
            values=_document_values(args.set),
        )
        text = json.dumps(spec, ensure_ascii=False, indent=2)
        if args.output:
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "fail_closed": True}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(text)
    return 0


def cmd_publish_check(args: argparse.Namespace) -> int:
    try:
        pii_policy_path: Path | None = None
        if args.culture_off:
            culture_active = False
        else:
            cfg = load_config(**_cfg_kwargs(args))
            c_info = resolve_culture(cfg["active_culture"], _RFM_ROOT, auto_scaffold=False)
            culture_active = args.culture_active or c_info["mode"] == "active"
            if c_info["policy_path"]:
                refuse_retired_policy(Path(c_info["policy_path"]))
            if c_info.get("pii_policy_path"):
                pii_policy_path = Path(c_info["pii_policy_path"])
        verdict = evaluate_publish_gate(
            Path(args.build_json),
            Path(args.polish_report) if args.polish_report else None,
            user_approved=bool(args.user_approved),
            culture_active=culture_active,
            allow_deliver_warn_reason=args.allow_deliver_warn_reason,
            pii_policy_path=pii_policy_path,
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0 if verdict["allowed"] else 2


def cmd_pii(args: argparse.Namespace) -> int:
    try:
        company_dir = _active_company_dir(args, auto_scaffold=False)
        if company_dir is None:
            raise ValueError("active_culture is OFF; the PII matrix belongs to a company (use --culture <slug>)")
        path = company_dir / "pii_policy.json"
        if args.pii_cmd == "add":
            result = pii_policy.add_item(path, _pii_changes(args))
        elif args.pii_cmd == "remove":
            result = pii_policy.remove_item(path, args.id)
        elif args.pii_cmd == "check":
            result = _pii_check(args, path)
        else:
            result = {"culture": company_dir.name, **pii_policy.show(path)}
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _pii_check(args: argparse.Namespace, policy_path: Path) -> dict:
    """Return the report of 'pii check'; an internal document allows everything, so its matrix is not read."""
    if args.classification == "internal":
        policy = None
        result = {"not_replaced": [], "warnings": [], "inspected": 0, "not_inspected": [], "result": "not_applied"}
    else:
        policy = {"path": str(policy_path.resolve()), "exists": policy_path.exists()}
        result = pii_scan.check(Path(args.path), pii_policy.load_policy(policy_path), args.classification)
    return {"classification": args.classification, "policy": policy, **result}


def _pii_changes(args: argparse.Namespace) -> dict:
    """Return the item fields that the options of 'pii add' give."""
    keys = ("id", "name", "values", "format", "pattern", "must_hit", "must_pass", "replacement", "reason")
    changes = {key: getattr(args, key) for key in keys if getattr(args, key) is not None}
    cells = {"confidential": args.confidential, "external": args.external}
    matrix = {cell: action for cell, action in cells.items() if action is not None}
    return {**changes, "matrix": matrix} if matrix else changes


def cmd_pii_scan(args: argparse.Namespace) -> int:
    try:
        if args.policy:
            policy_path = Path(args.policy)
        else:
            cfg = load_config(**_cfg_kwargs(args))
            c_info = resolve_culture(cfg["active_culture"], _RFM_ROOT, auto_scaffold=False)
            if c_info["mode"] != "active" or not c_info.get("pii_policy_path"):
                print(
                    json.dumps(
                        {"enabled": False, "clean": True, "reason": "No active culture pii_policy.json"},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            policy_path = Path(c_info["pii_policy_path"])
        policy = pii_middleware.load_policy(policy_path)
        if args.selftest:
            failures = pii_middleware.selftest(policy)
            out = {"selftest_ok": not failures, "rules": len(policy.rules), "failures": failures}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if not failures else 2
        if not args.target:
            raise ValueError("Provide a file or folder target, or pass --selftest")
        result = pii_middleware.scan_artifact_path(
            Path(args.target),
            policy,
            strict_external=bool(args.strict_external),
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc), "fail_closed": True}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["clean"] else 2


def cmd_export_check(args: argparse.Namespace) -> int:
    # Its file locks exist only on POSIX; the other commands must still run on Windows.
    import export_check
    from kami_ko import KamiKoError

    try:
        cfg = load_config(rfm_root=_RFM_ROOT, user_config_path=Path(args.user_config) if args.user_config else None)
        result = export_check.run_export_check(Path(args.round), final=args.final, export_tools=cfg["export_tools"])
    except (OSError, ValueError, KamiKoError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 2


def cmd_build(args: argparse.Namespace) -> int:
    # It needs export_check, which runs only on POSIX.
    import document_rounds
    from kami_ko import KamiKoError

    try:
        company_dir = _active_company_dir(args, auto_scaffold=False)
        if company_dir is None:
            _refuse_form_options(args)
            choice = document_rounds.without_company()
        else:
            choice = document_rounds.choose_form(
                company_dir,
                args.form or "report",
                classification=args.classification or "internal",
                mark_confidential=args.mark_confidential,
                values=_document_values(args.set),
            )
        sources = document_rounds.Sources(Path(args.manuscript), Path(args.original), Path(args.polish_report))
        export_tools = load_config(**_cfg_kwargs(args))["export_tools"]
        result = document_rounds.build_round(Path.cwd(), sources, choice, export_tools)
    except (OSError, ValueError, KamiKoError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 2


def cmd_finalize(args: argparse.Namespace) -> int:
    # It needs export_check, which runs only on POSIX.
    import document_rounds
    from kami_ko import KamiKoError

    try:
        export_tools = load_config(**_cfg_kwargs(args))["export_tools"]
        result = document_rounds.finalize_round(
            Path.cwd(), Path(args.round), args.subject, with_plain=args.with_plain, export_tools=export_tools
        )
    except (OSError, ValueError, KamiKoError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rfm.py", description="report-form-manager CLI (v2)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("config", help="Print merged 2-tier config with provenance")
    _add_common_config_args(p_cfg)
    p_cfg.set_defaults(func=cmd_config)

    p_prep = sub.add_parser("prepare", help="Mask Markdown, run im-not-ai diagnostics, and emit host-LLM polish_brief")
    p_prep.add_argument("--input", required=True)
    p_prep.add_argument("--out-dir", required=True)
    _add_common_config_args(p_prep)
    p_prep.set_defaults(func=cmd_prepare)

    p_pol = sub.add_parser("polish", help="Polish/verify Markdown with structural protection & preservation gates")
    p_pol.add_argument("--input", required=True)
    p_pol.add_argument("--output", required=True)
    p_pol.add_argument("--report", default=None)
    p_pol.add_argument("--diff", default=None)
    p_pol.add_argument("--lexicon", default=None)
    p_pol.add_argument("--candidate-md", default=None)
    p_pol.add_argument("--apply-deterministic-prepass", action="store_true")
    _add_common_config_args(p_pol)
    p_pol.set_defaults(func=cmd_polish)

    p_cult = sub.add_parser("culture", help="Manage multi-company Culture Layer directories")
    cult_sub = p_cult.add_subparsers(dest="culture_cmd", required=True)

    p_c_list = cult_sub.add_parser("list", help="List registered local cultures")
    p_c_list.set_defaults(func=cmd_culture_list)

    p_c_init = cult_sub.add_parser("init", help="Scaffold a new culture/local/<slug>/ directory")
    p_c_init.add_argument("slug")
    p_c_init.set_defaults(func=cmd_culture_init)

    p_lex = sub.add_parser("lexicon", help="Manage Culture Layer domain terminology lexicon")
    lex_sub = p_lex.add_subparsers(dest="lex_cmd", required=True)

    p_lex_add = lex_sub.add_parser("add", help="Add or update a domain term entry")
    p_lex_add.add_argument("--lexicon", default=None)
    p_lex_add.add_argument("--source", action="append", required=True)
    p_lex_add.add_argument("--target", required=True)
    p_lex_add.add_argument("--confidence", choices=["confirmed", "uncertain"], required=True)
    p_lex_add.add_argument("--evidence", required=True)
    p_lex_add.add_argument("--context-rule", default="")
    p_lex_add.add_argument("--id", default=None)
    p_lex_add.add_argument("--added-by", default="user")
    _add_common_config_args(p_lex_add)
    p_lex_add.set_defaults(func=cmd_lexicon_add)

    p_lex_list = lex_sub.add_parser("list", help="List domain lexicon entries")
    p_lex_list.add_argument("--lexicon", default=None)
    _add_common_config_args(p_lex_list)
    p_lex_list.set_defaults(func=cmd_lexicon_list)

    p_forms = sub.add_parser("forms", help="Show the company's forms, their layers and document values")
    forms_sub = p_forms.add_subparsers(dest="forms_cmd", required=True)
    p_forms_list = forms_sub.add_parser("list", help="List every form of the company")
    p_forms_show = forms_sub.add_parser("show", help="Show one form")
    p_forms_show.add_argument("form")
    for p_forms_cmd in (p_forms_list, p_forms_show):
        _add_common_config_args(p_forms_cmd)
        p_forms_cmd.set_defaults(func=cmd_forms)

    p_fs = sub.add_parser("form-spec", help="Validate brand profile Fail-Closed and emit kami-ko --form-spec JSON")
    p_fs.add_argument("--brand", default=None, help="brand_profile.json of a company folder outside culture/local")
    _add_form_args(p_fs)
    p_fs.add_argument("--output", default=None)
    _add_common_config_args(p_fs)
    p_fs.set_defaults(func=cmd_form_spec)

    p_build = sub.add_parser("build", help="Render a new round in temp/rfm-work and check it as a draft")
    p_build.add_argument("manuscript", help="Polished Markdown with facts.json beside it")
    p_build.add_argument("--original", required=True, help="Markdown before polishing")
    p_build.add_argument("--polish-report", required=True, help="Report of 'rfm.py polish'")
    _add_form_args(p_build)
    _add_common_config_args(p_build)
    p_build.set_defaults(func=cmd_build)

    p_fin = sub.add_parser("finalize", help="Check a round for delivery and copy it to a Generation_docs package")
    p_fin.add_argument("round", help="Round folder that 'rfm.py build' printed")
    p_fin.add_argument("--subject", required=True, help="Title in the name of the package")
    p_fin.add_argument("--with-plain", action="store_true", help="Add rfm/plain/, the original rendered by kami-ko alone")
    _add_common_config_args(p_fin)
    p_fin.set_defaults(func=cmd_finalize)

    p_exp = sub.add_parser("export-check", help="Render and check the Office file of one round before delivery")
    p_exp.add_argument("round", help="Folder with report.html, report.pdf, the Office file, facts.json and rfm/form.json")
    p_exp.add_argument("--final", action="store_true", help="Use Word or PowerPoint and require rfm/export_review.json")
    p_exp.add_argument("--user-config", default=None, help="Explicit path to user_config YAML")
    p_exp.set_defaults(func=cmd_export_check)

    p_pub = sub.add_parser("publish-check", help="Evaluate final publication gate (Culture-aware)")
    p_pub.add_argument("--build-json", required=True)
    p_pub.add_argument("--polish-report", default=None)
    p_pub.add_argument("--user-approved", action="store_true")
    p_pub.add_argument("--culture-off", action="store_true")
    p_pub.add_argument("--culture-active", action="store_true")
    p_pub.add_argument(
        "--allow-deliver-warn-reason",
        default=None,
        help="Explicit reason to override unresolved kami-ko deliver quality warnings",
    )
    _add_common_config_args(p_pub)
    p_pub.set_defaults(func=cmd_publish_check)

    p_matrix = sub.add_parser("pii", help="Manage the company's matrix of private items and classifications")
    matrix_sub = p_matrix.add_subparsers(dest="pii_cmd", required=True)
    p_m_show = matrix_sub.add_parser("show", help="Show every item with its action per classification")
    p_m_add = matrix_sub.add_parser("add", help="Register an item, or change the item with the same name")
    p_m_add.add_argument("--name", required=True)
    p_m_add.add_argument("--id", default=None, help="Default: made automatically")
    p_m_add.add_argument("--value", dest="values", action="append", help="Exact phrase; repeat for more spellings")
    p_m_add.add_argument("--format", default=None, help=f"Built-in format: {', '.join(pii_policy.FORMATS)}")
    p_m_add.add_argument("--pattern", default=None, help="Regular expression; needs --must-hit and --must-pass")
    p_m_add.add_argument("--must-hit", action="append", metavar="TEXT", help="Example the pattern must find")
    p_m_add.add_argument("--must-pass", action="append", metavar="TEXT", help="Example the pattern must not find")
    for cell in ("confidential", "external"):
        p_m_add.add_argument(f"--{cell}", choices=pii_policy.ACTIONS, default=None, help="Default: warn")
    p_m_add.add_argument("--replacement", default=None, help=f"Default: {pii_policy.DEFAULT_REPLACEMENT}")
    p_m_add.add_argument("--reason", required=True)
    p_m_remove = matrix_sub.add_parser("remove", help="Remove an item")
    p_m_remove.add_argument("id")
    p_m_check = matrix_sub.add_parser("check", help="Find the private items in a file or folder; changes nothing")
    p_m_check.add_argument("path", help="File, or folder with everything below it")
    p_m_check.add_argument("--classification", choices=CLASSIFICATIONS, required=True)
    for p_matrix_cmd in (p_m_show, p_m_add, p_m_remove, p_m_check):
        _add_common_config_args(p_matrix_cmd)
        p_matrix_cmd.set_defaults(func=cmd_pii)

    p_pii = sub.add_parser("pii-scan", help="Scan Markdown or rendered HTML/PDF/DOCX artifacts against Culture PII policy")
    p_pii.add_argument("target", nargs="?", default=None, help="File (.md/.html/.pdf/.docx) or folder to scan")
    p_pii.add_argument("--policy", default=None, help="Explicit path to pii_policy.json")
    p_pii.add_argument("--strict-external", action="store_true", help="Also fail if internal rfm/ or build.json files exist in folder")
    p_pii.add_argument("--selftest", action="store_true", help="Run must_hit/must_pass self-test on the PII policy")
    _add_common_config_args(p_pii)
    p_pii.set_defaults(func=cmd_pii_scan)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
