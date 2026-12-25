"""Deterministic parser for EasyEDA Pro .eprj3 V3 log-structured folder projects.

Implements official V3 log semantics from `easyeda-format.md`:
- Each record line has the shape: `{"type":...,"id":...,"ticket":N}||{...}|` terminated by LF.
- Multiple documents (`DOCHEAD` blocks) may exist in one file.
- Eventual consistency: for identical `(type, id)` within a document, the highest `ticket` wins.
- Deletion: payload equal to `""` marks the record deleted.
- Reconstructs `COMPONENT`, paired `ATTR` (via `parentId`), `WIRE`/`NET` topology,
  and infers power rail voltages from connected nets (e.g. `VBUS_20V`, `VIN_24V`, `VCC_5V`, `3V3`).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jlc_bom_pilot.models import BomComponent, Eprj3Record

_RAIL_PATTERNS: list[tuple[re.Pattern[str], float | None]] = [
    (re.compile(r"(?:VBUS|VIN|VBAT|VCC|VDD|PWR|DC|HV)[_-]?(\d+(?:\.\d+)?)V", re.IGNORECASE), None),
    (re.compile(r"\+?(\d+(?:\.\d+)?)V(\d+)?(?:\b|_|RAIL|IN|OUT)", re.IGNORECASE), None),
    (re.compile(r"(?:^|[^A-Z0-9])(\d+)V(\d+)(?:$|[^A-Z0-9])", re.IGNORECASE), None),
    (re.compile(r"\bVBUS\b", re.IGNORECASE), 20.0),
]


@dataclass
class ParsedDocument:
    """A single DOCHEAD block inside a V3 log file."""

    file_path: str
    doc_type: str
    doc_uuid: str
    client: str
    header_record: Eprj3Record
    max_ticket: int = 1
    records: dict[tuple[str, str], Eprj3Record] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)


@dataclass
class ParsedProject:
    """Complete parsed representation of a .eprj3 project directory."""

    project_dir: str
    project_name: str
    documents: list[ParsedDocument] = field(default_factory=list)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    components: list[BomComponent] = field(default_factory=list)
    nets: set[str] = field(default_factory=set)
    wire_count: int = 0

    def snapshot_signature(self) -> dict[str, Any]:
        """Return deterministic engineering conservation signature (Unique ID, Designator, coords, nets)."""
        comp_sigs = {
            c.unique_id or c.primitive_id: {
                "designator": c.designator,
                "primitive_id": c.primitive_id,
                "x": c.x,
                "y": c.y,
                "rotation": c.rotation,
                "connected_nets": sorted(c.connected_nets),
            }
            for c in self.components
        }
        return {
            "component_count": len(self.components),
            "components": comp_sigs,
            "nets": sorted(self.nets),
            "wire_count": self.wire_count,
        }


def parse_v3_line(line: str, line_no: int) -> Eprj3Record | None:
    """Parse one EasyEDA Pro V3 log line `outer||inner|`."""
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        return None
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    sep_idx = stripped.find("||")
    if sep_idx == -1:
        raise ValueError(f"Line {line_no}: missing '||' separator in V3 record")
    outer_str = stripped[:sep_idx]
    inner_str = stripped[sep_idx + 2 :]
    outer = json.loads(outer_str)
    inner = json.loads(inner_str)
    rec_type = str(outer.get("type", ""))
    rec_id = outer.get("id")
    ticket = int(outer.get("ticket", 0))
    deleted = inner == ""
    return Eprj3Record(
        rec_type=rec_type,
        rec_id=str(rec_id) if rec_id is not None else None,
        ticket=ticket,
        payload=inner,
        line_no=line_no,
        raw_outer=outer,
        deleted=deleted,
    )


def parse_v3_file(file_path: Path) -> list[ParsedDocument]:
    """Parse all DOCHEAD documents in a V3 log file applying ticket eventual consistency."""
    text = file_path.read_text(encoding="utf-8")
    docs: list[ParsedDocument] = []
    current: ParsedDocument | None = None

    for idx, raw_line in enumerate(text.splitlines(), start=1):
        rec = parse_v3_line(raw_line, idx)
        if rec is None:
            continue
        if rec.rec_type == "DOCHEAD":
            payload = rec.payload if isinstance(rec.payload, dict) else {}
            current = ParsedDocument(
                file_path=str(file_path),
                doc_type=str(payload.get("docType", "")),
                doc_uuid=str(payload.get("uuid", "")),
                client=str(payload.get("client", "")),
                header_record=rec,
                max_ticket=max(1, rec.ticket),
                raw_lines=[raw_line],
            )
            docs.append(current)
            continue

        if current is None:
            raise ValueError(f"{file_path}:{idx}: record '{rec.rec_type}' appeared before DOCHEAD")

        current.raw_lines.append(raw_line)
        if rec.ticket > current.max_ticket:
            current.max_ticket = rec.ticket

        key = (rec.rec_type, rec.rec_id or "")
        existing = current.records.get(key)
        if existing is None or rec.ticket >= existing.ticket:
            current.records[key] = rec

    return docs


def infer_voltage_from_net_name(net_name: str) -> float | None:
    """Infer nominal DC voltage from standard hardware net naming conventions."""
    if not net_name:
        return None
    name = net_name.strip().upper()
    if name in {"GND", "AGND", "DGND", "PGND", "VSS", "EARTH"}:
        return 0.0

    # Handle shorthand like 3V3, 1V8, 2V5, 5V0, 12V0
    m_shorthand = re.search(r"(?:^|[^A-Z0-9])(\d+)V(\d+)(?:$|[^A-Z0-9])", name)
    if m_shorthand:
        return float(f"{m_shorthand.group(1)}.{m_shorthand.group(2)}")

    # Handle explicit voltage like VBUS_20V, VIN_24V, +12V, VCC_5V, 48V_IN
    m_explicit = re.search(r"(\d+(?:\.\d+)?)V(?:\b|_|IN|OUT|RAIL|BUS|DC)", name)
    if m_explicit:
        return float(m_explicit.group(1))

    m_suffix = re.search(r"(?:VBUS|VIN|VBAT|VCC|VDD|PWR|DC|HV)[_-]?(\d+(?:\.\d+)?)$", name)
    if m_suffix:
        return float(m_suffix.group(1))

    return None


def classify_component(designator: str, value: str, description: str, attrs: dict[str, str]) -> str:
    """Classify component electrical category from designator, value, and attributes."""
    des = (designator or "").upper()
    desc = (description or "").lower()
    val = (value or "").lower()
    if attrs.get("Output Voltage") or "ldo" in desc or "稳压" in desc or "1117" in val or "6206" in val:
        return "ldo"
    if des.startswith("R") and not des.startswith("RN"):
        return "resistor"
    if des.startswith("C"):
        return "capacitor"
    if des.startswith("LED") or "发光二极管" in desc or "led" in desc:
        return "led"
    if des.startswith("D"):
        return "diode"
    if des.startswith("Q") or "mos" in desc:
        return "mosfet"
    if des.startswith("L") or des.startswith("FB"):
        return "inductor"
    if des.startswith("U"):
        return "ic"
    return "other"


def _extract_attr_str(attrs: dict[str, str], *keys: str) -> str:
    for k in keys:
        if k in attrs and attrs[k] not in (None, ""):
            return str(attrs[k]).strip()
    return ""


def _parse_json_maybe(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def parse_eprj3_project(project_dir: str | Path) -> ParsedProject:
    """Parse a full .eprj3 folder project into structured documents, devices, nets, and BOM components."""
    root = Path(project_dir).resolve()
    if root.is_file() and root.suffix == ".eprj3":
        root = root.parent

    if not root.exists():
        raise FileNotFoundError(f"Project directory not found: {root}")

    project_name = root.name
    eprj_files = list(root.glob("*.eprj3"))
    if eprj_files:
        try:
            meta = json.loads(eprj_files[0].read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("title"):
                project_name = str(meta["title"])
        except (json.JSONDecodeError, OSError):
            pass

    parsed = ParsedProject(project_dir=str(root), project_name=project_name)

    # Scan all V3 log files in deterministic order
    candidate_files = sorted(
        [
            p
            for p in root.rglob("*")
            if p.is_file()
            and ".jlc_bom_pilot_backup" not in p.parts
            and p.suffix.lower() in {".esch2", ".edev", ".elib", ".ecfg"}
        ]
    )

    for fpath in candidate_files:
        try:
            docs = parse_v3_file(fpath)
        except ValueError:
            # Skip non-V3 files such as JSON project manifests
            continue
        parsed.documents.extend(docs)

    # Pass 1: index DEVICE META documents
    for doc in parsed.documents:
        if doc.doc_type == "DEVICE":
            meta_rec = doc.records.get(("META", "META"))
            if meta_rec and not meta_rec.deleted and isinstance(meta_rec.payload, dict):
                parsed.devices[doc.doc_uuid] = meta_rec.payload

    # Pass 2: parse SCH_PAGE documents for wires/nets and components
    for doc in parsed.documents:
        if doc.doc_type != "SCH_PAGE":
            continue

        active_records = [r for r in doc.records.values() if not r.deleted]

        # Group ATTR records by parentId
        attrs_by_parent: dict[str, dict[str, str]] = {}
        attr_ids_by_parent: dict[str, dict[str, str]] = {}
        for rec in active_records:
            if rec.rec_type == "ATTR" and isinstance(rec.payload, dict):
                parent_id = str(rec.payload.get("parentId", ""))
                key = str(rec.payload.get("key", ""))
                val = str(rec.payload.get("value", ""))
                if parent_id and key:
                    attrs_by_parent.setdefault(parent_id, {})[key] = val
                    if rec.rec_id:
                        attr_ids_by_parent.setdefault(parent_id, {})[key] = rec.rec_id

        # Extract WIRE groups & LINE segments + NET labels for spatial net inference
        wire_nets: dict[str, str] = {}
        for rec in active_records:
            if rec.rec_type == "WIRE" and rec.rec_id:
                parsed.wire_count += 1
                w_attrs = attrs_by_parent.get(rec.rec_id, {})
                net_name = w_attrs.get("NET", "").strip()
                if net_name:
                    wire_nets[rec.rec_id] = net_name
                    parsed.nets.add(net_name)

        wire_endpoints: list[tuple[float, float, str]] = []
        for rec in active_records:
            if rec.rec_type == "LINE" and isinstance(rec.payload, dict):
                lg = str(rec.payload.get("lineGroup", ""))
                net_name = wire_nets.get(lg, "")
                if net_name:
                    sx = float(rec.payload.get("startX", 0.0))
                    sy = float(rec.payload.get("startY", 0.0))
                    ex = float(rec.payload.get("endX", 0.0))
                    ey = float(rec.payload.get("endY", 0.0))
                    wire_endpoints.append((sx, sy, net_name))
                    wire_endpoints.append((ex, ey, net_name))

        # Parse COMPONENT primitives
        for rec in active_records:
            if rec.rec_type != "COMPONENT" or not isinstance(rec.payload, dict) or not rec.rec_id:
                continue
            comp_attrs = dict(attrs_by_parent.get(rec.rec_id, {}))
            comp_attr_ids = dict(attr_ids_by_parent.get(rec.rec_id, {}))

            # Skip title blocks and pure net flags/ports
            if "Title Block" in comp_attrs or "Global Net Name" in comp_attrs:
                g_net = comp_attrs.get("Global Net Name") or comp_attrs.get("Name", "")
                if g_net:
                    parsed.nets.add(g_net)
                continue

            designator = _extract_attr_str(comp_attrs, "Designator")
            if not designator or designator.startswith("#"):
                # Net flag / drawing symbol
                n_val = comp_attrs.get("Name", "").strip()
                if n_val:
                    parsed.nets.add(n_val)
                continue

            # Merge DEVICE META attributes as fallback beneath component-level ATTR overrides
            device_uuid = comp_attrs.get("Device", "")
            dev_meta = parsed.devices.get(device_uuid, {})
            dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta, dict) else {}
            merged_attrs: dict[str, str] = {}
            for k, v in dev_attrs.items():
                if v is not None:
                    merged_attrs[str(k)] = str(v)
            merged_attrs.update(comp_attrs)

            add_into_bom = _extract_attr_str(merged_attrs, "Add into BOM").lower() not in {"no", "false", "0"}
            convert_to_pcb = _extract_attr_str(merged_attrs, "Convert to PCB").lower() not in {"no", "false", "0"}
            if not add_into_bom:
                continue

            wire_attrs = rec.payload.get("attrs", {})
            dev_name_obj = _parse_json_maybe(wire_attrs.get("DeviceName"))
            fp_name_obj = _parse_json_maybe(wire_attrs.get("FootprintName"))

            cx = float(rec.payload.get("x", 0.0))
            cy = float(rec.payload.get("y", 0.0))
            rotation = float(rec.payload.get("rotation", 0.0))

            # Connected nets: explicit attribute `Connected Nets` (if annotated) + spatial wire proximity (<= 60 units = 0.6 in)
            connected_nets: set[str] = set()
            explicit_nets = _extract_attr_str(merged_attrs, "Connected Nets", "Net")
            if explicit_nets:
                for token in re.split(r"[,;\s]+", explicit_nets):
                    if token.strip():
                        connected_nets.add(token.strip())
                        parsed.nets.add(token.strip())

            for wx, wy, wnet in wire_endpoints:
                if math.hypot(wx - cx, wy - cy) <= 65.0:
                    connected_nets.add(wnet)

            voltages = [v for n in connected_nets if (v := infer_voltage_from_net_name(n)) is not None]
            inferred_rail = max(voltages) if voltages else None

            value = _extract_attr_str(merged_attrs, "Value", "Name", "Output Voltage")
            if value.startswith("={") and value.endswith("}"):
                ref_key = value[2:-1]
                value = _extract_attr_str(merged_attrs, ref_key, "Value", "Manufacturer Part")

            package = _extract_attr_str(merged_attrs, "Supplier Footprint", "Package", "FootprintName")
            if not package and fp_name_obj.get("name"):
                package = str(fp_name_obj["name"])

            footprint_name = str(fp_name_obj.get("name") or package)
            lcsc_part = _extract_attr_str(merged_attrs, "Supplier Part", "LCSC Part", "JLCPCB Part #")
            manufacturer = _extract_attr_str(merged_attrs, "Manufacturer")
            manufacturer_part = _extract_attr_str(merged_attrs, "Manufacturer Part", "MPN")
            jlc_class = _extract_attr_str(merged_attrs, "JLCPCB Part Class") or "Unknown"
            description = _extract_attr_str(merged_attrs, "Description")
            datasheet = _extract_attr_str(merged_attrs, "Datasheet")
            comp_name = str(dev_name_obj.get("name") or manufacturer_part or value or designator)

            category = classify_component(designator, value, description, merged_attrs)

            parsed.components.append(
                BomComponent(
                    primitive_id=rec.rec_id,
                    unique_id=_extract_attr_str(merged_attrs, "Unique ID") or rec.rec_id,
                    designator=designator,
                    sheet_path=doc.file_path,
                    doc_uuid=doc.doc_uuid,
                    name=comp_name,
                    value=value,
                    package=package,
                    footprint_name=footprint_name,
                    lcsc_part=lcsc_part,
                    manufacturer=manufacturer,
                    manufacturer_part=manufacturer_part,
                    jlc_part_class=jlc_class,
                    description=description,
                    datasheet=datasheet,
                    device_uuid=device_uuid,
                    symbol_uuid=_extract_attr_str(merged_attrs, "Symbol"),
                    footprint_uuid=_extract_attr_str(merged_attrs, "Footprint"),
                    add_into_bom=add_into_bom,
                    convert_to_pcb=convert_to_pcb,
                    x=cx,
                    y=cy,
                    rotation=rotation,
                    connected_nets=sorted(connected_nets),
                    inferred_rail_voltage=inferred_rail,
                    tolerance=_extract_attr_str(merged_attrs, "Tolerance"),
                    voltage_rating=_extract_attr_str(
                        merged_attrs, "Voltage Rating", "Voltage Rated", "Voltage-Supply(Max)"
                    ),
                    power_rating=_extract_attr_str(merged_attrs, "Power(Watts)", "Power"),
                    dielectric=_extract_attr_str(merged_attrs, "Temperature Coefficient", "Dielectric"),
                    output_voltage=_extract_attr_str(merged_attrs, "Output Voltage"),
                    output_current=_extract_attr_str(merged_attrs, "Output Current"),
                    dropout_voltage=_extract_attr_str(merged_attrs, "Voltage Dropout"),
                    input_voltage_max=_extract_attr_str(merged_attrs, "Voltage - Supply", "Voltage-Supply(Max)"),
                    component_category=category,
                    raw_attrs=merged_attrs,
                    attr_record_ids=comp_attr_ids,
                )
            )

    parsed.components.sort(key=lambda c: (c.designator, c.primitive_id))
    return parsed
