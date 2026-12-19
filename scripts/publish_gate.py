"""Final publication gate (e.g., REPORTS_FINAL/) enforcing Culture-aware mandatory conditions."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def evaluate_publish_gate(
    build_json_path: Path,
    polish_report_path: Path | None,
    *,
    user_approved: bool,
    culture_active: bool = True,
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
                "zero_unresolved_aborts": False,
                "user_approved": bool(user_approved),
            },
            "unresolved_aborts": [],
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

    if not user_approved:
        reasons.append("Explicit user review/approval not granted")

    allowed = brand_ok and deliver_ready and zero_aborts and bool(user_approved)
    return {
        "allowed": allowed,
        "culture_mode": "active" if culture_active else "off",
        "reasons": reasons,
        "checks": {
            "brand_applied": brand_applied_val,
            "deliver_ready": deliver_ready,
            "zero_unresolved_aborts": zero_aborts,
            "user_approved": bool(user_approved),
        },
        "unresolved_aborts": unresolved_aborts,
    }
