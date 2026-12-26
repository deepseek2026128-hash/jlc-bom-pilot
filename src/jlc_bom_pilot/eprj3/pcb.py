"""Deterministic EasyEDA Pro V3 PCB parser, SCH↔PCB cross-audit, and JLCPCB CPL CSV exporter.

Supports both unpacked `.eprj3` folders (`pcb/*.epcb2`) and real `.epro2` unified V3 archives
(`*.epru`), including multi-board projects with multiple `BOARD` / `SCH` / `PCB` pairs.
"""

from __future__ import annotations

import csv
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eprj3.parser import (
    ParsedDocument,
    ParsedProject,
    _extract_attr_str,
    _parse_json_maybe,
    _safe_float,
    parse_eprj3_project,
    parse_v3_file,
)
from jlc_bom_pilot.models import BomComponent
from jlc_bom_pilot.supply_chain.electrical_rules import normalize_package

V3_PCB_SCAN_SUFFIXES = {".epcb2", ".epru", ".efoo", ".edev", ".elib", ".esch2", ".ecfg"}
MIL_TO_MM = 0.0254

_MECHANICAL_DESIGNATOR_RE = re.compile(
    r"^(?:H|MH|HOLE|FID|FIDUCIAL|MARK|TP|TESTPOINT|SCREW|STANDOFF|M\d+HOLE|MECH)\d*$",
    re.IGNORECASE,
)

# Concrete standard package families where schematic vs PCB discrepancy is a real layout bug
_CONCRETE_PACKAGE_RE = re.compile(
    r"^(?:01005|0201|0402|0603|0805|1206|1210|1812|2010|2512|"
    r"SOT-\d+[A-Z0-9-]*|SOD-\d+[A-Z0-9-]*|SMA|SMB|SMC|DO-\d+|"
    r"SOP-\d+|SOIC-\d+|SSOP-\d+|TSSOP-\d+|MSOP-\d+|"
    r"QFN-\d+|DFN-\d+|WSON-\d+|LQFP-\d+|TQFP-\d+|BGA-\d+|"
    r"TO-\d+[A-Z0-9-]*|DIP-\d+|SC-\d+[A-Z0-9-]*)$",
    re.IGNORECASE,
)


@dataclass
class PcbPlacement:
    """A physical component placed on an EasyEDA Pro V3 PCB document."""

    board_uuid: str
    board_title: str
    pcb_doc_uuid: str
    pcb_title: str
    primitive_id: str
    unique_id: str
    designator: str
    footprint_uuid: str
    footprint_name: str
    normalized_package: str
    device_uuid: str = ""
    value: str = ""
    lcsc_part: str = ""
    x_mil: float = 0.0
    y_mil: float = 0.0
    x_mm: float = 0.0
    y_mm: float = 0.0
    layer: str = "Top"
    rotation: float = 0.0
    is_mechanical: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedPcbProject:
    """All PCB documents and placements parsed from a `.eprj3` or `.epro2` workspace."""

    project_dir: str
    boards: dict[str, str] = field(default_factory=dict)  # board_uuid -> title
    pcb_docs: list[dict[str, Any]] = field(default_factory=list)
    sch_page_to_board: dict[str, str] = field(default_factory=dict)  # sch_page_uuid -> board_uuid
    placements: list[PcbPlacement] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_dir": self.project_dir,
            "boards": self.boards,
            "pcb_docs": self.pcb_docs,
            "placement_count": len(self.placements),
            "placements": [p.to_dict() for p in self.placements],
        }


@dataclass
class PcbCrossCheckReport:
    """Deterministic SCH ↔ PCB consistency audit report."""

    project_dir: str
    project_name: str
    pcb_count: int
    boards: list[dict[str, Any]]
    schematic_bom_count: int
    pcb_placement_count: int
    pcb_mechanical_count: int
    matched_count: int
    sync_passed: bool
    missing_on_pcb: list[dict[str, Any]] = field(default_factory=list)
    orphan_on_pcb: list[dict[str, Any]] = field(default_factory=list)
    designator_mismatches: list[dict[str, Any]] = field(default_factory=list)
    footprint_mismatches: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_angle_deg(raw_angle: Any) -> float:
    deg = _safe_float(raw_angle, 0.0) % 360.0
    if abs(deg) < 1e-9 or abs(deg - 360.0) < 1e-9:
        return 0.0
    return round(deg, 3)


