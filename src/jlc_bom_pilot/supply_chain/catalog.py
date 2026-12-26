"""Unified LCSC / JLCPCB SMT part catalog.

Combines three complementary data layers:
1. Built-in verified snapshot (`builtin_catalog.json`, 63 real parts) — zero-latency deterministic CI baseline.
2. Live EasyEDA Pro CLI (`lceda-pro` `batchSearchDevices`) — authentic symbol/footprint/device UUIDs.
3. Live JLCPCB/LCSC price & stock API (`LivePriceStockClient`, 24h local disk cache) — real-time
   inventory counts, volume-tiered unit pricing, and Basic/Extended classification with seamless
   offline fallback.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.models import BomComponent, CatalogPart
from jlc_bom_pilot.supply_chain.cost_model import is_basic_class
from jlc_bom_pilot.supply_chain.electrical_rules import (
    extract_dielectric,
    is_fake_or_invalid_lcsc,
    normalize_package,
    parse_capacitance_farads,
    parse_current_a,
    parse_labeled_current_a,
    parse_labeled_voltage_v,
    parse_power_w,
    parse_resistance_ohms,
    parse_tolerance_pct,
    parse_voltage_v,
)
from jlc_bom_pilot.supply_chain.live_pricing import LivePriceQuote, LivePriceStockClient

BUILTIN_CATALOG_PATH = Path(__file__).parent / "builtin_catalog.json"

_DEFAULT_PRICE_BY_CLASS: dict[str, dict[str, float]] = {
    "Basic Part": {
        "resistor": 0.008,
        "capacitor": 0.025,
        "ldo": 0.45,
        "diode": 0.12,
        "mosfet": 0.18,
        "led": 0.05,
        "other": 0.10,
    },
    "Extended Part": {
        "resistor": 0.035,
        "capacitor": 0.12,
        "ldo": 0.65,
        "diode": 0.25,
        "mosfet": 0.35,
        "led": 0.12,
        "other": 0.30,
    },
}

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
    "usb",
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
)


_VOLTAGE_REF_OR_ZENER_HINTS = (
    "电压基准",
    "基准电压",
    "voltage reference",
    "vref",
    "ref30",
    "tl431",
    "lm4040",
    "adr50",
    "zener",
    "稳压管",
    "稳压二极管",
)


def _infer_category_from_attrs(attrs: dict[str, Any], desc: str, tags: list[str] | None = None) -> str:
    des = str(attrs.get("Designator", "")).upper()
    dl = f"{desc or ''} {' '.join(tags or [])}".lower()
    mpn = str(attrs.get("Manufacturer Part", "")).lower()

    if any(k in dl for k in _SPECIAL_NON_PASSIVE_HINTS):
        return "other"
    if any(k in dl for k in _VOLTAGE_REF_OR_ZENER_HINTS) or any(k in mpn for k in ("tl431", "lm4040", "ref30")):
        return "diode" if (des.startswith("D") or "zener" in dl or "稳压管" in dl or "稳压二极管" in dl) else "other"
    if attrs.get("Output Voltage") or "1117" in mpn or "稳压" in dl or "6206" in mpn or "ldo" in dl or "low drop out" in dl:
        return "ldo"
    if des.startswith("LED") or "发光二极管" in dl or ("led" in dl and "diode" not in dl and "led driver" not in dl):
        return "led"
    if des.startswith("C") or "mlcc" in dl or "ceramic capacitor" in dl or "贴片电容" in dl or "容值" in dl or "电容" in dl:
        if any(k in dl for k in _NON_MLCC_CAP_HINTS):
            return "other"
        return "capacitor"
    if des.startswith("R") or "chip resistor" in dl or "厚膜电阻" in dl or "贴片电阻" in dl or "阻值" in dl or "电阻" in dl:
        if any(k in dl for k in _NON_STANDARD_RESISTOR_HINTS):
            return "other"
        return "resistor"
    if des.startswith("Q") or "mosfet" in dl or "场效应" in dl or any(k in mpn for k in ("ao34", "si23", "2n7002", "bss138", "irlz")):
        if any(k in dl for k in _BJT_HINTS) or any(k in mpn for k in _BJT_HINTS):
            return "other"
        return "mosfet"
    if des.startswith("D") or "schottky" in dl or "switching diode" in dl or "二极管" in dl or any(k in mpn for k in ("ss14", "ss34", "1n4148", "b5819", "us1m", "es1j")):
        return "diode"
    return "other"


def _format_ohms(ohms: float) -> str:
    if ohms >= 1e6:
        v = ohms / 1e6
        return f"{v:g}MΩ"
    if ohms >= 1e3:
        v = ohms / 1e3
        return f"{v:g}kΩ"
    return f"{ohms:g}Ω"


def _format_farads(farads: float) -> str:
    if farads >= 1e-6:
        return f"{farads * 1e6:g}uF"
    if farads >= 1e-9:
        return f"{farads * 1e9:g}nF"
    return f"{farads * 1e12:g}pF"


def _quote_to_catalog_part(quote: LivePriceQuote) -> CatalogPart:
    """Convert a live jlcsearch / LCSC quote into a structured `CatalogPart` for the safety gate."""
    desc = quote.description or ""
    cat_hay = f"{quote.category} {quote.subcategory} {desc}".lower()
    mfr = quote.mfr or ""

    cat = "other"
    if any(k in cat_hay for k in _SPECIAL_NON_PASSIVE_HINTS):
        cat = "other"
    elif any(k in cat_hay for k in _VOLTAGE_REF_OR_ZENER_HINTS) or any(k in mfr.lower() for k in ("tl431", "lm4040", "ref30")):
        cat = "diode" if ("zener" in cat_hay or "稳压管" in cat_hay or "稳压二极管" in cat_hay) else "other"
    elif "ldo" in cat_hay or "low drop out" in cat_hay or ("linear" in cat_hay and "regulator" in cat_hay):
        cat = "ldo"
    elif "light emitting diode" in cat_hay or "leds" in cat_hay or "发光二极管" in cat_hay:
        cat = "led"
    elif "capacitor" in cat_hay or "mlcc" in cat_hay or "电容" in cat_hay or "容值" in cat_hay:
        cat = "other" if any(k in cat_hay for k in _NON_MLCC_CAP_HINTS) else "capacitor"
    elif "resistor" in cat_hay or "电阻" in cat_hay:
        cat = "other" if any(k in cat_hay for k in _NON_STANDARD_RESISTOR_HINTS) else "resistor"
    elif "mosfet" in cat_hay or "场效应" in cat_hay:
        cat = "other" if any(k in cat_hay for k in _BJT_HINTS) else "mosfet"
    elif "diode" in cat_hay or "schottky" in cat_hay or "rectifier" in cat_hay or "二极管" in cat_hay:
        cat = "diode"

    value = ""
    voltage_rating = ""
    tolerance = ""
    power_rating = ""
    dielectric = ""
    output_voltage = ""
    output_current = ""
    input_voltage_max = ""

    t_pct = parse_tolerance_pct(desc)
    if t_pct is not None:
        tolerance = f"±{t_pct:g}%"

    if cat == "resistor":
        r = parse_resistance_ohms(desc)
        if r is not None:
            value = _format_ohms(r)
        pw = parse_power_w(desc)
        if pw is not None:
            power_rating = f"{pw * 1000:g}mW" if pw < 1.0 else f"{pw:g}W"
        v = parse_voltage_v(desc)
        if v is not None:
            voltage_rating = f"{v:g}V"
    elif cat == "capacitor":
        c = parse_capacitance_farads(desc)
        if c is not None:
            value = _format_farads(c)
        v = parse_voltage_v(desc)
        if v is not None:
            voltage_rating = f"{v:g}V"
        d = extract_dielectric(desc)
        if d:
            dielectric = d
    elif cat == "ldo":
        # Extract output voltage from MPN suffix like AMS1117-3.3 or XC6206P332MR first
        m_mpn_v = re.search(r"[-_](\d+(?:\.\d+)?)\b", mfr)
        if m_mpn_v:
            v_out = float(m_mpn_v.group(1))
            if 0.8 <= v_out <= 15.0:
                output_voltage = f"{v_out:g}V"
                value = output_voltage
        if not output_voltage:
            vo = parse_labeled_voltage_v(desc, ("Output Voltage", "输出电压"))
            if vo is not None:
                output_voltage = f"{vo:g}V"
                value = output_voltage
        # LDO descriptions from jlcsearch list multiple voltages like "1.1V@(800mA) 15V 1A 3.3V"
        volts_found = [float(x) for x in re.findall(r"(?<!@)(?<!\()(\d+(?:\.\d+)?)\s*V(?![@\w])", desc)]
        if volts_found:
            max_v = max(volts_found)
            if max_v >= 5.0:
                input_voltage_max = f"{max_v:g}V"
        # Current rating (skip quiescent mA if larger A present)
        amps_found = [float(x) for x in re.findall(r"(?<!\()(\d+(?:\.\d+)?)\s*A(?![\w])", desc)]
        if amps_found:
            output_current = f"{max(amps_found):g}A"
        else:
            io = parse_labeled_current_a(desc, ("Output Current", "输出电流"))
            if io is not None:
                output_current = f"{io:g}A"
    elif cat in {"diode", "mosfet"}:
        v = parse_labeled_voltage_v(desc, ("反向耐压", "漏源电压", "Voltage"))
        if v is not None:
            voltage_rating = f"{v:g}V"
        i = parse_labeled_current_a(desc, ("平均整流电流", "连续漏极电流", "Current"))
        if i is None:
            i = parse_current_a(desc)
        if i is not None:
            output_current = f"{i:g}A"

    if quote.is_basic is True:
        jlc_cls = "Basic Part"
    elif quote.is_basic is False:
        jlc_cls = "Extended Part"
    else:
        jlc_cls = "Extended Part"

    status = "active" if quote.stock >= 100 else ("low_stock" if quote.stock > 0 else "out_of_stock")
    if is_fake_or_invalid_lcsc(quote.lcsc_part):
        status = "obsolete"

    return CatalogPart(
        lcsc_part=quote.lcsc_part,
        title=mfr or quote.lcsc_part,
        display_title=mfr or quote.lcsc_part,
        footprint_name=quote.package,
        package=quote.package,
        manufacturer=quote.manufacturer,
        manufacturer_part=mfr,
        jlc_part_class=jlc_cls,
        description=desc,
        value=value,
        tolerance=tolerance,
        voltage_rating=voltage_rating,
        power_rating=power_rating,
        dielectric=dielectric,
        output_voltage=output_voltage,
        output_current=output_current,
        input_voltage_max=input_voltage_max,
        category=cat,
        stock=quote.stock,
        unit_price_cny=quote.unit_price_cny,
        status=status,
        source=quote.source,
        price_tiers=quote.price_tiers,
        price_source=quote.source,
        price_checked_at=quote.price_checked_at,
    )


def _device_dict_to_catalog_part(dev: dict[str, Any], source: str = "live_lceda_cli") -> CatalogPart | None:
    attrs = dev.get("attributes") or {}
    lcsc = str(attrs.get("Supplier Part", "")).strip().upper()
    if not lcsc:
        return None
    desc = str(dev.get("description") or attrs.get("Description") or "")
    tags = dev.get("tags") if isinstance(dev.get("tags"), list) else []
    cat = _infer_category_from_attrs(attrs, desc, tags=tags)
    jlc_cls = str(attrs.get("JLCPCB Part Class") or "Extended Part")
    if jlc_cls == "基础库":
        jlc_cls = "Basic Part"
    elif jlc_cls == "扩展库":
        jlc_cls = "Extended Part"
    sym = dev.get("symbol") or {}
    fp = dev.get("footprint") or {}
    unit_price = _DEFAULT_PRICE_BY_CLASS.get(jlc_cls, _DEFAULT_PRICE_BY_CLASS["Extended Part"]).get(cat, 0.15)
    is_fake = is_fake_or_invalid_lcsc(lcsc)
    return CatalogPart(
        lcsc_part=lcsc,
        title=str(dev.get("title", "")),
        display_title=str(dev.get("displayTitle", "")),
        device_uuid=str(dev.get("uuid", "")),
        library_uuid="0819f05c4eef4c71ace90d822a990e87",
        symbol_uuid=str(sym.get("uuid", "")),
        footprint_uuid=str(fp.get("uuid", "")),
        footprint_name=str(fp.get("displayTitle", "")),
        package=str(attrs.get("Supplier Footprint", "")),
        manufacturer=str(attrs.get("Manufacturer", "")),
        manufacturer_part=str(attrs.get("Manufacturer Part", "")),
        jlc_part_class=jlc_cls,
        description=desc,
        datasheet=str(attrs.get("Datasheet", "")),
        value=str(attrs.get("Value") or attrs.get("Output Voltage") or ""),
        tolerance=str(attrs.get("Tolerance", "")),
        voltage_rating=str(attrs.get("Voltage Rating") or attrs.get("Voltage-Supply(Max)") or ""),
        power_rating=str(attrs.get("Power(Watts)", "")),
        dielectric=str(attrs.get("Temperature Coefficient", "")),
        output_voltage=str(attrs.get("Output Voltage", "")),
        output_current=str(attrs.get("Output Current", "")),
        dropout_voltage=str(attrs.get("Voltage Dropout", "")),
        input_voltage_max=str(attrs.get("Voltage - Supply", "")),
        category=cat,
        stock=0 if is_fake else (150000 if is_basic_class(jlc_cls) else 3500),
        unit_price_cny=unit_price,
        status="obsolete" if is_fake else "active",
        source=source,
        price_source="estimated_class_default",
        raw_attributes=attrs,
    )


def _merge_quote_into_part(part: CatalogPart, quote: LivePriceQuote) -> None:
    """Update an existing `CatalogPart` in place with live/cached stock, tiered prices, and Basic status."""
    part.stock = quote.stock
    part.unit_price_cny = quote.unit_price_cny
    if quote.price_tiers:
        part.price_tiers = quote.price_tiers
    part.price_source = quote.source
    if quote.price_checked_at:
        part.price_checked_at = quote.price_checked_at
    if quote.is_basic is True:
        part.jlc_part_class = "Basic Part"
    elif quote.is_basic is False:
        part.jlc_part_class = "Extended Part"
    if not is_fake_or_invalid_lcsc(part.lcsc_part):
        if quote.stock <= 0:
            part.status = "out_of_stock"
        elif quote.stock < 100:
            part.status = "low_stock"
        else:
            part.status = "active"
    if not part.manufacturer and quote.manufacturer:
        part.manufacturer = quote.manufacturer
    if not part.manufacturer_part and quote.mfr:
        part.manufacturer_part = quote.mfr
    if not part.description and quote.description:
        part.description = quote.description


class PartCatalog:
    """Unified LCSC/JLCPCB catalog supporting built-in snapshot, live `lceda-pro`, and live pricing API."""

    def __init__(
        self,
        eda_client: EasyEdaCliClient | None = None,
        use_live: bool = False,
        use_live_pricing: bool = False,
        pricing_client: LivePriceStockClient | None = None,
        snapshot_path: Path | None = None,
    ) -> None:
        self.eda_client = eda_client or EasyEdaCliClient()
        self.use_live = use_live
        self.use_live_pricing = use_live_pricing
        self.pricing_client = pricing_client or (LivePriceStockClient() if use_live_pricing else None)
        self.parts_by_lcsc: dict[str, CatalogPart] = {}
        self.last_pricing_stats: dict[str, Any] = {"enabled": False, "source": "builtin_snapshot"}
        self._load_snapshot(snapshot_path or BUILTIN_CATALOG_PATH)

    def _load_snapshot(self, path: Path) -> None:
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data.get("parts", []):
            part = CatalogPart(**row)
            self.parts_by_lcsc[part.lcsc_part.upper()] = part

    def get(self, lcsc_part: str) -> CatalogPart | None:
        return self.parts_by_lcsc.get((lcsc_part or "").strip().upper())

    def live_search_keywords(self, keywords: list[str], limit: int = 5) -> list[CatalogPart]:
        """Query live EasyEDA Pro system library via `batchSearchDevices` and merge into local cache."""
        if not keywords or not self.eda_client.is_available():
            return []
        queries = [{"wd": kw, "limit": limit} for kw in keywords[:100]]
        res = self.eda_client.batch_search_devices(queries)
        if not res.get("ok"):
            return []
        found: list[CatalogPart] = []
        for group in res.get("value", {}).get("groups", []):
            for dev in group.get("devices", []):
                part = _device_dict_to_catalog_part(dev, source="live_lceda_cli")
                if part is not None:
                    if part.lcsc_part not in self.parts_by_lcsc:
                        self.parts_by_lcsc[part.lcsc_part] = part
                    found.append(self.parts_by_lcsc[part.lcsc_part])
        return found

    def live_search_pricing_api(self, query: str, package: str = "", basic_only: bool = False, limit: int = 6) -> list[CatalogPart]:
        """Search jlcsearch live API and merge returned parts into the catalog."""
        client = self.pricing_client or LivePriceStockClient()
        quotes = client.search_candidates(query=query, package=package, basic_only=basic_only, limit=limit)
        out: list[CatalogPart] = []
        for q in quotes:
            existing = self.parts_by_lcsc.get(q.lcsc_part)
            if existing is not None:
                _merge_quote_into_part(existing, q)
                out.append(existing)
            else:
                part = _quote_to_catalog_part(q)
                self.parts_by_lcsc[part.lcsc_part] = part
                out.append(part)
        return out

    def build_search_query(self, comp: BomComponent, basic_only: bool = True) -> str:
        """Build a normalized EasyEDA `batchSearchDevices` keyword for a BOM component."""
        pkg = normalize_package(comp.package or comp.footprint_name)
        suffix = " 基础" if basic_only else ""
        if comp.component_category == "resistor":
            val = (comp.value or "").replace("Ω", "").strip()
            return f"{val} {pkg}{suffix}".strip()
        if comp.component_category == "capacitor":
            val = (comp.value or "").strip()
            return f"{val} {pkg}{suffix}".strip()
        if comp.component_category == "ldo":
            name = (comp.manufacturer_part or comp.name or comp.value).split("_")[0].strip()
            return f"{name}{suffix}".strip()
        base = (comp.manufacturer_part or comp.value or comp.name).split("_")[0].strip()
        return f"{base} {pkg}{suffix}".strip()

    def _build_jlcsearch_query(self, comp: BomComponent) -> tuple[str, str]:
        pkg = normalize_package(comp.package or comp.footprint_name)
        if comp.component_category == "resistor":
            r = parse_resistance_ohms(comp.value or comp.description)
            val = _format_ohms(r) if r is not None else (comp.value or "").strip()
            return val, pkg
        if comp.component_category == "capacitor":
            c = parse_capacitance_farads(comp.value or comp.description)
            val = _format_farads(c) if c is not None else (comp.value or "").strip()
            return val, pkg
        if comp.component_category == "ldo":
            base = (comp.manufacturer_part or comp.name or comp.value).split("_")[0].strip()
            return base, pkg
        base = (comp.manufacturer_part or comp.value or comp.name).split("_")[0].strip()
        return base, pkg

    def enrich_live_pricing(self, lcsc_codes: list[str]) -> dict[str, Any]:
        """Enrich specified LCSC codes with real-time/24h-cached JLCPCB stock & tiered prices."""
        if not self.use_live_pricing:
            self.last_pricing_stats = {"enabled": False, "source": "builtin_snapshot"}
            return self.last_pricing_stats

        client = self.pricing_client or LivePriceStockClient()
        self.pricing_client = client
        quotes, stats = client.fetch_batch(lcsc_codes)
        new_parts = 0
        updated_parts = 0
        for code, quote in quotes.items():
            existing = self.parts_by_lcsc.get(code)
            if existing is not None:
                _merge_quote_into_part(existing, quote)
                updated_parts += 1
            else:
                self.parts_by_lcsc[code] = _quote_to_catalog_part(quote)
                new_parts += 1

        if stats["live_jlcsearch_hits"] > 0 or stats["live_lcsc_fallback_hits"] > 0:
            effective_source = "live_jlc_api"
        elif stats["cache_hits"] > 0:
            effective_source = "cached_24h"
        else:
            effective_source = "builtin_snapshot_fallback"

        self.last_pricing_stats = {
            "enabled": True,
            "source": effective_source,
            "updated_parts": updated_parts,
            "new_parts_from_api": new_parts,
            **stats,
        }
        return self.last_pricing_stats

    def enrich_for_components(self, components: list[BomComponent]) -> dict[str, Any]:
        """Batch-fetch live EasyEDA Pro devices and/or live JLCPCB pricing & Basic candidates."""
        info: dict[str, Any] = {
            "live_queried": False,
            "queries": 0,
            "new_parts": 0,
            "live_pricing": {"enabled": False, "source": "builtin_snapshot"},
        }

        # Layer 1: Live EasyEDA Pro CLI search (gives official symbol/footprint UUIDs)
        if self.use_live and self.eda_client.is_available():
            keywords = sorted(
                {
                    self.build_search_query(c, basic_only=True)
                    for c in components
                    if c.component_category in {"resistor", "capacitor", "ldo", "diode", "mosfet", "led"}
                }
            )
            before = len(self.parts_by_lcsc)
            self.live_search_keywords(keywords, limit=4)
            info["live_queried"] = True
            info["queries"] = len(keywords)
            info["new_parts"] = len(self.parts_by_lcsc) - before

        # Layer 2: Live JLCPCB/LCSC real-time price & stock + parallel Basic candidate discovery
        if self.use_live_pricing:
            client = self.pricing_client or LivePriceStockClient()
            self.pricing_client = client

            # Only search for Basic replacement candidates for non-Basic / unlinked / risky optimizable parts
            specs_to_search: list[tuple[str, str]] = []
            seen_specs: set[tuple[str, str]] = set()
            for c in components:
                if c.component_category not in {"resistor", "capacitor", "ldo", "diode", "mosfet", "led"}:
                    continue
                cur = self.get(c.lcsc_part)
                cur_cls = cur.jlc_part_class if cur else c.jlc_part_class
                already_healthy_basic = (
                    is_basic_class(cur_cls)
                    and not is_fake_or_invalid_lcsc(c.lcsc_part)
                    and (cur is None or cur.stock > 0)
                )
                if already_healthy_basic:
                    continue
                local_cands = self.find_candidates(c, max_results=6)
                has_local_basic = any(is_basic_class(p.jlc_part_class) and p.stock > 0 for p in local_cands)
                if not has_local_basic:
                    q_text, pkg = self._build_jlcsearch_query(c)
                    spec_key = (q_text.lower(), pkg.upper())
                    if q_text and spec_key not in seen_specs and len(specs_to_search) < 25:
                        seen_specs.add(spec_key)
                        specs_to_search.append((q_text, pkg))

            if specs_to_search:
                found_quotes = client.search_candidates_batch(specs_to_search, basic_only=True, limit=4)
                for q in found_quotes:
                    existing = self.parts_by_lcsc.get(q.lcsc_part)
                    if existing is not None:
                        _merge_quote_into_part(existing, q)
                    else:
                        self.parts_by_lcsc[q.lcsc_part] = _quote_to_catalog_part(q)

            # Batch-refresh pricing & stock for all BOM LCSC codes AND matching candidates of optimizable parts
            codes_to_price: set[str] = set()
            for c in components:
                if c.lcsc_part and not is_fake_or_invalid_lcsc(c.lcsc_part):
                    codes_to_price.add(c.lcsc_part.strip().upper())
                if not is_basic_class(c.jlc_part_class):
                    for cand in self.find_candidates(c, max_results=6):
                        if not is_fake_or_invalid_lcsc(cand.lcsc_part):
                            codes_to_price.add(cand.lcsc_part.strip().upper())

            pricing_stats = self.enrich_live_pricing(sorted(codes_to_price))
            pricing_stats["basic_candidate_searches"] = len(specs_to_search)
            info["live_pricing"] = pricing_stats

        return info

    def find_candidates(self, comp: BomComponent, max_results: int = 6) -> list[CatalogPart]:
        """Return ranked candidate replacements (Basic Parts prioritized) for a component."""
        orig_pkg = normalize_package(comp.package or comp.footprint_name)
        cat = comp.component_category
        candidates: list[CatalogPart] = []

        if cat in {"other", "ic", "inductor"}:
            # Never pair arbitrary unrelated ICs/connectors/switches merely sharing "SMD" package
            return []

        for part in self.parts_by_lcsc.values():
            if part.lcsc_part.upper() == (comp.lcsc_part or "").upper():
                continue
            if part.category != cat:
                continue
            cand_pkg = normalize_package(part.package or part.footprint_name)
            if orig_pkg and cand_pkg and orig_pkg != cand_pkg:
                continue

            if cat == "resistor":
                r1 = parse_resistance_ohms(comp.value or comp.description)
                r2 = parse_resistance_ohms(part.value or part.description)
                if r1 is None or r2 is None or not math.isclose(r1, r2, rel_tol=1e-3):
                    continue
            elif cat == "capacitor":
                c1 = parse_capacitance_farads(comp.value or comp.description)
                c2 = parse_capacitance_farads(part.value or part.description)
                if c1 is None or c2 is None or not math.isclose(c1, c2, rel_tol=1e-3):
                    continue
            elif cat == "ldo":
                v1 = parse_labeled_voltage_v(comp.output_voltage or comp.value or comp.description, ("输出电压", "Output Voltage"))
                v2 = parse_labeled_voltage_v(part.output_voltage or part.value or part.description, ("输出电压", "Output Voltage"))
                if v1 is None or v2 is None or not math.isclose(v1, v2, rel_tol=1e-2):
                    continue
            elif cat == "diode":
                # Keep all same-package diodes in candidate pool so R09_SEMICONDUCTOR_SOA evaluates Vr/If explicitly
                pass
            elif cat == "mosfet":
                base = (comp.manufacturer_part or comp.name or comp.value).upper()[:4]
                cand_base = (part.manufacturer_part or part.display_title).upper()
                if base and base not in cand_base:
                    continue

            candidates.append(part)

        # Rank: valid Basic Part > higher voltage rating > lower unit price > higher stock
        def sort_key(p: CatalogPart) -> tuple[int, int, float, float]:
            basic_rank = 0 if is_basic_class(p.jlc_part_class) else 1
            active_rank = 0 if (p.status == "active" and p.stock > 0 and not is_fake_or_invalid_lcsc(p.lcsc_part)) else 1
            v_rating = parse_voltage_v(p.voltage_rating) or 0.0
            return (active_rank, basic_rank, p.unit_price_cny, -v_rating)

        candidates.sort(key=sort_key)
        return candidates[:max_results]
