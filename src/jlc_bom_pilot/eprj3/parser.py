"""Deterministic parser for EasyEDA Pro `.eprj3` folders and `.epro2` (`.epru`) archives.

Implements official V3 log semantics from `easyeda-format.md` and real EasyEDA Pro v3/v4 exports:
- Supports both unpacked `.eprj3` (`*.esch2`) and real `.epro2` unified V3 archive (`*.epru` + `project2.json`).
- Each record line has the shape `{"type":...,"id":...,"ticket":N}||{...}|` terminated by LF.
- Handles all real deletion syntaxes (`||""|`, `|||`, `||`) and whole-document `DELETE_DOC` markers.
- Eventual consistency: for identical `(type, id)` within a document, highest `ticket` wins.
- Properly handles `ATTR` `value: null` inheritance from `DEVICE` META without clobbering real attributes.
- Reconstructs wire connectivity graphs + `Global Net Name` power flags to infer rail voltages accurately.
- Classifies components using designator, value, description, attributes, and `DEVICE` META `tags`,
  guarding potentiometers, thermistors, switches, connectors, and electrolytic/tantalum capacitors.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jlc_bom_pilot.models import BomComponent, Eprj3Record

V3_SCAN_SUFFIXES = {".esch2", ".epru", ".edev", ".elib", ".ecfg"}

_NON_STANDARD_RESISTOR_HINTS = (
    "电位器",
    "可调",
    "potentiometer",
    "trimmer",
    "热敏",
    "ntc",
    "ptc",
    "thermistor",
    "压敏",
    "varistor",
    "排阻",
    "resistor array",
    "resistor network",
    "保险丝",
    "fuse",
    "合金",
    "shunt",
    "current sense",
    "采样电阻",
)

_NON_MLCC_CAP_HINTS = (
    "电解",
    "铝电解",
    "固态",
    "钽电容",
    "超级电容",
    "法拉",
    "安规",
    "薄膜电容",
    "纹波电流",
    "等效串联电阻",
    "electrolytic",
    "tantalum",
    "supercapacitor",
    "polymer",
    "film capacitor",
    "safety capacitor",
)

_BJT_HINTS = (
    "晶体管类型",
    "三极管",
    "集电极",
    "集射极",
    "bjt",
    "npn",
    "pnp",
    "s8050",
    "s8550",
    "ss8050",
    "ss8550",
    "mmbt3904",
    "mmbt3906",
    "2n2222",
    "2n3904",
    "2n3906",
    "bc847",
    "bc857",
)

_SPECIAL_NON_PASSIVE_HINTS = (
    "开关",
    "switch",
    "按键",
    "tactile",
    "连接器",
    "connector",
    "排针",
    "排母",
    "插座",
    "header",
    "晶振",
    "crystal",
    "oscillator",
    "蜂鸣器",
    "buzzer",
    "继电器",
    "relay",
    "tvs",
    "esd",
    "瞬态抑制",
    "静电",
    "光耦",
    "optocoupler",
    "传感器",
    "sensor",
    "螺丝",
    "铜柱",
    "测试点",
    "testpoint",
)


@dataclass
class ParsedDocument:
    """A single DOCHEAD block inside a V3 log file."""

    file_path: str
    doc_type: str
    doc_uuid: str
    client: str
    header_record: Eprj3Record
    max_ticket: int = 1
    deleted: bool = False
    records: dict[tuple[str, str], Eprj3Record] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)


@dataclass
class ParsedProject:
    """Complete parsed representation of a .eprj3 / .epro2 project directory."""

    project_dir: str
    project_name: str
    documents: list[ParsedDocument] = field(default_factory=list)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    components: list[BomComponent] = field(default_factory=list)
    nets: set[str] = field(default_factory=set)
    wire_count: int = 0

    def snapshot_signature(self) -> dict[str, Any]:
        """Return deterministic engineering conservation signature keyed by (doc_uuid, primitive_id).

        Keying by doc_uuid + primitive_id safely handles multi-sheet projects and multi-part
        components (e.g. dual op-amps U3.1/U3.2 sharing one Unique ID) without silent collisions.
        """
        comp_sigs = {
            f"{c.doc_uuid}:{c.primitive_id}": {
                "unique_id": c.unique_id,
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
    """Parse one EasyEDA Pro V3 log line `outer||inner|` (including empty `|||` deletions)."""
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        return None

    # Locate `||` BEFORE stripping trailing `|` so `outer|||` and `outer||` never lose `||`.
    sep_idx = stripped.find("||")
    if sep_idx == -1:
        raise ValueError(f"Line {line_no}: missing '||' separator in V3 record")

    outer_str = stripped[:sep_idx]
    inner_str = stripped[sep_idx + 2 :]
    if inner_str.endswith("|"):
        inner_str = inner_str[:-1]

    outer = json.loads(outer_str)
    if not isinstance(outer, dict):
        raise ValueError(f"Line {line_no}: outer V3 metadata must be a JSON object")
    rec_type = str(outer.get("type", ""))
    rec_id = outer.get("id")
    try:
        raw_ticket = outer.get("ticket", 0)
        ticket = int(raw_ticket) if raw_ticket is not None else 0
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Line {line_no}: invalid integer ticket {outer.get('ticket')!r}") from exc

    if inner_str == "":
        inner: Any = ""
        deleted = True
    else:
        inner = json.loads(inner_str)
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

    # Resolve whole-document DELETE_DOC markers using winning ticket
    for doc in docs:
        for (rtype, _rid), rec in doc.records.items():
            if rtype == "DELETE_DOC" and not rec.deleted:
                if isinstance(rec.payload, dict):
                    if rec.payload.get("isDelete", True):
                        doc.deleted = True
                else:
                    doc.deleted = True

    return docs


def infer_voltage_from_net_name(net_name: str) -> float | None:
    """Infer nominal DC voltage from standard hardware net naming conventions."""
    if not net_name:
        return None
    name = net_name.strip().upper()
    if name in {"GND", "AGND", "DGND", "PGND", "VSS", "EARTH", "GNDA", "GNDD"}:
        return 0.0

    # Handle shorthand like 3V3, +3V3, 1V8, 2V5, 5V0, 12V0
    m_shorthand = re.search(r"(?:^|[^A-Z0-9])(\d+)V(\d+)(?:$|[^A-Z0-9])", name)
    if m_shorthand:
        v = float(f"{m_shorthand.group(1)}.{m_shorthand.group(2)}")
        return v if math.isfinite(v) else None

    # Handle explicit voltage like VBUS_20V, VIN_24V, +12V, VCC_5V, 48V_IN, +5V
    m_explicit = re.search(r"(\d+(?:\.\d+)?)V(?:\b|_|IN|OUT|RAIL|BUS|DC|\+|\-)", name)
    if m_explicit:
        v = float(m_explicit.group(1))
        return v if math.isfinite(v) else None

    m_suffix = re.search(r"(?:VBUS|VIN|VBAT|VCC|VDD|PWR|DC|HV)[_-]?(\d+(?:\.\d+)?)$", name)
    if m_suffix:
        v = float(m_suffix.group(1))
        return v if math.isfinite(v) else None

    return None


def classify_component(
    designator: str,
    value: str,
    description: str,
    attrs: dict[str, str],
    tags: list[str] | None = None,
) -> str:
    """Classify component electrical category safely from designator, value, attributes, and tags."""
    des = (designator or "").upper()
    desc = (description or "").lower()
    val = (value or "").lower()
    mpn = str(attrs.get("Manufacturer Part", "")).lower()
    tags_str = " ".join(str(t) for t in (tags or [])).lower()
    hay = f"{desc} {tags_str} {val} {mpn}"

    # Hard guard: switches, connectors, crystals, TVS/ESD, mechanical hardware, sensors
    if any(k in hay for k in _SPECIAL_NON_PASSIVE_HINTS):
        return "other"
    if des.startswith(("SW", "KEY", "K", "J", "P", "CN", "USB", "RJ", "H", "MH", "TP", "Y", "X", "BZ", "SCREW", "F", "TVS", "ESD")):
        return "other"

    # Hard guard: voltage references (REF3033 / TL431 / LM4040) must NOT be classified as generic LDOs
    if any(k in hay for k in ("电压基准", "基准电压", "voltage reference", "vref", "ref30", "tl431", "lm4040", "adr50", "zener", "稳压管")):
        return "ic"

    if attrs.get("Output Voltage") or "ldo" in hay or "稳压" in hay or "1117" in val or "1117" in mpn or "6206" in val or "6206" in mpn:
        return "ldo"

    if des.startswith("LED") or "发光二极管" in hay or ("led" in desc and "driver" not in desc):
        return "led"

    if des.startswith("R") and not des.startswith(("RN", "RV", "RT", "RJ", "RP")):
        if any(k in hay for k in _NON_STANDARD_RESISTOR_HINTS):
            return "other"
        return "resistor"

    if des.startswith("C") and not des.startswith(("CN", "CON")):
        if any(k in hay for k in _NON_MLCC_CAP_HINTS):
            return "other"
        return "capacitor"

    if des.startswith("D"):
        return "diode"

    if des.startswith("Q") or "mosfet" in hay or "场效应" in hay:
        if any(k in hay for k in _BJT_HINTS):
            return "other"
        return "mosfet"

    if des.startswith("L") or des.startswith("FB"):
        return "inductor"

    if des.startswith("U"):
        return "ic"

    return "other"


def _extract_attr_str(attrs: dict[str, str], *keys: str) -> str:
    for k in keys:
        if k in attrs and attrs[k] not in (None, "", "None"):
            return str(attrs[k]).strip()
    return ""


def _normalize_jlc_class(raw_cls: str) -> str:
    s = (raw_cls or "").strip()
    if not s:
        return "Unknown"
    low = s.lower()
    if low in {"basic part", "basic", "基础库", "standard"}:
        return "Basic Part"
    if low in {"extended part", "extended", "扩展库"}:
        return "Extended Part"
    return s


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


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        root = x
        while self.parent.get(root, root) != root:
            root = self.parent[root]
        while self.parent.get(x, x) != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _quant_pt(x: float, y: float) -> tuple[int, int]:
    return (int(round(x)), int(round(y)))


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def parse_eprj3_project(project_dir: str | Path) -> ParsedProject:
    """Parse a full `.eprj3` folder or unpacked `.epro2` (`.epru`) project."""
    root = Path(project_dir).resolve()
    if root.is_file() and root.suffix.lower() == ".eprj3":
        root = root.parent

    if not root.exists():
        raise FileNotFoundError(f"Project directory not found: {root}")

    project_name = root.name
    eprj_files = sorted(
        p for p in root.rglob("*.eprj3") if p.is_file() and ".jlc_bom_pilot_backup" not in p.parts
    )
    proj2_files = sorted(
        p for p in root.rglob("project2.json") if p.is_file() and ".jlc_bom_pilot_backup" not in p.parts
    )
    if eprj_files:
        try:
            meta = json.loads(eprj_files[0].read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                title = meta.get("title") or meta.get("name")
                if title:
                    project_name = str(title)
        except (json.JSONDecodeError, OSError):
            pass
    elif proj2_files:
        try:
            meta2 = json.loads(proj2_files[0].read_text(encoding="utf-8"))
            if isinstance(meta2, dict) and meta2.get("title"):
                project_name = str(meta2["title"])
        except (json.JSONDecodeError, OSError):
            pass

    parsed = ParsedProject(project_dir=str(root), project_name=project_name)

    # Scan all V3 log files (`.esch2`, `.epru`, `.edev`, `.elib`, `.ecfg`) in deterministic order
    candidate_files = sorted(
        [
            p
            for p in root.rglob("*")
            if p.is_file()
            and ".jlc_bom_pilot_backup" not in p.parts
            and p.suffix.lower() in V3_SCAN_SUFFIXES
        ]
    )

    for fpath in candidate_files:
        try:
            docs = parse_v3_file(fpath)
        except ValueError:
            continue
        parsed.documents.extend(docs)

    # Pass 1: index active DEVICE META documents
    for doc in parsed.documents:
        if doc.deleted or doc.doc_type != "DEVICE":
            continue
        meta_rec = doc.records.get(("META", "META"))
        if meta_rec and not meta_rec.deleted and isinstance(meta_rec.payload, dict):
            parsed.devices[doc.doc_uuid] = meta_rec.payload

    # Pass 2: parse active SCH_PAGE documents for wires/nets/flags and BOM components
    for doc in parsed.documents:
        if doc.deleted or doc.doc_type != "SCH_PAGE":
            continue

        active_records = [r for r in doc.records.values() if not r.deleted]

        # Group ATTR records by parentId while respecting `value: null` inheritance semantics
        attrs_by_parent: dict[str, dict[str, str]] = {}
        attr_ids_by_parent: dict[str, dict[str, str]] = {}
        for rec in active_records:
            if rec.rec_type == "ATTR" and isinstance(rec.payload, dict):
                parent_id = rec.payload.get("parentId")
                key = rec.payload.get("key")
                if not parent_id or not key:
                    continue
                pid_s = str(parent_id)
                key_s = str(key)
                if rec.rec_id:
                    attr_ids_by_parent.setdefault(pid_s, {})[key_s] = rec.rec_id
                raw_val = rec.payload.get("value")
                if raw_val is not None:
                    attrs_by_parent.setdefault(pid_s, {})[key_s] = str(raw_val)

        # Extract WIRE groups & explicit NET labels
        wire_nets: dict[str, str] = {}
        for rec in active_records:
            if rec.rec_type == "WIRE" and rec.rec_id:
                parsed.wire_count += 1
                w_attrs = attrs_by_parent.get(rec.rec_id, {})
                net_name = w_attrs.get("NET", "").strip()
                if net_name:
                    wire_nets[rec.rec_id] = net_name
                    parsed.nets.add(net_name)

        # Pre-scan net flag / power port components (no real BOM Designator, carries Global Net Name / Name)
        net_flags: list[tuple[float, float, str]] = []
        raw_comp_records: list[Eprj3Record] = []
        for rec in active_records:
            if rec.rec_type != "COMPONENT" or not isinstance(rec.payload, dict) or not rec.rec_id:
                continue
            comp_attrs = attrs_by_parent.get(rec.rec_id, {})
            device_uuid = comp_attrs.get("Device", "")
            dev_meta = parsed.devices.get(device_uuid, {})
            raw_dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta, dict) else {}
            dev_attrs_raw = raw_dev_attrs if isinstance(raw_dev_attrs, dict) else {}

            # Merge DEVICE META fallback beneath non-empty component ATTR overrides
            merged_preview: dict[str, str] = {}
            for k, v in dev_attrs_raw.items():
                if v is not None and str(v) != "":
                    merged_preview[str(k)] = str(v)
            for k, v in comp_attrs.items():
                if v != "":
                    merged_preview[k] = v

            # Title block detection
            if (
                "Title Block" in merged_preview
                or "@Project Name" in comp_attrs
                or "Page Size" in comp_attrs
            ):
                continue

            designator = _extract_attr_str(merged_preview, "Designator")
            # Net flag / power port / sheet port detection
            if "Global Net Name" in merged_preview or "Global Net Name" in attr_ids_by_parent.get(rec.rec_id, {}) or not designator or designator.startswith("#"):
                g_net = _extract_attr_str(merged_preview, "Global Net Name", "Name")
                if g_net:
                    parsed.nets.add(g_net)
                    net_flags.append((_safe_float(rec.payload.get("x")), _safe_float(rec.payload.get("y")), g_net))
                continue

            raw_comp_records.append(rec)

        # Build wire connectivity graph (Union-Find over quantized endpoints & lineGroup)
        uf = _UnionFind()
        line_segments: list[tuple[tuple[int, int], tuple[int, int], str]] = []
        for rec in active_records:
            if rec.rec_type == "LINE" and isinstance(rec.payload, dict):
                lg = str(rec.payload.get("lineGroup") or "")
                if not lg:
                    continue
                p1 = _quant_pt(_safe_float(rec.payload.get("startX")), _safe_float(rec.payload.get("startY")))
                p2 = _quant_pt(_safe_float(rec.payload.get("endX")), _safe_float(rec.payload.get("endY")))
                uf.union(p1, p2)
                uf.union(p1, ("LG", lg))
                line_segments.append((p1, p2, lg))

        # Assign net names to wire clusters from explicit WIRE NET attrs and touching net flags
        cluster_nets: dict[Any, set[str]] = {}
        for lg, wnet in wire_nets.items():
            root_c = uf.find(("LG", lg))
            cluster_nets.setdefault(root_c, set()).add(wnet)

        # Propagate power/net flags located right on (or within 15 units of) a wire endpoint
        all_wire_pts: dict[tuple[int, int], Any] = {}
        for p1, p2, _lg in line_segments:
            all_wire_pts[p1] = uf.find(p1)
            all_wire_pts[p2] = uf.find(p2)

        for fx, fy, fnet in net_flags:
            qf = _quant_pt(fx, fy)
            if qf in all_wire_pts:
                cluster_nets.setdefault(all_wire_pts[qf], set()).add(fnet)
            else:
                for (wx, wy), root_c in all_wire_pts.items():
                    if abs(wx - fx) <= 15.0 and abs(wy - fy) <= 15.0 and math.hypot(wx - fx, wy - fy) <= 15.0:
                        cluster_nets.setdefault(root_c, set()).add(fnet)

        wire_endpoints: list[tuple[float, float, set[str]]] = []
        for (wx, wy), root_c in all_wire_pts.items():
            nets_here = cluster_nets.get(root_c)
            if nets_here:
                wire_endpoints.append((float(wx), float(wy), nets_here))

        # Parse real BOM COMPONENT primitives
        for rec in raw_comp_records:
            comp_attrs = dict(attrs_by_parent.get(rec.rec_id or "", {}))
            comp_attr_ids = dict(attr_ids_by_parent.get(rec.rec_id or "", {}))

            device_uuid = comp_attrs.get("Device", "")
            dev_meta = parsed.devices.get(device_uuid, {})
            raw_dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta, dict) else {}
            dev_attrs = raw_dev_attrs if isinstance(raw_dev_attrs, dict) else {}
            dev_tags = dev_meta.get("tags", []) if isinstance(dev_meta, dict) and isinstance(dev_meta.get("tags"), list) else []

            merged_attrs: dict[str, str] = {}
            for k, v in dev_attrs.items():
                if v is not None and str(v) != "":
                    merged_attrs[str(k)] = str(v)
            for k, v in comp_attrs.items():
                if v != "":
                    merged_attrs[k] = v

            designator = _extract_attr_str(merged_attrs, "Designator")
            if not designator or designator.startswith("#"):
                continue

            add_into_bom = _extract_attr_str(merged_attrs, "Add into BOM").lower() not in {"no", "false", "0"}
            convert_to_pcb = _extract_attr_str(merged_attrs, "Convert to PCB").lower() not in {"no", "false", "0"}
            if not add_into_bom:
                continue

            raw_wire_attrs = rec.payload.get("attrs")
            wire_attrs = raw_wire_attrs if isinstance(raw_wire_attrs, dict) else {}
            dev_name_obj = _parse_json_maybe(wire_attrs.get("DeviceName"))
            fp_name_obj = _parse_json_maybe(wire_attrs.get("FootprintName"))

            cx = _safe_float(rec.payload.get("x"))
            cy = _safe_float(rec.payload.get("y"))
            rotation = _safe_float(rec.payload.get("rotation"))

            # Connected nets: explicit attribute + wire cluster proximity (<= 65 units) + adjacent power flags (<= 45 units)
            connected_nets: set[str] = set()
            explicit_nets = _extract_attr_str(merged_attrs, "Connected Nets", "Net")
            if explicit_nets:
                for token in re.split(r"[,;\s]+", explicit_nets):
                    if token.strip():
                        connected_nets.add(token.strip())
                        parsed.nets.add(token.strip())

            for wx, wy, wnets in wire_endpoints:
                if abs(wx - cx) <= 65.0 and abs(wy - cy) <= 65.0 and math.hypot(wx - cx, wy - cy) <= 65.0:
                    connected_nets.update(wnets)

            for fx, fy, fnet in net_flags:
                if abs(fx - cx) <= 45.0 and abs(fy - cy) <= 45.0 and math.hypot(fx - cx, fy - cy) <= 45.0:
                    connected_nets.add(fnet)

            voltages = [v for n in connected_nets if (v := infer_voltage_from_net_name(n)) is not None]
            inferred_rail = max(voltages) if voltages else None

            value = _extract_attr_str(merged_attrs, "Value", "Resistance", "Capacitance", "Output Voltage", "Name")
            if value.startswith("={") and value.endswith("}"):
                ref_key = value[2:-1]
                value = _extract_attr_str(merged_attrs, ref_key, "Value", "Resistance", "Capacitance", "Manufacturer Part")
            if not value:
                value = _extract_attr_str(merged_attrs, "LCSC Part Name", "Manufacturer Part")

            package = _extract_attr_str(merged_attrs, "Supplier Footprint", "Package", "FootprintName")
            if not package and fp_name_obj.get("name"):
                package = str(fp_name_obj["name"])

            footprint_name = str(fp_name_obj.get("name") or package)
            lcsc_part = _extract_attr_str(merged_attrs, "Supplier Part", "LCSC Part", "JLCPCB Part #").upper()
            manufacturer = _extract_attr_str(merged_attrs, "Manufacturer")
            manufacturer_part = _extract_attr_str(merged_attrs, "Manufacturer Part", "MPN")
            jlc_class = _normalize_jlc_class(_extract_attr_str(merged_attrs, "JLCPCB Part Class"))
            description = _extract_attr_str(merged_attrs, "Description", "LCSC Part Name")
            datasheet = _extract_attr_str(merged_attrs, "Datasheet")
            dev_title = str(dev_meta.get("title") or "") if isinstance(dev_meta, dict) else ""
            comp_name = str(dev_name_obj.get("name") or dev_title or manufacturer_part or value or designator)

            category = classify_component(designator, value, description, merged_attrs, tags=dev_tags)

            parsed.components.append(
                BomComponent(
                    primitive_id=rec.rec_id or "",
                    unique_id=_extract_attr_str(merged_attrs, "Unique ID") or (rec.rec_id or ""),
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
                        merged_attrs,
                        "Voltage Rating",
                        "Voltage Rated",
                        "Voltage - Rated",
                        "Voltage-Supply(Max)",
                        "Voltage - DC Reverse (Vr) (Max)",
                        "Drain to Source Voltage (Vdss)",
                    ),
                    power_rating=_extract_attr_str(merged_attrs, "Power(Watts)", "Power"),
                    dielectric=_extract_attr_str(merged_attrs, "Temperature Coefficient", "Dielectric"),
                    output_voltage=_extract_attr_str(merged_attrs, "Output Voltage"),
                    output_current=_extract_attr_str(
                        merged_attrs,
                        "Output Current",
                        "Current - Rectified",
                        "Current - Continuous Drain(Id)",
                        "Current Rating",
                    ),
                    dropout_voltage=_extract_attr_str(merged_attrs, "Voltage Dropout"),
                    input_voltage_max=_extract_attr_str(merged_attrs, "Voltage - Supply", "Voltage-Supply(Max)"),
                    component_category=category,
                    raw_attrs=merged_attrs,
                    attr_record_ids=comp_attr_ids,
                )
            )

    parsed.components.sort(key=lambda c: (c.designator, c.primitive_id))
    return parsed
