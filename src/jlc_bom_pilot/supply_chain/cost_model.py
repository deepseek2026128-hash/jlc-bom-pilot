"""JLCPCB / 嘉立创 SMT cost accounting engine (Basic vs Extended feeder fees + component cost)."""

from __future__ import annotations

from collections import defaultdict
import math

from jlc_bom_pilot.models import BomComponent, CatalogPart, CostBreakdown
from jlc_bom_pilot.supply_chain.electrical_rules import (
    is_fake_or_invalid_lcsc,
    normalize_package,
    parse_capacitance_farads,
    parse_resistance_ohms,
    parse_voltage_v,
)

DEFAULT_EXTENDED_FEEDER_FEE_CNY = 20.0  # 嘉立创国内 SMT 扩展库换料费基准 (¥20/种)
DEFAULT_UNKNOWN_UNIT_PRICE_CNY = 0.20


def is_basic_class(part_class: str) -> bool:
    c = (part_class or "").strip().lower()
    return c in {"basic part", "basic", "standard", "基础库"}


def compute_cost_breakdown(
    components: list[BomComponent],
    catalog_by_lcsc: dict[str, CatalogPart],
    board_qty: int = 5,
    feeder_fee_per_extended_cny: float = DEFAULT_EXTENDED_FEEDER_FEE_CNY,
) -> CostBreakdown:
    """Compute quantified SMT feeder fee, component BOM cost, Basic coverage, and stock risks."""
    if board_qty < 1:
        raise ValueError(f"board_qty must be >= 1, got {board_qty!r}")
    if not math.isfinite(feeder_fee_per_extended_cny) or feeder_fee_per_extended_cny < 0:
        raise ValueError(f"feeder_fee_per_extended_cny must be finite and >= 0, got {feeder_fee_per_extended_cny!r}")
    total = len(components)
    basic_lines = 0
    extended_lines = 0
    unknown_or_fake = 0
    out_of_stock = 0
    comp_cost = 0.0

    unique_basic: set[str] = set()
    unique_extended: set[str] = set()
    unique_all: set[str] = set()

    # Pre-count per-part quantities across the board so tiered volume price breaks apply accurately
    counts_by_lcsc: dict[str, int] = defaultdict(int)
    for comp in components:
        code = (comp.lcsc_part or "").strip().upper()
        if code:
            counts_by_lcsc[code] += 1

    for comp in components:
        lcsc = (comp.lcsc_part or "").strip().upper()
        cat_part = catalog_by_lcsc.get(lcsc)
        part_class = cat_part.jlc_part_class if cat_part else comp.jlc_part_class

        part_key = lcsc if lcsc else f"UNLINKED:{comp.designator}"
        unique_all.add(part_key)

        if is_fake_or_invalid_lcsc(lcsc):
            unknown_or_fake += 1
            extended_lines += 1
            unique_extended.add(part_key)
        else:
            if is_basic_class(part_class):
                basic_lines += 1
                unique_basic.add(part_key)
            else:
                extended_lines += 1
                unique_extended.add(part_key)
            if cat_part and (cat_part.stock <= 0 or cat_part.status in {"out_of_stock", "obsolete"}):
                out_of_stock += 1

        if cat_part is not None:
            total_part_qty = max(1, counts_by_lcsc.get(lcsc, 1) * board_qty)
            unit_price = cat_part.unit_price_for_qty(total_part_qty)
        else:
            unit_price = DEFAULT_UNKNOWN_UNIT_PRICE_CNY
        comp_cost += unit_price * board_qty

    smt_feeder_fee = round(len(unique_extended) * feeder_fee_per_extended_cny, 2)
    comp_cost = round(comp_cost, 2)
    total_est = round(smt_feeder_fee + comp_cost, 2)
    coverage = round((basic_lines / total * 100.0) if total > 0 else 0.0, 2)

    return CostBreakdown(
        board_qty=board_qty,
        total_bom_components=total,
        unique_part_count=len(unique_all),
        basic_component_count=basic_lines,
        extended_component_count=extended_lines,
        unknown_or_fake_count=unknown_or_fake,
        out_of_stock_count=out_of_stock,
        basic_coverage_pct=coverage,
        unique_basic_count=len(unique_basic),
        unique_extended_count=len(unique_extended),
        feeder_fee_per_extended_cny=feeder_fee_per_extended_cny,
        smt_feeder_fee_cny=smt_feeder_fee,
        component_cost_cny=comp_cost,
        total_estimated_cny=total_est,
    )


def _canonical_value_key(comp: BomComponent) -> str:
    cat = comp.component_category
    if cat == "resistor":
        r = parse_resistance_ohms(comp.value or comp.description)
        if r is not None:
            return f"R:{r:.6g}"
    elif cat == "capacitor":
        c = parse_capacitance_farads(comp.value or comp.description)
        if c is not None:
            return f"C:{c:.6g}"
    elif cat == "ldo":
        v = parse_voltage_v(comp.output_voltage or comp.value or comp.description)
        if v is not None:
            return f"LDO:{v:.4g}V"
    return (comp.value or comp.name or "").strip().lower()


def find_consolidation_groups(components: list[BomComponent]) -> list[dict[str, object]]:
    """Identify redundant BOM lines with identical canonical `(category, value, package)` but different LCSC codes."""
    groups: dict[tuple[str, str, str], list[BomComponent]] = defaultdict(list)
    for c in components:
        if c.component_category in {"resistor", "capacitor", "ldo", "diode", "mosfet"}:
            canon_val = _canonical_value_key(c)
            pkg = normalize_package(c.package or c.footprint_name)
            if not canon_val or not pkg:
                continue
            key = (c.component_category, canon_val, pkg)
            groups[key].append(c)

    redundant: list[dict[str, object]] = []
    for (cat, _canon_val, pkg), items in groups.items():
        lcsc_set = sorted({(i.lcsc_part or "").upper() for i in items if i.lcsc_part})
        if len(lcsc_set) > 1:
            redundant.append(
                {
                    "category": cat,
                    "value": items[0].value,
                    "package": pkg,
                    "distinct_lcsc_codes": lcsc_set,
                    "designators": [i.designator for i in items],
                }
            )
    return redundant
