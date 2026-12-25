"""Dual-source LCSC / JLCPCB SMT part catalog (live lceda-pro CLI + built-in real snapshot)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.models import BomComponent, CatalogPart
from jlc_bom_pilot.supply_chain.cost_model import is_basic_class
from jlc_bom_pilot.supply_chain.electrical_rules import (
    is_fake_or_invalid_lcsc,
    normalize_package,
    parse_capacitance_farads,
    parse_resistance_ohms,
    parse_voltage_v,
)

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


def _infer_category_from_attrs(attrs: dict[str, Any], desc: str) -> str:
    des = str(attrs.get("Designator", "")).upper()
    dl = (desc or "").lower()
    mpn = str(attrs.get("Manufacturer Part", "")).lower()
    if attrs.get("Output Voltage") or "1117" in mpn or "稳压" in dl or "6206" in mpn:
        return "ldo"
    if des.startswith("R") or "电阻" in dl:
        return "resistor"
    if des.startswith("C") or "容值" in dl:
        return "capacitor"
    if des.startswith("LED") or "发光" in dl:
        return "led"
    if des.startswith("D") or "二极管" in dl or any(k in mpn for k in ("ss14", "ss34", "1n4148", "b5819", "us1m", "es1j")):
        return "diode"
    if des.startswith("Q") or "mos" in dl or any(k in mpn for k in ("ao34", "si23", "2n7002", "bss138", "irlz")):
        return "mosfet"
    return "other"


def _device_dict_to_catalog_part(dev: dict[str, Any], source: str = "live_lceda_cli") -> CatalogPart | None:
    attrs = dev.get("attributes") or {}
    lcsc = str(attrs.get("Supplier Part", "")).strip().upper()
    if not lcsc:
        return None
    desc = str(dev.get("description") or attrs.get("Description") or "")
    cat = _infer_category_from_attrs(attrs, desc)
    jlc_cls = str(attrs.get("JLCPCB Part Class") or "Extended Part")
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
        raw_attributes=attrs,
    )


class PartCatalog:
    """Unified LCSC/JLCPCB catalog supporting built-in real snapshot and live `lceda-pro` enrichment."""

    def __init__(
        self,
        eda_client: EasyEdaCliClient | None = None,
        use_live: bool = False,
        snapshot_path: Path | None = None,
    ) -> None:
        self.eda_client = eda_client or EasyEdaCliClient()
        self.use_live = use_live
        self.parts_by_lcsc: dict[str, CatalogPart] = {}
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
                    # Do not overwrite curated stock/price if already present in snapshot unless new
                    if part.lcsc_part not in self.parts_by_lcsc:
                        self.parts_by_lcsc[part.lcsc_part] = part
                    found.append(self.parts_by_lcsc[part.lcsc_part])
        return found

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

    def enrich_for_components(self, components: list[BomComponent]) -> dict[str, Any]:
        """Batch-fetch live Basic candidates from EasyEDA Pro for all Extended/risky components."""
        if not self.use_live or not self.eda_client.is_available():
            return {"live_queried": False, "queries": 0, "new_parts": 0}
        keywords = sorted(
            {
                self.build_search_query(c, basic_only=True)
                for c in components
                if c.component_category in {"resistor", "capacitor", "ldo", "diode", "mosfet", "led"}
            }
        )
        before = len(self.parts_by_lcsc)
        self.live_search_keywords(keywords, limit=4)
        return {
            "live_queried": True,
            "queries": len(keywords),
            "new_parts": len(self.parts_by_lcsc) - before,
        }

    def find_candidates(self, comp: BomComponent, max_results: int = 6) -> list[CatalogPart]:
        """Return ranked candidate replacements (Basic Parts prioritized) for a component."""
        orig_pkg = normalize_package(comp.package or comp.footprint_name)
        cat = comp.component_category
        candidates: list[CatalogPart] = []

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
                v1 = parse_voltage_v(comp.output_voltage or comp.value or comp.description)
                v2 = parse_voltage_v(part.output_voltage or part.value or part.description)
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
