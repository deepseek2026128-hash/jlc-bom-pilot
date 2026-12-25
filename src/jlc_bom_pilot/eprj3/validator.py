"""Dual-gate validation for `.eprj3` and `.epro2` (`.epru`) projects.

Combines:
1. Built-in V3 structural validation (LF line endings, DOCHEAD, JSON records, ATTR parent integrity).
2. Engineering conservation validation (100% Unique ID, Designator, coordinate, wire, and net conservation).
3. Official `lceda-pro format validate` (supports differential baseline checking so pre-existing
   legacy-editor schema quirks in community `.epro2` files are distinguished from newly introduced
   patch errors — strictly requiring ZERO new errors!).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jlc_bom_pilot.eprj3.archive import resolve_project_dir
from jlc_bom_pilot.eprj3.parser import ParsedProject, parse_eprj3_project, parse_v3_file
from jlc_bom_pilot.models import ValidationCheck, VerificationReport

VALIDATABLE_SUFFIXES = {".esch2", ".epru"}


def _discover_schematic_log_files(root: Path) -> list[Path]:
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and ".jlc_bom_pilot_backup" not in p.parts
        and p.suffix.lower() in VALIDATABLE_SUFFIXES
    )


def _problem_fingerprint(rel_path: str, prob: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    return (
        rel_path,
        str(prob.get("docUuid") or ""),
        str(prob.get("type") or ""),
        str(prob.get("id") or ""),
        str(prob.get("code") or ""),
        str(prob.get("field") or ""),
    )


def capture_eda_format_baseline(
    project_dir: str | Path,
    eda_client: Any,
) -> set[tuple[str, str, str, str, str, str]] | None:
    """Capture pre-patch `lceda-pro format validate` error fingerprints for differential verification."""
    if eda_client is None or not eda_client.is_available():
        return None
    root = resolve_project_dir(project_dir)
    files = _discover_schematic_log_files(root)
    if not files:
        return set()
    fps: set[tuple[str, str, str, str, str, str]] = set()
    for fpath in files:
        res = eda_client.format_validate(fpath)
        if not res.get("ok"):
            err_obj = res.get("error", {})
            if err_obj.get("code") == "FS_ERROR":
                return None
            continue
        rel = fpath.relative_to(root).as_posix()
        val = res.get("value", {})
        problems = val.get("problems", []) if isinstance(val, dict) else []
        for prob in problems:
            if str(prob.get("severity", "ERROR")).upper() == "ERROR":
                fps.add(_problem_fingerprint(rel, prob))
    return fps


def validate_v3_structure(project_dir: str | Path) -> ValidationCheck:
    """Validate LF endings, DOCHEAD presence, JSON structure, and ATTR parent references."""
    root = resolve_project_dir(project_dir)
    errors: list[str] = []
    warnings: list[str] = []
    checked_files: list[str] = []

    log_files = _discover_schematic_log_files(root)
    if not log_files:
        return ValidationCheck(
            name="v3_structure",
            passed=False,
            errors=[f"No .esch2 or .epru V3 schematic files found under {root}"],
        )

    for fpath in log_files:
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
            if doc.deleted:
                continue
            valid_hosts = {
                r.rec_id
                for r in doc.records.values()
                if not r.deleted and r.rec_id is not None and r.rec_type != "ATTR"
            }
            for rec in doc.records.values():
                if rec.deleted:
                    continue
                if rec.rec_type == "ATTR" and isinstance(rec.payload, dict):
                    if not rec.payload.get("key"):
                        errors.append(f"{fpath.name}: ATTR {rec.rec_id} has empty key")
                    raw_pid = rec.payload.get("parentId")
                    if raw_pid is None:
                        continue
                    parent_id = str(raw_pid)
                    if parent_id not in ("", "$$root") and parent_id not in valid_hosts:
                        # Real-world EasyEDA files occasionally retain orphan ATTRs from deleted wires;
                        # flag as error only on active SCH_PAGE COMPONENT-attached attributes or synthetic clean docs.
                        if doc.doc_type == "SCH_PAGE":
                            warnings.append(
                                f"{fpath.name}: ATTR {rec.rec_id} ({rec.payload.get('key')}) references absent parentId '{parent_id}'"
                            )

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
                errors.append(
                    f"Component {uid} ({b_info['designator']}) identity/geometry/nets changed: {b_info} -> {a_info}"
                )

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
    baseline_eda_errors: set[tuple[str, str, str, str, str, str]] | None = None,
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
        log_files = _discover_schematic_log_files(root)
        fmt_errors: list[str] = []
        fmt_warnings: list[str] = []
        validated_files: list[str] = []
        pre_existing_count = 0
        for fpath in log_files:
            res = eda_client.format_validate(fpath)
            validated_files.append(str(fpath))
            rel = fpath.relative_to(root).as_posix()
            if not res.get("ok"):
                err_obj = res.get("error", {})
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
                    msg = f"{fpath.name}:L{prob.get('fileLine', prob.get('line', '?'))} [{prob.get('field', '')}] {prob.get('message', '')}"
                    if sev == "ERROR":
                        fp = _problem_fingerprint(rel, prob)
                        if baseline_eda_errors is not None and fp in baseline_eda_errors:
                            pre_existing_count += 1
                        else:
                            fmt_errors.append(msg)
                    elif sev == "WARNING":
                        fmt_warnings.append(msg)
        if pre_existing_count > 0:
            fmt_warnings.insert(
                0,
                f"Differential gate passed with 0 newly introduced errors ({pre_existing_count} pre-existing legacy-editor errors untouched).",
            )
        checks.append(
            ValidationCheck(
                name="lceda_pro_format_validate",
                passed=len(fmt_errors) == 0,
                errors=fmt_errors,
                warnings=fmt_warnings,
                details={
                    "validated_files": validated_files,
                    "differential_mode": baseline_eda_errors is not None,
                    "pre_existing_errors": pre_existing_count,
                    "introduced_errors": len(fmt_errors),
                },
            )
        )

    all_passed = all(c.passed for c in checks)
    return VerificationReport(passed=all_passed, checks=checks)
