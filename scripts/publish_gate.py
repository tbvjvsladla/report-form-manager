"""Final publication gate enforcing Culture-aware mandatory conditions. It copies nothing."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pii_middleware


_GATED_DELIVER_WARN_CHECKS = ("visuals_coverage", "table_svg_coverage")
# These forms consist of tables, so they need no pictures.
_TABLE_ONLY_FORMS = ("minutes", "work-summary")


def _collect_deliver_warnings(deliver_obj: Any) -> list[dict[str, str]]:
    if not isinstance(deliver_obj, dict) or not isinstance(deliver_obj.get("checks"), list):
        return []
    warnings: list[dict[str, str]] = []
    for item in deliver_obj["checks"]:
        if (
            isinstance(item, dict)
            and item.get("check") in _GATED_DELIVER_WARN_CHECKS
            and item.get("status") == "WARN"
        ):
            warnings.append(
                {
                    "check": str(item.get("check", "")),
                    "status": "WARN",
                    "detail": str(item.get("detail", "")),
                }
            )
    return warnings


def _not_applicable_checks(build_json_path: Path) -> set[str]:
    """Return the deliver checks that the form of the document, rfm/form.json beside build.json, rules out."""
    form_path = build_json_path.parent / "rfm/form.json"
    if not form_path.is_file():
        return set()
    form = json.loads(form_path.read_text(encoding="utf-8"))
    checks = set()
    if form.get("tables") == "native":
        checks.add("table_svg_coverage")
    if form.get("id") in _TABLE_ONLY_FORMS:
        checks.add("visuals_coverage")
    return checks


def refuse_retired_policy(policy_path: Path) -> None:
    """Refuse a publish_policy.json that still names a copy destination."""
    if "target_dir" in json.loads(policy_path.read_text(encoding="utf-8")):
        raise ValueError(f"{policy_path}: target_dir is no longer supported, RFM does not copy documents; remove the field")


def evaluate_publish_gate(
    build_json_path: Path,
    polish_report_path: Path | None,
    *,
    user_approved: bool,
    culture_active: bool = True,
    allow_deliver_warn_reason: str | None = None,
    pii_policy_path: Path | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []

    if not build_json_path.is_file():
        return {
            "allowed": False,
            "culture_mode": "active" if culture_active else "off",
            "reasons": [f"build.json missing: {build_json_path}"],
            "checks": {
                "brand_applied": False if culture_active else "not_applicable",
                "deliver_ready": False,
                "deliver_warnings_resolved": False,
                "zero_unresolved_aborts": False,
                "pii_clean": False if pii_policy_path else "not_applicable",
                "user_approved": bool(user_approved),
            },
            "deliver_warnings": [],
            "deliver_warnings_not_applicable": [],
            "unresolved_aborts": [],
            "pii_scan": None,
        }

    build = json.loads(build_json_path.read_text(encoding="utf-8"))
    form_spec_obj = build.get("form_spec")
    deliver_obj = build.get("deliver")

    if culture_active:
        brand_applied_val: bool | str = bool(isinstance(form_spec_obj, dict) and form_spec_obj.get("applied") is True)
        brand_ok = bool(brand_applied_val)
        if not brand_ok:
            reasons.append("Company brand form overlay was not applied (build.json form_spec.applied != true)")
    else:
        brand_applied_val = "not_applicable"
        brand_ok = True

    deliver_ready = bool(isinstance(deliver_obj, dict) and deliver_obj.get("ready") is True)
    if not deliver_ready:
        verdict = deliver_obj.get("verdict", "missing deliver") if isinstance(deliver_obj, dict) else "missing deliver"
        reasons.append(f"kami-ko delivery gate not ready (deliver.ready != true: {verdict})")

    not_applicable = _not_applicable_checks(build_json_path)
    found_warnings = _collect_deliver_warnings(deliver_obj)
    deliver_warnings = [item for item in found_warnings if item["check"] not in not_applicable]
    override_reason = (
        allow_deliver_warn_reason.strip()
        if isinstance(allow_deliver_warn_reason, str)
        else ""
    )
    deliver_warnings_ok = len(deliver_warnings) == 0 or bool(override_reason)
    if not deliver_warnings_ok:
        warn_names = ", ".join(item["check"] for item in deliver_warnings)
        reasons.append(
            f"Unresolved kami-ko deliver quality warnings ({warn_names}): "
            "provide visuals/SVG fixes or explicit --allow-deliver-warn-reason"
        )

    unresolved_aborts: list[Any] = []
    if polish_report_path is None:
        reasons.append("polish_report.json missing")
        zero_aborts = False
    elif not polish_report_path.is_file():
        reasons.append(f"polish_report.json not found: {polish_report_path}")
        zero_aborts = False
    else:
        report = json.loads(polish_report_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or not isinstance(report.get("unresolved_aborts"), list):
            reasons.append("polish_report.json missing required list field 'unresolved_aborts'")
            zero_aborts = False
        else:
            unresolved_aborts = list(report["unresolved_aborts"])
            gates_obj = report.get("im_not_ai_gates")
            if isinstance(gates_obj, dict):
                gate_exit = gates_obj.get("exit_code")
                if gate_exit == 3:
                    unresolved_aborts.append({"reason": "im_not_ai_gates_exit_3"})
                elif gate_exit == 2 and not report.get("rollbacks"):
                    unresolved_aborts.append({"reason": "im_not_ai_gates_exit_2"})
            zero_aborts = len(unresolved_aborts) == 0
            if not zero_aborts:
                reasons.append(f"Unresolved polish/terminology ABORT items remain: {len(unresolved_aborts)}")

    pii_scan_result: dict[str, Any] | None = None
    pii_clean_val: bool | str = "not_applicable"
    pii_ok = True
    if culture_active and pii_policy_path is not None and pii_policy_path.is_file():
        policy = pii_middleware.load_policy(pii_policy_path)
        doc_classification: str | None = None
        form_path = build_json_path.parent / "rfm/form.json"
        if form_path.is_file():
            doc_classification = json.loads(form_path.read_text(encoding="utf-8")).get("classification")
        if policy.applies_to_classification(doc_classification):
            pii_scan_result = pii_middleware.scan_artifact_path(build_json_path.parent, policy, strict_external=False)
            pii_ok = bool(pii_scan_result["clean"])
            pii_clean_val = pii_ok
            if not pii_ok:
                reasons.append(
                    f"PII policy violation in rendered artifacts: {pii_scan_result['finding_count']} finding(s)"
                )

    if not user_approved:
        reasons.append("Explicit user review/approval not granted")

    allowed = (
        brand_ok
        and deliver_ready
        and deliver_warnings_ok
        and zero_aborts
        and pii_ok
        and bool(user_approved)
    )
    result: dict[str, Any] = {
        "allowed": allowed,
        "culture_mode": "active" if culture_active else "off",
        "reasons": reasons,
        "checks": {
            "brand_applied": brand_applied_val,
            "deliver_ready": deliver_ready,
            "deliver_warnings_resolved": deliver_warnings_ok,
            "zero_unresolved_aborts": zero_aborts,
            "pii_clean": pii_clean_val,
            "user_approved": bool(user_approved),
        },
        "deliver_warnings": deliver_warnings,
        "deliver_warnings_not_applicable": [item for item in found_warnings if item["check"] in not_applicable],
        "unresolved_aborts": unresolved_aborts,
        "pii_scan": pii_scan_result,
    }
    if override_reason:
        result["deliver_warn_override_reason"] = override_reason
    return result
