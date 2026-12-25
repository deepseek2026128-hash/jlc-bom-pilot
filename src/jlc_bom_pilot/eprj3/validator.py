"""Dual-gate validation for .eprj3 projects (built-in V3 + official lceda-pro format validate)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jlc_bom_pilot.eprj3.archive import resolve_project_dir
from jlc_bom_pilot.eprj3.parser import ParsedProject, parse_eprj3_project, parse_v3_file
from jlc_bom_pilot.models import ValidationCheck, VerificationReport


def validate_v3_structure(project_dir: str | Path) -> ValidationCheck:
    """Validate LF endings, DOCHEAD presence, JSON structure, and ATTR parent references."""
    root = resolve_project_dir(project_dir)
    errors: list[str] = []
    warnings: list[str] = []
    checked_files: list[str] = []

    esch_files = sorted(
        p
        for p in root.rglob("*.esch2")
        if p.is_file() and ".jlc_bom_pilot_backup" not in p.parts
    )
    if not esch_files:
        return ValidationCheck(
            name="v3_structure",
            passed=False,
            errors=[f"No .esch2 schematic files found under {root}"],
        )

    for fpath in esch_files:
        checked_files.append(str(fpath))
        raw_bytes = fpath.read_bytes()
        if b"\r\n" in raw_bytes:
            errors.append(f"{fpath.name}: contains CRLF; EasyEDA Pro V3 requires LF line endings")

        try:
            docs = parse_v3_file(fpath)
        except Exception as exc:
            errors.append(f"{fpath.name}: parse error: {exc}")
            continue

        if not docs:
            errors.append(f"{fpath.name}: missing DOCHEAD block")
            continue

        for doc in docs:
            valid_hosts = {
                r.rec_id
                for r in doc.records.values()
                if not r.deleted and r.rec_id is not None and r.rec_type in {"COMPONENT", "WIRE", "BUS", "PIN", "PART"}
            }
            for rec in doc.records.values():
                if rec.deleted:
                    continue
                if rec.rec_type == "ATTR" and isinstance(rec.payload, dict):
                    if not rec.payload.get("key"):
                        errors.append(f"{fpath.name}: ATTR {rec.rec_id} has empty key")
                    parent_id = str(rec.payload.get("parentId", ""))
                    if parent_id not in ("", "$$root") and parent_id not in valid_hosts:
                        errors.append(f"{fpath.name}: ATTR {rec.rec_id} references missing parentId '{parent_id}'")

    return ValidationCheck(
        name="v3_structure",
        passed=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        details={"checked_files": checked_files},
    )


def validate_engineering_conservation(
    before: ParsedProject,
    after: ParsedProject,
) -> ValidationCheck:
    """Verify 100% conservation of Unique IDs, designators, coordinates, wires, and nets."""
    sig_before = before.snapshot_signature()
    sig_after = after.snapshot_signature()
    errors: list[str] = []

    if sig_before["component_count"] != sig_after["component_count"]:
        errors.append(
            f"Component count changed: {sig_before['component_count']} -> {sig_after['component_count']}"
        )

    if sig_before["wire_count"] != sig_after["wire_count"]:
        errors.append(f"Wire count changed: {sig_before['wire_count']} -> {sig_after['wire_count']}")

    if sig_before["nets"] != sig_after["nets"]:
        errors.append(f"Netlist changed: {sig_before['nets']} -> {sig_after['nets']}")

    b_comps = sig_before["components"]
    a_comps = sig_after["components"]
    if set(b_comps.keys()) != set(a_comps.keys()):
        missing = sorted(set(b_comps.keys()) - set(a_comps.keys()))
        added = sorted(set(a_comps.keys()) - set(b_comps.keys()))
        errors.append(f"Unique ID set drifted! missing={missing}, added={added}")
    else:
        for uid, b_info in b_comps.items():
            a_info = a_comps[uid]
            if b_info != a_info:
                errors.append(f"Component {uid} ({b_info['designator']}) identity/geometry/nets changed: {b_info} -> {a_info}")

    return ValidationCheck(
        name="engineering_conservation",
        passed=len(errors) == 0,
        errors=errors,
        details={
            "components_conserved": len(a_comps),
            "nets_conserved": len(sig_after["nets"]),
            "wires_conserved": sig_after["wire_count"],
        },
    )


def verify_project_after_patch(
    project_dir: str | Path,
    before_project: ParsedProject | None = None,
    eda_client: Any = None,
) -> VerificationReport:
    """Run all verification gates (V3 structure + conservation + optional lceda-pro format validate)."""
    root = resolve_project_dir(project_dir)
    checks: list[ValidationCheck] = []

    # Gate 1: Built-in V3 structural validation
    checks.append(validate_v3_structure(root))

    # Gate 2: Engineering conservation (Unique ID, Designator, coords, nets)
    if before_project is not None:
        after_project = parse_eprj3_project(root)
        checks.append(validate_engineering_conservation(before_project, after_project))

    # Gate 3: Official lceda-pro format validate (when available)
    if eda_client is not None and eda_client.is_available():
        esch_files = sorted(
            p
            for p in root.rglob("*.esch2")
            if p.is_file() and ".jlc_bom_pilot_backup" not in p.parts
        )
        fmt_errors: list[str] = []
        fmt_warnings: list[str] = []
        validated_files: list[str] = []
        for fpath in esch_files:
            res = eda_client.format_validate(fpath)
            validated_files.append(str(fpath))
            if not res.get("ok"):
                err_obj = res.get("error", {})
                # Distinguish sandbox FS_ERROR vs actual format defects
                if err_obj.get("code") == "FS_ERROR":
                    fmt_warnings.append(
                        f"lceda-pro CLI unavailable in restricted sandbox ({err_obj.get('message', '')}); "
                        "falling back to built-in V3 validator"
                    )
                else:
                    fmt_errors.append(f"{fpath.name}: {res}")
            else:
                val = res.get("value", {})
                problems = val.get("problems", []) if isinstance(val, dict) else []
                for prob in problems:
                    sev = str(prob.get("severity", "ERROR")).upper()
                    msg = f"{fpath.name}:L{prob.get('line', '?')} [{prob.get('field', '')}] {prob.get('message', '')}"
                    if sev == "ERROR":
                        fmt_errors.append(msg)
                    elif sev == "WARNING":
                        fmt_warnings.append(msg)
        checks.append(
            ValidationCheck(
                name="lceda_pro_format_validate",
                passed=len(fmt_errors) == 0,
                errors=fmt_errors,
                warnings=fmt_warnings,
                details={"validated_files": validated_files},
            )
        )

    all_passed = all(c.passed for c in checks)
    return VerificationReport(passed=all_passed, checks=checks)
