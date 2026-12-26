"""Safe incremental append-log patcher for EasyEDA Pro `.eprj3` and `.epro2` (`.epru`) projects.

Preserves:
- Component `Unique ID`, `primitive_id`, `(x, y, rotation)`, `partId`, and all wires/nets.
- V3 eventual consistency by appending updated `ATTR` / `COMPONENT` records with strictly
  increasing `ticket` numbers and LF (`|\n`) line endings.
- Atomic backup snapshots and byte-for-byte rollback on any validation failure.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eprj3.archive import resolve_project_dir
from jlc_bom_pilot.eprj3.parser import ParsedDocument, ParsedProject, parse_eprj3_project
from jlc_bom_pilot.models import CatalogPart, ReplacementProposal


def _gen_attr_id(parent_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{parent_id}:{key}".encode("utf-8")).hexdigest()
    return digest[:16]


def _format_v3_line(outer: dict[str, Any], payload: dict[str, Any]) -> str:
    return (
        json.dumps(outer, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def create_backup(project_dir: str | Path) -> Path:
    """Create a complete snapshot of project V3 files before patching."""
    root = resolve_project_dir(project_dir)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    backup_root = root / ".jlc_bom_pilot_backup" / ts
    backup_root.mkdir(parents=True, exist_ok=True)

    for src in root.rglob("*"):
        if not src.is_file():
            continue
        if ".jlc_bom_pilot_backup" in src.parts:
            continue
        rel = src.relative_to(root)
        dst = backup_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    return backup_root


def resolve_backup_snapshot(project_dir: str | Path, backup_id: str | None = None) -> Path:
    """Safely resolve a backup snapshot directory under `.jlc_bom_pilot_backup` with path traversal guard."""
    root = resolve_project_dir(project_dir)
    backup_root = (root / ".jlc_bom_pilot_backup").resolve()
    if not backup_root.exists():
        raise FileNotFoundError(f"No backups found under {backup_root}")
    snaps = sorted([p for p in backup_root.iterdir() if p.is_dir()], reverse=True)
    if not snaps:
        raise FileNotFoundError(f"Backup directory is empty: {backup_root}")
    if not backup_id:
        return snaps[0]
    bid = str(backup_id).strip()
    if not bid or "/" in bid or "\\" in bid or bid in {".", ".."} or ".." in bid:
        raise ValueError(f"Invalid backup_id '{backup_id}': must be a single snapshot folder name")
    target = (backup_root / bid).resolve()
    if target.parent != backup_root:
        raise ValueError(f"Unsafe backup_id path traversal rejected: '{backup_id}'")
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Backup '{bid}' not found under {backup_root}")
    return target


def rollback_backup(project_dir: str | Path, backup_dir: str | Path) -> list[str]:
    """Restore all backed-up files byte-for-byte."""
    root = resolve_project_dir(project_dir)
    backup = Path(backup_dir).resolve()
    restored: list[str] = []
    if not backup.exists():
        return restored
    for src in backup.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(backup)
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored.append(str(rel))
    return restored


def _build_updated_attrs(target: CatalogPart, existing_attr_keys: set[str] | None = None) -> dict[str, str]:
    updates: dict[str, str] = {
        "Supplier": "LCSC",
        "Supplier Part": target.lcsc_part,
        "Manufacturer Part": target.manufacturer_part or target.display_title,
        "JLCPCB Part Class": target.jlc_part_class,
        "LCSC Part Name": target.raw_attributes.get("LCSC Part Name") or target.display_title,
        "Supplier Footprint": target.package or target.footprint_name,
    }
    # Always overwrite Manufacturer (using '-' when unknown) so a replaced part never
    # inherits a stale brand name from the original DEVICE META.
    if target.manufacturer:
        updates["Manufacturer"] = target.manufacturer
    elif existing_attr_keys and "Manufacturer" in existing_attr_keys:
        updates["Manufacturer"] = "-"
    if target.description:
        updates["Description"] = target.description
    if target.datasheet:
        updates["Datasheet"] = target.datasheet
    if target.value:
        updates["Value"] = target.value
    if target.tolerance:
        updates["Tolerance"] = target.tolerance
    if target.voltage_rating:
        if target.category in {"capacitor", "diode", "mosfet"} or (
            existing_attr_keys and "Voltage Rating" in existing_attr_keys
        ):
            updates["Voltage Rating"] = target.voltage_rating
        else:
            updates["Voltage-Supply(Max)"] = target.voltage_rating
    if target.power_rating:
        updates["Power(Watts)"] = target.power_rating
    if target.dielectric:
        updates["Temperature Coefficient"] = target.dielectric
    if target.output_voltage:
        updates["Output Voltage"] = target.output_voltage
    if target.output_current:
        updates["Output Current"] = target.output_current
    if target.dropout_voltage:
        updates["Voltage Dropout"] = target.dropout_voltage
    if target.input_voltage_max:
        updates["Voltage - Supply"] = target.input_voltage_max
    return {k: str(v) for k, v in updates.items() if v is not None and (str(v) != "" or k == "Manufacturer")}


def _default_attr_payload(parent_id: str, key: str, value: str, x: float, y: float) -> dict[str, Any]:
    return {
        "zIndex": 0,
        "yAxisDirection": "up",
        "parentId": parent_id,
        "key": key,
        "value": value,
        "keyVisible": False,
        "valueVisible": False,
        "x": None,
        "y": None,
        "rotation": 0,
        "color": None,
        "fillColor": None,
        "fontFamily": None,
        "fontSize": None,
        "underline": None,
        "italic": None,
        "fontWeight": None,
        "align": "LEFT_BOTTOM",
    }


def apply_proposals_to_eprj3(
    project_dir: str | Path,
    proposals: list[ReplacementProposal],
    parsed: ParsedProject | None = None,
) -> tuple[Path | None, list[str]]:
    """Apply approved safe replacement proposals incrementally to `.esch2` / `.epru` files.

    Returns `(backup_dir, modified_files)`. Avoids creating redundant backup snapshots when
    no actionable replacements exist.
    """
    root = resolve_project_dir(project_dir)
    project = parsed or parse_eprj3_project(root)

    actionable = [
        p
        for p in proposals
        if p.action in {"replace", "consolidate"} and p.target_part is not None and p.safety.passed
    ]
    if not actionable:
        return None, []

    backup_dir = create_backup(root)

    # Map (doc_uuid, primitive_id) -> component & proposal so multi-sheet schematics never collide
    comp_by_key: dict[tuple[str, str], Any] = {(c.doc_uuid, c.primitive_id): c for c in project.components}
    by_key: dict[tuple[str, str], ReplacementProposal] = {}
    for p in actionable:
        if p.doc_uuid and (p.doc_uuid, p.primitive_id) in comp_by_key:
            by_key[(p.doc_uuid, p.primitive_id)] = p
            continue
        matched = [k for k, c in comp_by_key.items() if c.primitive_id == p.primitive_id and c.designator == p.designator]
        if matched:
            for k in matched:
                by_key[k] = p
        else:
            for k, c in comp_by_key.items():
                if c.primitive_id == p.primitive_id:
                    by_key[k] = p

    # Group documents by file path so multi-doc files (including .epru) preserve exact doc boundaries
    docs_by_file: dict[str, list[ParsedDocument]] = {}
    for doc in project.documents:
        docs_by_file.setdefault(doc.file_path, []).append(doc)

    modified_files: list[str] = []

    for fpath_str, docs in docs_by_file.items():
        file_changed = False
        new_lines_out: list[str] = []

        for doc in docs:
            doc_lines = list(doc.raw_lines)
            if not doc.deleted and doc.doc_type == "SCH_PAGE":
                next_ticket = doc.max_ticket + 1
                appended: list[str] = []

                for (doc_uuid, prim_id), prop in by_key.items():
                    if doc_uuid != doc.doc_uuid:
                        continue
                    comp_rec = doc.records.get(("COMPONENT", prim_id))
                    if comp_rec is None or comp_rec.deleted or not isinstance(comp_rec.payload, dict):
                        continue
                    comp_obj = comp_by_key.get((doc_uuid, prim_id))
                    if comp_obj is None or prop.target_part is None:
                        continue

                    target = prop.target_part
                    updates = _build_updated_attrs(target, existing_attr_keys=set(comp_obj.raw_attrs.keys()))

                    # Append updated ATTR lines preserving style if ATTR already existed
                    for k, new_val in updates.items():
                        existing_attr_id = comp_obj.attr_record_ids.get(k)
                        if existing_attr_id and ("ATTR", existing_attr_id) in doc.records:
                            prev = doc.records[("ATTR", existing_attr_id)]
                            payload = (
                                dict(prev.payload)
                                if isinstance(prev.payload, dict)
                                else _default_attr_payload(prim_id, k, new_val, comp_obj.x, comp_obj.y)
                            )
                            payload["value"] = new_val
                            attr_id = existing_attr_id
                        else:
                            attr_id = _gen_attr_id(prim_id, k)
                            payload = _default_attr_payload(prim_id, k, new_val, comp_obj.x, comp_obj.y)

                        outer = {"type": "ATTR", "id": attr_id, "ticket": next_ticket}
                        appended.append(_format_v3_line(outer, payload))
                        next_ticket += 1

                    # Update COMPONENT DeviceName display name ONLY if a valid DeviceName dict already existed
                    comp_payload = dict(comp_rec.payload)
                    raw_wa = comp_payload.get("attrs")
                    wire_attrs = dict(raw_wa) if isinstance(raw_wa, dict) else {}
                    raw_dn = wire_attrs.get("DeviceName")
                    if isinstance(raw_dn, str) and raw_dn.strip():
                        try:
                            dn = json.loads(raw_dn)
                        except json.JSONDecodeError:
                            dn = None
                        if isinstance(dn, dict) and dn:
                            dn["name"] = target.display_title or target.manufacturer_part
                            wire_attrs["DeviceName"] = json.dumps(dn, ensure_ascii=False, separators=(",", ":"))
                            comp_payload["attrs"] = wire_attrs
                            appended.append(
                                _format_v3_line(
                                    {"type": "COMPONENT", "id": prim_id, "ticket": next_ticket},
                                    comp_payload,
                                )
                            )
                            next_ticket += 1

                if appended:
                    # Ensure the last pre-existing line in this doc ends with `|` before appending
                    if doc_lines and not doc_lines[-1].rstrip("\r\n").endswith("|"):
                        doc_lines[-1] = doc_lines[-1].rstrip("\r\n") + "|"
                    doc_lines.extend(appended)
                    file_changed = True

            new_lines_out.extend(doc_lines)

        if file_changed:
            # EasyEDA Pro V3 strictly requires LF line endings
            Path(fpath_str).write_bytes(("\n".join(new_lines_out) + "\n").encode("utf-8"))
            modified_files.append(fpath_str)

    return backup_dir, modified_files