def _format_angle(deg: float) -> str:
    if abs(deg - round(deg)) < 1e-6:
        return str(int(round(deg)) % 360)
    return f"{deg:.2f}".rstrip("0").rstrip(".")


def _is_mechanical_placement(designator: str, merged_attrs: dict[str, str], wire_attrs: dict[str, Any]) -> bool:
    des = (designator or "").strip()
    if not des or des.startswith("#"):
        return True
    if _MECHANICAL_DESIGNATOR_RE.match(des):
        return True
    if str(wire_attrs.get("Check", "")).strip().lower() == "false":
        return True
    if _extract_attr_str(merged_attrs, "Add into BOM").lower() in {"no", "false", "0"}:
        return True
    return False


def _base_designator(designator: str) -> str:
    """Normalize multi-part schematic designators like `U3.1` or `U3A` -> `U3`."""
    d = (designator or "").strip()
    if "." in d:
        return d.split(".", 1)[0].strip()
    return d


def _is_concrete_package(pkg: str) -> bool:
    return bool(pkg and _CONCRETE_PACKAGE_RE.match(pkg.strip()))


def parse_pcb_project(project_dir: str | Path) -> ParsedPcbProject:
    """Parse all active V3 `PCB` documents, board links, and component placements."""
    root = Path(project_dir).resolve()
    if root.is_file() and root.suffix.lower() == ".eprj3":
        root = root.parent
    if not root.exists():
        raise FileNotFoundError(f"Project directory not found: {root}")

    candidate_files = sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and ".jlc_bom_pilot_backup" not in p.parts
        and p.suffix.lower() in V3_PCB_SCAN_SUFFIXES
    )

    docs: list[ParsedDocument] = []
    for fpath in candidate_files:
        try:
            docs.extend(parse_v3_file(fpath))
        except ValueError:
            continue

    boards: dict[str, str] = {}
    sch_to_board: dict[str, str] = {}
    sch_page_to_board: dict[str, str] = {}
    footprints: dict[str, str] = {}
    devices: dict[str, dict[str, Any]] = {}

    # Pass 1: index BOARD, SCH, FOOTPRINT, DEVICE metadata
    for doc in docs:
        if doc.deleted:
            continue
        meta_rec = doc.records.get(("META", "META"))
        meta = meta_rec.payload if (meta_rec and not meta_rec.deleted and isinstance(meta_rec.payload, dict)) else {}
        if doc.doc_type == "BOARD":
            boards[doc.doc_uuid] = str(meta.get("title") or doc.doc_uuid)
        elif doc.doc_type == "SCH":
            b_uuid = str(meta.get("board") or "")
            if b_uuid:
                sch_to_board[doc.doc_uuid] = b_uuid
        elif doc.doc_type == "FOOTPRINT":
            title = str(meta.get("title") or "").strip()
            if title:
                footprints[doc.doc_uuid] = title
        elif doc.doc_type == "DEVICE":
            devices[doc.doc_uuid] = meta

    # Pass 1b: link SCH_PAGE -> SCH -> BOARD
    for doc in docs:
        if doc.deleted or doc.doc_type != "SCH_PAGE":
            continue
        meta_rec = doc.records.get(("META", "META"))
        meta = meta_rec.payload if (meta_rec and not meta_rec.deleted and isinstance(meta_rec.payload, dict)) else {}
        parent_sch = str(meta.get("schematic") or meta.get("parent") or "")
        board_uuid = sch_to_board.get(parent_sch, "") or str(meta.get("board") or "")
        if board_uuid:
            sch_page_to_board[doc.doc_uuid] = board_uuid

    result = ParsedPcbProject(
        project_dir=str(root),
        boards=boards,
        sch_page_to_board=sch_page_to_board,
    )

    # Pass 2: parse active PCB documents
    for doc in docs:
        if doc.deleted or doc.doc_type != "PCB":
            continue

        active_records = [r for r in doc.records.values() if not r.deleted]
        meta_rec = doc.records.get(("META", "META"))
        meta = meta_rec.payload if (meta_rec and not meta_rec.deleted and isinstance(meta_rec.payload, dict)) else {}
        pcb_title = str(meta.get("title") or doc.doc_uuid)
        board_uuid = str(meta.get("board") or "")
        board_title = boards.get(board_uuid, pcb_title)

        # Canvas origin (in mil)
        origin_x = 0.0
        origin_y = 0.0
        canvas_rec = doc.records.get(("CANVAS", "CANVAS"))
        if canvas_rec and not canvas_rec.deleted and isinstance(canvas_rec.payload, dict):
            origin_x = _safe_float(canvas_rec.payload.get("originX"), 0.0)
            origin_y = _safe_float(canvas_rec.payload.get("originY"), 0.0)

        # Dynamic layerId -> Top/Bottom map
        layer_map: dict[int, str] = {1: "Top", 2: "Bottom"}
        for rec in active_records:
            if rec.rec_type == "LAYER" and isinstance(rec.payload, dict):
                lid = rec.payload.get("layerId")
                ltype = str(rec.payload.get("layerType") or "").upper()
                if lid is None and rec.rec_id:
                    # Handle key like '["LAYER",1]'
                    m_lid = re.search(r"(\d+)\s*\]$", rec.rec_id)
                    if m_lid:
                        lid = int(m_lid.group(1))
                try:
                    lid_int = int(lid) if lid is not None else None
                except (TypeError, ValueError):
                    lid_int = None
                if lid_int is not None:
                    if ltype == "TOP":
                        layer_map[lid_int] = "Top"
                    elif ltype == "BOTTOM":
                        layer_map[lid_int] = "Bottom"

        # Group child ATTR records by parentId
        attrs_by_parent: dict[str, dict[str, str]] = {}
        for rec in active_records:
            if rec.rec_type == "ATTR" and isinstance(rec.payload, dict):
                pid = rec.payload.get("parentId")
                key = rec.payload.get("key")
                val = rec.payload.get("value")
                if pid and key and val is not None:
                    attrs_by_parent.setdefault(str(pid), {})[str(key)] = str(val)

        pcb_comp_count = 0
        for rec in active_records:
            if rec.rec_type != "COMPONENT" or not isinstance(rec.payload, dict) or not rec.rec_id:
                continue
            comp_attrs = attrs_by_parent.get(rec.rec_id, {})
            wire_attrs = rec.payload.get("attrs") if isinstance(rec.payload.get("attrs"), dict) else {}
            device_uuid = comp_attrs.get("Device", "")
            dev_meta = devices.get(device_uuid, {})
            raw_dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta, dict) else {}
            dev_attrs = raw_dev_attrs if isinstance(raw_dev_attrs, dict) else {}

            merged: dict[str, str] = {}
            for k, v in dev_attrs.items():
                if v is not None and str(v) != "":
                    merged[str(k)] = str(v)
            for k, v in wire_attrs.items():
                if v is not None and str(v) != "":
                    merged[str(k)] = str(v)
            for k, v in comp_attrs.items():
                if v != "":
                    merged[k] = v

            designator = _extract_attr_str(merged, "Designator")
            unique_id = _extract_attr_str(merged, "Unique ID") or rec.rec_id
            fp_uuid = comp_attrs.get("Footprint", "")
            fp_obj = _parse_json_maybe(wire_attrs.get("FootprintName"))
            fp_name = (
                footprints.get(fp_uuid)
                or str(fp_obj.get("name") or "")
                or _extract_attr_str(merged, "Supplier Footprint", "Package", "FootprintName")
            )
            norm_pkg = normalize_package(fp_name)
            lcsc = _extract_attr_str(merged, "Supplier Part", "LCSC Part", "JLCPCB Part #").upper()
            val = _extract_attr_str(merged, "Value", "Resistance", "Capacitance", "Manufacturer Part")

            x_mil = round(_safe_float(rec.payload.get("x"), 0.0) - origin_x, 4)
            y_mil = round(_safe_float(rec.payload.get("y"), 0.0) - origin_y, 4)
            x_mm = round(x_mil * MIL_TO_MM, 4)
            y_mm = round(y_mil * MIL_TO_MM, 4)

            raw_lid = rec.payload.get("layerId", 1)
            try:
                lid_int = int(raw_lid)
            except (TypeError, ValueError):
                lid_int = 1
            layer = layer_map.get(lid_int, "Top" if lid_int == 1 else ("Bottom" if lid_int == 2 else f"Layer{lid_int}"))
            rotation = _normalize_angle_deg(rec.payload.get("angle", rec.payload.get("rotation", 0.0)))
            is_mech = _is_mechanical_placement(designator, merged, wire_attrs)

            result.placements.append(
                PcbPlacement(
                    board_uuid=board_uuid,
                    board_title=board_title,
                    pcb_doc_uuid=doc.doc_uuid,
                    pcb_title=pcb_title,
                    primitive_id=rec.rec_id,
                    unique_id=unique_id,
                    designator=designator,
                    footprint_uuid=fp_uuid,
                    footprint_name=fp_name,
                    normalized_package=norm_pkg,
                    device_uuid=device_uuid,
                    value=val,
                    lcsc_part=lcsc,
                    x_mil=x_mil,
                    y_mil=y_mil,
                    x_mm=x_mm,
                    y_mm=y_mm,
                    layer=layer,
                    rotation=rotation,
                    is_mechanical=is_mech,
                )
            )
            pcb_comp_count += 1

        result.pcb_docs.append(
            {
                "pcb_doc_uuid": doc.doc_uuid,
                "pcb_title": pcb_title,
                "board_uuid": board_uuid,
                "board_title": board_title,
                "component_count": pcb_comp_count,
                "origin_mil": [origin_x, origin_y],
            }
        )

    result.placements.sort(key=lambda p: (p.board_title, p.designator, p.primitive_id))
    return result


