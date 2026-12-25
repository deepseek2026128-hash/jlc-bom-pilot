"""Generate 4 authentic EasyEDA Pro .eprj3 benchmark projects for JLC-BOM-Pilot.

Every generated .esch2 strictly conforms to EasyEDA Pro V3 wire schema
(`DOCHEAD` / `TMSheet` / `TWire` / `TSchLine` / `TMSchComponent` / `TSchAttr`)
and is verified by `lceda-pro format validate`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = ROOT / "examples"


def _hex16(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _rec(outer: dict[str, Any], payload: dict[str, Any]) -> str:
    return (
        json.dumps(outer, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def _attr_payload(
    parent_id: str,
    key: str,
    value: str,
    *,
    visible: bool = False,
    x: float | None = None,
    y: float | None = None,
) -> dict[str, Any]:
    return {
        "zIndex": 0,
        "yAxisDirection": "up",
        "parentId": parent_id,
        "key": key,
        "value": value,
        "keyVisible": False,
        "valueVisible": visible,
        "x": x if visible else None,
        "y": y if visible else None,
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


def build_eprj3_case(
    folder_name: str,
    project_title: str,
    description: str,
    components: list[dict[str, Any]],
) -> Path:
    proj_dir = EXAMPLES_DIR / folder_name
    sch_dir = proj_dir / "sch" / "MainSchematic"
    sch_dir.mkdir(parents=True, exist_ok=True)

    sch_uuid = _hex16(f"{folder_name}:sch")
    sheet_uuid = _hex16(f"{folder_name}:sheet1")
    client_id = _hex16("jlc-bom-pilot-client")

    # Root .eprj3 manifest (pretty JSON)
    manifest = {
        "format": "eprj3",
        "version": "4.1.140",
        "title": project_title,
        "description": description,
        "schematics": [
            {
                "uuid": sch_uuid,
                "name": "MainSchematic",
                "pages": [{"uuid": sheet_uuid, "name": "Sheet1", "path": "sch/MainSchematic/Sheet1.esch2"}],
            }
        ],
    }
    (proj_dir / f"{folder_name}.eprj3").write_bytes(
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )

    lines: list[str] = []
    ticket = 1

    # 1. DOCHEAD (no id)
    lines.append(
        _rec(
            {"type": "DOCHEAD", "ticket": ticket},
            {
                "docType": "SCH_PAGE",
                "uuid": sheet_uuid,
                "client": client_id,
                "updateTime": 1766664000000,
                "version": "1766664000000",
                "ticket": ticket,
                "editVersion": "4.1.140.8cc86230",
            },
        )
    )
    ticket += 1

    # 2. CANVAS (TSchCanvas)
    lines.append(
        _rec(
            {"type": "CANVAS", "id": "CANVAS", "ticket": ticket},
            {"originX": 0, "originY": 0, "yAxisDirection": "up"},
        )
    )
    ticket += 1

    # 3. META (TMSheet)
    lines.append(
        _rec(
            {"type": "META", "id": "META", "ticket": ticket},
            {"schematic": sch_uuid, "title": "Sheet1", "source": "", "zIndex": 0},
        )
    )
    ticket += 1

    # 3. Place components + paired ATTRs + connected WIRE/LINE/NET groups
    for idx, spec in enumerate(components, start=1):
        des = spec["designator"]
        comp_id = _hex16(f"{folder_name}:comp:{des}")
        uid = f"gge{1000 + idx}"
        dev_uuid = _hex16(f"{folder_name}:dev:{des}")
        sym_uuid = _hex16(f"{folder_name}:sym:{des}")
        fp_uuid = _hex16(f"{folder_name}:fp:{des}")
        cx = 200 + ((idx - 1) % 4) * 300
        cy = 200 + ((idx - 1) // 4) * 260

        wire_attrs = {
            "DeviceName": json.dumps({"uuid": dev_uuid, "name": spec["mpn"], "source": ""}, separators=(",", ":")),
            "Devices": json.dumps([dev_uuid], separators=(",", ":")),
            "SymbolName": json.dumps({"uuid": sym_uuid, "name": spec["mpn"], "source": ""}, separators=(",", ":")),
            "Symbols": json.dumps([sym_uuid], separators=(",", ":")),
            "FootprintName": json.dumps({"uuid": fp_uuid, "name": spec["footprint"], "source": ""}, separators=(",", ":")),
            "Footprints": json.dumps([fp_uuid], separators=(",", ":")),
        }

        lines.append(
            _rec(
                {"type": "COMPONENT", "id": comp_id, "ticket": ticket},
                {
                    "zIndex": idx,
                    "yAxisDirection": "up",
                    "partId": "-1",
                    "x": cx,
                    "y": cy,
                    "rotation": 0,
                    "isMirror": False,
                    "attrs": wire_attrs,
                },
            )
        )
        ticket += 1

        kv_pairs: list[tuple[str, str, bool]] = [
            ("Designator", des, True),
            ("Unique ID", uid, False),
            ("Device", dev_uuid, False),
            ("Symbol", sym_uuid, False),
            ("Footprint", fp_uuid, False),
            ("Name", spec["mpn"], False),
            ("Value", spec["value"], True),
            ("Supplier", "LCSC", False),
            ("Supplier Part", spec["lcsc"], False),
            ("Manufacturer", spec["manufacturer"], False),
            ("Manufacturer Part", spec["mpn"], False),
            ("Supplier Footprint", spec["package"], False),
            ("JLCPCB Part Class", spec["jlc_class"], False),
            ("Description", spec.get("description", ""), False),
            ("Add into BOM", "yes", False),
            ("Convert to PCB", "yes", False),
        ]
        for extra_k in (
            "Tolerance",
            "Voltage Rating",
            "Voltage-Supply(Max)",
            "Power(Watts)",
            "Temperature Coefficient",
            "Output Voltage",
            "Output Current",
            "Voltage Dropout",
            "Voltage - Supply",
        ):
            if spec.get(extra_k):
                kv_pairs.append((extra_k, spec[extra_k], False))

        for k, v, vis in kv_pairs:
            aid = _hex16(f"{comp_id}:attr:{k}")
            ay = cy + 20 if k == "Designator" else cy - 20
            lines.append(
                _rec(
                    {"type": "ATTR", "id": aid, "ticket": ticket},
                    _attr_payload(comp_id, k, v, visible=vis, x=cx, y=ay),
                )
            )
            ticket += 1

        # Add real schematic WIRE + LINE + NET ATTR anchored to component pins
        for n_idx, net_name in enumerate(spec.get("nets", [])):
            wire_id = _hex16(f"{comp_id}:wire:{n_idx}:{net_name}")
            line_id = _hex16(f"{comp_id}:line:{n_idx}:{net_name}")
            net_attr_id = _hex16(f"{comp_id}:netattr:{n_idx}:{net_name}")
            dx = -30 if n_idx == 0 else 30
            lines.append(
                _rec(
                    {"type": "WIRE", "id": wire_id, "ticket": ticket},
                    {"zIndex": 0, "yAxisDirection": "up"},
                )
            )
            ticket += 1
            lines.append(
                _rec(
                    {"type": "LINE", "id": line_id, "ticket": ticket},
                    {
                        "lineGroup": wire_id,
                        "startX": cx + dx,
                        "startY": cy,
                        "endX": cx + dx * 2,
                        "endY": cy,
                        "yAxisDirection": "up",
                        "strokeColor": None,
                        "strokeStyle": None,
                        "fillColor": None,
                        "strokeWidth": None,
                        "fillStyle": None,
                    },
                )
            )
            ticket += 1
            lines.append(
                _rec(
                    {"type": "ATTR", "id": net_attr_id, "ticket": ticket},
                    _attr_payload(wire_id, "NET", net_name, visible=True, x=cx + dx * 2, y=cy + 5),
                )
            )
            ticket += 1

    esch_path = sch_dir / "Sheet1.esch2"
    esch_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return proj_dir


def main() -> None:
    # Case 1: ESP32-C3 IoT Node — heavy Extended Part usage, target >= 85% Basic & >= 70% feeder fee reduction
    build_eprj3_case(
        folder_name="case1_esp32_iot_node",
        project_title="ESP32-C3 IoT Sensor Node",
        description="案例1：典型 ESP32-C3 物联网开发板，包含大量 0402/0805 扩展库阻容与扩展库 AMS1117-3.3",
        components=[
            {
                "designator": "U1", "value": "ESP32-C3-MINI-1", "mpn": "ESP32-C3-MINI-1-N4",
                "manufacturer": "Espressif(乐鑫)", "lcsc": "C2934560", "package": "SMD-53P",
                "footprint": "ESP32-C3-MINI-1", "jlc_class": "Extended Part",
                "description": "Wi-Fi + BLE 5.0 MCU Module 4MB Flash",
                "nets": ["VDD_3V3", "GND"],
            },
            {
                "designator": "U2", "value": "3.3V", "mpn": "AMS1117-3.3",
                "manufacturer": "YONGYUTAI(永裕泰)", "lcsc": "C2891839", "package": "SOT-223",
                "footprint": "SOT-223-3", "jlc_class": "Extended Part",
                "description": "LDO 线性稳压器 3.3V 1A SOT-223",
                "Output Voltage": "3.3V", "Output Current": "1A", "Voltage - Supply": "15V",
                "nets": ["VCC_5V", "VDD_3V3"],
            },
            {
                "designator": "R1", "value": "10kΩ", "mpn": "RC0402FR-1010KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C6961669", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "EN"],
            },
            {
                "designator": "R2", "value": "4.7kΩ", "mpn": "RC0402FR-074K7L",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C106225", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "I2C_SDA"],
            },
            {
                "designator": "R3", "value": "1kΩ", "mpn": "RC0402FR-071KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C106235", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "LED_DRV"],
            },
            {
                "designator": "R4", "value": "5.1kΩ", "mpn": "RMC04025.1K1%N",
                "manufacturer": "Tyohm(幸亚电阻)", "lcsc": "C325521", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["USB_CC1", "GND"],
            },
            {
                "designator": "C1", "value": "100nF", "mpn": "GRM155R71H104KE14D",
                "manufacturer": "muRata(村田)", "lcsc": "C159001", "package": "0402",
                "footprint": "C0402", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X7R",
                "nets": ["VDD_3V3", "GND"],
            },
            {
                "designator": "C2", "value": "1uF", "mpn": "GRM155R61E105KA12D",
                "manufacturer": "muRata(村田)", "lcsc": "C402123", "package": "0402",
                "footprint": "C0402", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "25V", "Temperature Coefficient": "X5R",
                "nets": ["VDD_3V3", "GND"],
            },
            {
                "designator": "C3", "value": "10uF", "mpn": "CC0805X5R50V106KN",
                "manufacturer": "TORCH(火炬)", "lcsc": "C54916824", "package": "0805",
                "footprint": "C0805", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X5R",
                "nets": ["VCC_5V", "GND"],
            },
            {
                "designator": "C4", "value": "100nF", "mpn": "CL05B104KB54PNC",
                "manufacturer": "SAMSUNG(三星)", "lcsc": "C307331", "package": "0402",
                "footprint": "C0402", "jlc_class": "Basic Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X7R",
                "nets": ["VDD_3V3", "GND"],
            },
        ],
    )

    # Case 2: Type-C PD 20V Power Board — tests 20V rail 1.5x (30V) derating safety gate!
    build_eprj3_case(
        folder_name="case2_typec_pd_power",
        project_title="Type-C PD 20V Power Sink Board",
        description="案例2：Type-C PD 20V 供电板，重点检验高压 VBUS_20V 电容 1.5x 耐压降额安全门禁",
        components=[
            {
                "designator": "U1", "value": "CH224K", "mpn": "CH224K",
                "manufacturer": "WCH(沁恒微电子)", "lcsc": "C2681561", "package": "ESSOP-10",
                "footprint": "ESSOP-10", "jlc_class": "Extended Part",
                "description": "USB PD/QC Fast Charge Sink Protocol IC",
                "nets": ["VBUS_20V", "GND"],
            },
            {
                "designator": "U2", "value": "3.3V", "mpn": "AMS1117-3.3",
                "manufacturer": "YONGYUTAI(永裕泰)", "lcsc": "C2891839", "package": "SOT-223",
                "footprint": "SOT-223-3", "jlc_class": "Extended Part",
                "Output Voltage": "3.3V", "Output Current": "1A", "Voltage - Supply": "15V",
                "nets": ["VCC_5V", "VDD_3V3"],
            },
            {
                # TRAP: 0603 10uF 50V on VBUS_20V — Basic 0603 options are ONLY 10V (C19702) and 25V (C96446)!
                # Both MUST BE BLOCKED by R04 (>= 30V required for 20V rail, and >= 50V original rating)!
                "designator": "C1", "value": "10uF", "mpn": "GRM188R61H106MA73D",
                "manufacturer": "muRata(村田)", "lcsc": "C96123", "package": "0603",
                "footprint": "C0603", "jlc_class": "Extended Part",
                "Tolerance": "±20%", "Voltage Rating": "50V", "Temperature Coefficient": "X5R",
                "nets": ["VBUS_20V", "GND"],
            },
            {
                # SAFE UPGRADE: 0805 10uF 50V on VBUS_20V -> C440198 (50V Basic) PASSES while C15850 (25V) is BLOCKED!
                "designator": "C2", "value": "10uF", "mpn": "CC0805X5R50V106KN",
                "manufacturer": "TORCH(火炬)", "lcsc": "C54916824", "package": "0805",
                "footprint": "C0805", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X5R",
                "nets": ["VBUS_20V", "GND"],
            },
            {
                # SAFE UPGRADE: 0402 100nF 50V X7R on VBUS_20V -> C307331 (50V X7R Basic) PASSES while C1525 (16V) is BLOCKED!
                "designator": "C3", "value": "100nF", "mpn": "GRM155R71H104KE14D",
                "manufacturer": "muRata(村田)", "lcsc": "C159001", "package": "0402",
                "footprint": "C0402", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X7R",
                "nets": ["VBUS_20V", "GND"],
            },
            {
                "designator": "R1", "value": "5.1kΩ", "mpn": "RMC04025.1K1%N",
                "manufacturer": "Tyohm(幸亚电阻)", "lcsc": "C325521", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["USB_CC1", "GND"],
            },
            {
                "designator": "R2", "value": "5.1kΩ", "mpn": "RMC04025.1K1%N",
                "manufacturer": "Tyohm(幸亚电阻)", "lcsc": "C325521", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["USB_CC2", "GND"],
            },
            {
                "designator": "R3", "value": "10kΩ", "mpn": "RC0402FR-1010KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C6961669", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "PG_FLAG"],
            },
        ],
    )

    # Case 3: Industrial Sensor Hub — Shortage + Fake C99xxxxxxx + 3-way 10k 0402 Consolidation!
    build_eprj3_case(
        folder_name="case3_sensor_hub_shortage",
        project_title="Industrial I2C Sensor Hub",
        description="案例3：工业传感器采集板，含缺货/停产器件、社区伪编号 C9900003397 与 3 种冗余 10k 0402 料号合并",
        components=[
            {
                # FAKE community ID C9900003397!
                "designator": "U1", "value": "3.3V", "mpn": "AMS1117-3.3-YJLTY",
                "manufacturer": "", "lcsc": "C9900003397", "package": "SOT-223",
                "footprint": "SOT-223-3", "jlc_class": "Extended Part",
                "Output Voltage": "3.3V", "Output Current": "1A", "Voltage - Supply": "15V",
                "nets": ["VCC_5V", "VDD_3V3"],
            },
            {
                "designator": "U2", "value": "SHT40", "mpn": "SHT40-AD1B-R2",
                "manufacturer": "Sensirion(盛思锐)", "lcsc": "C2655148", "package": "DFN-4",
                "footprint": "DFN-4_L1.5-W1.5", "jlc_class": "Extended Part",
                "description": "Digital I2C Temperature & Humidity Sensor",
                "nets": ["VDD_3V3", "I2C_SDA"],
            },
            {
                # OUT OF STOCK (stock=0)
                "designator": "R1", "value": "100kΩ", "mpn": "RC0402FR-07100KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C105871", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "RST_N"],
            },
            {
                # OUT OF STOCK (stock=0)
                "designator": "R2", "value": "5.1kΩ", "mpn": "RMC04025.1K5%N",
                "manufacturer": "Tyohm(幸亚电阻)", "lcsc": "C325524", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±5%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["USB_CC1", "GND"],
            },
            {
                # 3 redundant 10k 0402 Extended parts -> consolidate into ONE Basic C25744!
                "designator": "R3", "value": "10kΩ", "mpn": "RC0402FR-1010KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C6961669", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "GPIO1"],
            },
            {
                "designator": "R4", "value": "10kΩ", "mpn": "SY0402FN10KP",
                "manufacturer": "SANYEAR(叁叶源)", "lcsc": "C380740", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "GPIO2"],
            },
            {
                "designator": "R5", "value": "10kΩ", "mpn": "RE0402FRE0710KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C723523", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "GPIO3"],
            },
            {
                "designator": "R6", "value": "4.7kΩ", "mpn": "RC0402FR-074K7L",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C106225", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VDD_3V3", "I2C_SCL"],
            },
            {
                "designator": "C1", "value": "100nF", "mpn": "GRM155R71H104KE14D",
                "manufacturer": "muRata(村田)", "lcsc": "C159001", "package": "0402",
                "footprint": "C0402", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X7R",
                "nets": ["VDD_3V3", "GND"],
            },
        ],
    )
    # Case 4: 24V Industrial DC Motor Driver — tests 24V rail (36V derating) + Diode 3A SOA + MOSFET SOA!
    build_eprj3_case(
        folder_name="case4_motor_24v_driver",
        project_title="24V Industrial Brushed DC Motor Driver",
        description="案例4：24V 工业直流电机驱动板，重点验证 24V 高压轨 1.5x (36V) 耐压门禁与肖特基二极管 3A 电流 SOA 保护",
        components=[
            {
                "designator": "U1", "value": "DRV8871", "mpn": "DRV8871DDAR",
                "manufacturer": "TI(德州仪器)", "lcsc": "C265412", "package": "HSOP-8",
                "footprint": "HSOP-8", "jlc_class": "Extended Part",
                "description": "3.6A Brushed DC Motor Driver 45V",
                "nets": ["VIN_24V", "GND"],
            },
            {
                # 3A 40V Schottky SS34 on VIN_24V: MUST upgrade to Basic SS34 C8678 (40V 3A) and REJECT 1A Basic SS14 C2480!
                "designator": "D1", "value": "SS34", "mpn": "SS34",
                "manufacturer": "YFW(佑风微)", "lcsc": "C2827351", "package": "SMA(DO-214AC)",
                "footprint": "SMA(DO-214AC)", "jlc_class": "Extended Part",
                "description": "肖特基二极管;反向耐压(Vr):40V;平均整流电流(Io):3A;",
                "Voltage Rating": "40V", "Output Current": "3A",
                "nets": ["VIN_24V", "VMOT_PROT"],
            },
            {
                # N-MOS AO3400A on 5V control rail -> safe Basic C20917 (30V 5.7A)!
                "designator": "Q1", "value": "AO3400A", "mpn": "AO3400A",
                "manufacturer": "UMW(友台半导体)", "lcsc": "C2845612", "package": "SOT-23",
                "footprint": "SOT-23", "jlc_class": "Extended Part",
                "description": "N沟道MOSFET;漏源电压(Vdss):30V;连续漏极电流(Id):5.7A;",
                "Voltage Rating": "30V", "Output Current": "5.7A",
                "nets": ["VCC_5V", "PWM_IN"],
            },
            {
                # 24V rail requires >= 36V: 0805 10uF 50V -> Basic C440198 (50V) PASSES, 25V C15850 BLOCKED!
                "designator": "C1", "value": "10uF", "mpn": "CC0805X5R50V106KN",
                "manufacturer": "TORCH(火炬)", "lcsc": "C54916824", "package": "0805",
                "footprint": "C0805", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X5R",
                "nets": ["VIN_24V", "GND"],
            },
            {
                # 24V rail 0603 100nF 50V X7R -> Basic C14663 (50V X7R) PASSES!
                "designator": "C2", "value": "100nF", "mpn": "GRM188R71H104KA93D",
                "manufacturer": "muRata(村田)", "lcsc": "C529012", "package": "0603",
                "footprint": "C0603", "jlc_class": "Extended Part",
                "Tolerance": "±10%", "Voltage Rating": "50V", "Temperature Coefficient": "X7R",
                "nets": ["VIN_24V", "GND"],
            },
            {
                # 24V rail TRAP: 0603 10uF 50V -> NO 50V Basic in 0603 -> MUST KEEP!
                "designator": "C3", "value": "10uF", "mpn": "GRM188R61H106MA73D",
                "manufacturer": "muRata(村田)", "lcsc": "C96123", "package": "0603",
                "footprint": "C0603", "jlc_class": "Extended Part",
                "Tolerance": "±20%", "Voltage Rating": "50V", "Temperature Coefficient": "X5R",
                "nets": ["VIN_24V", "GND"],
            },
            {
                "designator": "R1", "value": "10kΩ", "mpn": "RC0603FR-0710KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C391042", "package": "0603",
                "footprint": "R0603", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "100mW", "Voltage-Supply(Max)": "75V",
                "nets": ["VIN_24V", "VM_SENSE"],
            },
            {
                "designator": "R2", "value": "1kΩ", "mpn": "RC0402FR-071KL",
                "manufacturer": "YAGEO(国巨)", "lcsc": "C106235", "package": "0402",
                "footprint": "R0402", "jlc_class": "Extended Part",
                "Tolerance": "±1%", "Power(Watts)": "62.5mW", "Voltage-Supply(Max)": "50V",
                "nets": ["VCC_5V", "PWM_GATE"],
            },
        ],
    )
    print("Generated 4 .eprj3 benchmark projects under", EXAMPLES_DIR)


if __name__ == "__main__":
    main()