def cross_check_sch_pcb(
    project_dir: str | Path,
    parsed_sch: ParsedProject | None = None,
    parsed_pcb: ParsedPcbProject | None = None,
) -> PcbCrossCheckReport:
    """Audit consistency between schematic BOM components and routed PCB placements."""
    sch = parsed_sch if parsed_sch is not None else parse_eprj3_project(project_dir)
    pcb = parsed_pcb if parsed_pcb is not None else parse_pcb_project(project_dir)

    sch_pcb_comps = [c for c in sch.components if c.add_into_bom and c.convert_to_pcb]
    elec_placements = [p for p in pcb.placements if not p.is_mechanical]
    mech_placements = [p for p in pcb.placements if p.is_mechanical]

    warnings: list[str] = []
    if not pcb.pcb_docs:
        warnings.append("工程中未检测到 PCB 文档（仅包含原理图），跳过 SCH↔PCB 一致性比对。")
        return PcbCrossCheckReport(
            project_dir=sch.project_dir,
            project_name=sch.project_name,
            pcb_count=0,
            boards=[],
            schematic_bom_count=len(sch_pcb_comps),
            pcb_placement_count=0,
            pcb_mechanical_count=0,
            matched_count=0,
            sync_passed=True,
            warnings=warnings,
        )

    # Index PCB placements by (board_uuid, unique_id), (board_uuid, designator), and single-board fallback
    by_board_uid: dict[tuple[str, str], PcbPlacement] = {}
    by_board_des: dict[tuple[str, str], PcbPlacement] = {}
    by_uid_global: dict[str, list[PcbPlacement]] = {}
    by_des_global: dict[str, list[PcbPlacement]] = {}

    for p in pcb.placements:
        if p.unique_id:
            by_board_uid[(p.board_uuid, p.unique_id)] = p
            by_uid_global.setdefault(p.unique_id, []).append(p)
        if p.designator:
            by_board_des[(p.board_uuid, p.designator.upper())] = p
            by_des_global.setdefault(p.designator.upper(), []).append(p)

    matched_pcb_keys: set[tuple[str, str]] = set()
    missing_on_pcb: list[dict[str, Any]] = []
    designator_mismatches: list[dict[str, Any]] = []
    footprint_mismatches: list[dict[str, Any]] = []
    matched_count = 0

    # Deduplicate multi-part schematic symbols (e.g. U3.1 & U3.2 sharing one Unique ID / base designator)
    seen_sch_physical: set[tuple[str, str]] = set()

    for comp in sch_pcb_comps:
        b_uuid = pcb.sch_page_to_board.get(comp.doc_uuid, "")
        phys_key = (b_uuid, comp.unique_id or _base_designator(comp.designator).upper())
        if phys_key in seen_sch_physical:
            continue
        seen_sch_physical.add(phys_key)

        base_des = _base_designator(comp.designator).upper()
        matched: PcbPlacement | None = None

        # 1. Exact (board_uuid, unique_id)
        if comp.unique_id and (b_uuid, comp.unique_id) in by_board_uid:
            matched = by_board_uid[(b_uuid, comp.unique_id)]
        # 2. Single-board / unlinked-board unique_id match
        elif not b_uuid and comp.unique_id and len(by_uid_global.get(comp.unique_id, [])) == 1:
            matched = by_uid_global[comp.unique_id][0]
        elif len(pcb.pcb_docs) == 1 and comp.unique_id and len(by_uid_global.get(comp.unique_id, [])) == 1:
            matched = by_uid_global[comp.unique_id][0]
        # 3. Fallback by (board_uuid, base_designator)
        elif (b_uuid, base_des) in by_board_des:
            matched = by_board_des[(b_uuid, base_des)]
        elif (not b_uuid or len(pcb.pcb_docs) == 1) and len(by_des_global.get(base_des, [])) == 1:
            matched = by_des_global[base_des][0]

        if matched is None:
            missing_on_pcb.append(
                {
                    "designator": comp.designator,
                    "unique_id": comp.unique_id,
                    "value": comp.value,
                    "package": normalize_package(comp.package or comp.footprint_name),
                    "lcsc_part": comp.lcsc_part,
                    "board_title": pcb.boards.get(b_uuid, ""),
                }
            )
            continue

        matched_count += 1
        matched_pcb_keys.add((matched.pcb_doc_uuid, matched.primitive_id))

        # Check designator drift
        pcb_des = _base_designator(matched.designator).upper()
        if pcb_des and base_des and pcb_des != base_des:
            designator_mismatches.append(
                {
                    "unique_id": comp.unique_id,
                    "schematic_designator": comp.designator,
                    "pcb_designator": matched.designator,
                    "board_title": matched.board_title,
                }
            )

        # Check concrete footprint mismatch (avoid noisy false positives on custom module names)
        sch_pkg = normalize_package(comp.package or comp.footprint_name)
        pcb_pkg = matched.normalized_package
        if _is_concrete_package(sch_pkg) and _is_concrete_package(pcb_pkg) and sch_pkg != pcb_pkg:
            footprint_mismatches.append(
                {
                    "designator": comp.designator,
                    "unique_id": comp.unique_id,
                    "schematic_package": sch_pkg,
                    "pcb_footprint": matched.footprint_name,
                    "pcb_normalized_package": pcb_pkg,
                    "board_title": matched.board_title,
                }
            )

    orphan_on_pcb: list[dict[str, Any]] = []
    for p in elec_placements:
        if (p.pcb_doc_uuid, p.primitive_id) not in matched_pcb_keys:
            orphan_on_pcb.append(
                {
                    "designator": p.designator,
                    "unique_id": p.unique_id,
                    "footprint": p.footprint_name,
                    "layer": p.layer,
                    "board_title": p.board_title,
                }
            )

    sync_passed = (
        len(missing_on_pcb) == 0
        and len(orphan_on_pcb) == 0
        and len(designator_mismatches) == 0
        and len(footprint_mismatches) == 0
    )

    return PcbCrossCheckReport(
        project_dir=sch.project_dir,
        project_name=sch.project_name,
        pcb_count=len(pcb.pcb_docs),
        boards=pcb.pcb_docs,
        schematic_bom_count=len(seen_sch_physical),
        pcb_placement_count=len(elec_placements),
        pcb_mechanical_count=len(mech_placements),
        matched_count=matched_count,
        sync_passed=sync_passed,
        missing_on_pcb=missing_on_pcb,
        orphan_on_pcb=orphan_on_pcb,
        designator_mismatches=designator_mismatches,
        footprint_mismatches=footprint_mismatches,
        warnings=warnings,
    )


def export_jlc_smt_cpl_csv(
    project_dir: str | Path,
    output_path: str | Path,
    bom_components: list[BomComponent] | None = None,
    board_filter: str | None = None,
    include_mechanical: bool = False,
) -> dict[str, Any]:
    """Export JLCPCB SMT Pick-and-Place (CPL) CSV (`Designator,Mid X,Mid Y,Layer,Rotation`).

    Coordinates are converted from internal EasyEDA V3 PCB `mil` units to `mm` relative to the
    PCB `CANVAS` origin. Uses UTF-8-SIG encoding for clean Excel & JLCPCB upload compatibility.
    """
    pcb = parse_pcb_project(project_dir)
    if not pcb.pcb_docs:
        raise ValueError(f"No PCB document found in project: {project_dir}")

    allowed_by_board_uid: set[tuple[str, str]] | None = None
    allowed_by_board_des: set[tuple[str, str]] | None = None
    allowed_global_uid: set[str] | None = None
    allowed_global_des: set[str] | None = None
    if bom_components is not None:
        allowed_by_board_uid = set()
        allowed_by_board_des = set()
        allowed_global_uid = set()
        allowed_global_des = set()
        for c in bom_components:
            if not (c.add_into_bom and c.convert_to_pcb):
                continue
            bu = pcb.sch_page_to_board.get(c.doc_uuid, "")
            bdes = _base_designator(c.designator).upper()
            if c.unique_id:
                allowed_by_board_uid.add((bu, c.unique_id))
                allowed_global_uid.add(c.unique_id)
            if bdes:
                allowed_by_board_des.add((bu, bdes))
                allowed_global_des.add(bdes)

    bf = (board_filter or "").strip().lower()
    selected: list[PcbPlacement] = []
    for p in pcb.placements:
        if not include_mechanical and p.is_mechanical:
            continue
        if bf and bf not in p.board_title.lower() and bf not in p.pcb_title.lower() and bf != p.board_uuid.lower():
            continue
        if allowed_by_board_uid is not None and allowed_by_board_des is not None and allowed_global_uid is not None and allowed_global_des is not None:
            p_bdes = _base_designator(p.designator).upper()
            matched_bom = (
                (p.board_uuid, p.unique_id) in allowed_by_board_uid
                or (p.board_uuid, p_bdes) in allowed_by_board_des
                or (("", p.unique_id) in allowed_by_board_uid)
                or (("", p_bdes) in allowed_by_board_des)
                or (len(pcb.pcb_docs) == 1 and (p.unique_id in allowed_global_uid or p_bdes in allowed_global_des))
            )
            if not matched_bom:
                continue
        if not p.designator:
            continue
        selected.append(p)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        for p in selected:
            writer.writerow(
                [
                    p.designator,
                    f"{p.x_mm:.4f}mm",
                    f"{p.y_mm:.4f}mm",
                    p.layer,
                    _format_angle(p.rotation),
                ]
            )

    top_count = sum(1 for p in selected if p.layer == "Top")
    bottom_count = sum(1 for p in selected if p.layer == "Bottom")
    result: dict[str, Any] = {
        "output_path": str(out.resolve()),
        "placement_count": len(selected),
        "top_count": top_count,
        "bottom_count": bottom_count,
        "pcb_count": len(pcb.pcb_docs),
        "boards": [d["board_title"] for d in pcb.pcb_docs],
    }
    if bf and not selected:
        result["warning"] = f"board_filter='{board_filter}' matched 0 placements (available boards: {result['boards']})"
    return result
