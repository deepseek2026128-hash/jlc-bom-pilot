"""JLCPCB / 嘉立创 SMT cost accounting engine (Basic vs Extended feeder fees + component cost)."""

from __future__ import annotations

from collections import defaultdict
import math
from typing import Any

from jlc_bom_pilot.models import (
    BomComponent,
    CatalogPart,
    CostBreakdown,
    ReplacementProposal,
    SupplyChainHealthScore,
)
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


def _unit_price_safe(part: CatalogPart | None, total_pieces: int) -> float:
    if part is None:
        return DEFAULT_UNKNOWN_UNIT_PRICE_CNY
    price = part.unit_price_for_qty(total_pieces)
    if not math.isfinite(price) or price < 0:
        return DEFAULT_UNKNOWN_UNIT_PRICE_CNY
    return float(price)


def evaluate_group_economics(
    group_count_per_board: int,
    orig_part: CatalogPart | None,
    cand_part: CatalogPart,
    board_qty: int,
    feeder_fee_cny: float = DEFAULT_EXTENDED_FEEDER_FEE_CNY,
    orig_is_basic: bool = False,
) -> dict[str, Any]:
    """Evaluate exact net cost savings and volume breakeven point for swapping one part group.

    Accounts for both the one-time SMT extended feeder fee (`feeder_fee_cny`) and piecewise
    tiered volume unit pricing (`unit_price_for_qty`) across `group_count_per_board * board_qty`.
    """
    n = max(1, int(group_count_per_board))
    qty = max(1, int(board_qty))
    feeder_saved = (
        float(feeder_fee_cny)
        if (not orig_is_basic and is_basic_class(cand_part.jlc_part_class) and feeder_fee_cny > 0)
        else 0.0
    )

    total_pcs = n * qty
    orig_unit = _unit_price_safe(orig_part, total_pcs)
    cand_unit = _unit_price_safe(cand_part, total_pcs)
    unit_cost_delta = (cand_unit - orig_unit) * total_pcs
    net_savings = feeder_saved - unit_cost_delta

    # Compute exact smallest board_qty >= 1 where swapping ceases to be profitable (net < 0)
    breakeven_qty: int | None = None
    if feeder_saved > 0:
        # Collect all piecewise tier boundary board quantities from both parts
        tier_pcs: set[int] = {1}
        for p in (orig_part, cand_part):
            if p is not None and p.price_tiers:
                for tier in p.price_tiers:
                    try:
                        mq = max(1, int(tier.get("min_qty", 1)))
                        tier_pcs.add(mq)
                    except (TypeError, ValueError):
                        pass
        boundary_boards = sorted({max(1, math.ceil(pc / n)) for pc in tier_pcs})
        # Check every piecewise-constant interval [b_start, b_end]
        for idx, b_start in enumerate(boundary_boards):
            b_end = (boundary_boards[idx + 1] - 1) if (idx + 1 < len(boundary_boards)) else 10_000_000
            if b_start > b_end:
                continue
            p_orig = _unit_price_safe(orig_part, n * b_start)
            p_cand = _unit_price_safe(cand_part, n * b_start)
            diff = p_cand - p_orig
            if diff <= 1e-12:
                continue
            # Need diff * n * q > feeder_saved  =>  q > feeder_saved / (diff * n)
            q_cross = int(math.floor(feeder_saved / (diff * n))) + 1
            q_check = max(b_start, q_cross)
            if q_check <= b_end:
                # Verify exact net at q_check (handles tier edge rounding)
                net_at_q = feeder_saved - (
                    _unit_price_safe(cand_part, n * q_check) - _unit_price_safe(orig_part, n * q_check)
                ) * n * q_check
                if net_at_q < -1e-9:
                    breakeven_qty = q_check
                    break

    return {
        "group_count_per_board": n,
        "board_qty": qty,
        "orig_unit_price_cny": round(orig_unit, 6),
        "cand_unit_price_cny": round(cand_unit, 6),
        "feeder_saved_cny": round(feeder_saved, 2),
        "unit_cost_delta_cny": round(unit_cost_delta, 2),
        "net_savings_cny": round(net_savings, 2),
        "breakeven_qty": breakeven_qty,
    }


def _score_to_grade(score: float) -> str:
    if score >= 90.0:
        return "A"
    if score >= 80.0:
        return "B"
    if score >= 70.0:
        return "C"
    if score >= 60.0:
        return "D"
    return "F"


def compute_health_score(
    components: list[BomComponent],
    catalog_by_lcsc: dict[str, CatalogPart],
    proposals: list[ReplacementProposal] | None = None,
    rail_derating_factor: float = 1.5,
) -> SupplyChainHealthScore:
    """Compute a transparent 0-100 BOM supply-chain health & resilience score (Grade A-F).

    Sub-scores:
    - Basic Part Coverage (0-30)
    - Zero Fake/Unlinked/OOS Risk (0-25)
    - Inventory Stock Depth (0-20)
    - Verified Second-Source AVL Redundancy (0-15)
    - Electrical Derating & Safety Compliance (0-10)
    """
    total = len(components)
    if total == 0:
        return SupplyChainHealthScore(
            score=100.0,
            grade="A",
            basic_score=30.0,
            risk_free_score=25.0,
            stock_score=20.0,
            avl_redundancy_score=15.0,
            safety_score=10.0,
        )

    prop_by_doc_prim: dict[tuple[str, str], ReplacementProposal] = {}
    prop_by_prim: dict[str, ReplacementProposal] = {}
    if proposals:
        for p in proposals:
            if p.doc_uuid:
                prop_by_doc_prim[(p.doc_uuid, p.primitive_id)] = p
            prop_by_prim[p.primitive_id] = p

    basic_count = 0
    bad_count = 0
    stock_pts = 0.0
    avl_pts = 0.0
    avl_eligible = 0
    safety_penalties = 0.0

    for comp in components:
        lcsc = (comp.lcsc_part or "").strip().upper()
        cat_part = catalog_by_lcsc.get(lcsc)
        part_class = cat_part.jlc_part_class if cat_part else comp.jlc_part_class
        is_fake = is_fake_or_invalid_lcsc(lcsc)
        is_oos = bool(cat_part and (cat_part.stock <= 0 or cat_part.status in {"out_of_stock", "obsolete"}))

        if is_fake or is_oos:
            bad_count += 1
        elif is_basic_class(part_class):
            basic_count += 1

        # Inventory depth scoring
        if is_fake or is_oos:
            stock_pts += 0.0
        elif cat_part is None:
            stock_pts += 0.65
        elif cat_part.stock >= 10000:
            stock_pts += 1.0
        elif cat_part.stock >= 1000:
            stock_pts += 0.85
        elif cat_part.stock >= 100:
            stock_pts += 0.60
        else:
            stock_pts += 0.25

        # AVL redundancy scoring (for standard substitutable categories)
        if comp.component_category in {"resistor", "capacitor", "ldo", "diode", "mosfet", "led"}:
            avl_eligible += 1
            if proposals is not None:
                prop = prop_by_doc_prim.get((comp.doc_uuid, comp.primitive_id)) or prop_by_prim.get(comp.primitive_id)
                alt_cnt = len(prop.alternate_parts) if prop else 0
                if alt_cnt >= 2:
                    avl_pts += 1.0
                elif alt_cnt == 1:
                    avl_pts += 0.75

        # Electrical safety / rail derating check on capacitors
        if comp.component_category == "capacitor" and comp.inferred_rail_voltage and comp.inferred_rail_voltage > 0:
            v_str = comp.voltage_rating or (cat_part.voltage_rating if cat_part else "")
            v_rated = parse_voltage_v(v_str)
            if v_rated is not None and v_rated + 1e-6 < comp.inferred_rail_voltage * rail_derating_factor:
                safety_penalties += 2.5

    basic_score = round(30.0 * (basic_count / total), 2)
    bad_ratio = bad_count / total
    risk_raw = 25.0 * ((1.0 - bad_ratio) ** 2) - (2.0 if bad_count > 0 else 0.0)
    risk_free_score = round(max(0.0, min(25.0, risk_raw)), 2)
    stock_score = round(20.0 * (stock_pts / total), 2)
    if proposals is None:
        avl_redundancy_score = 0.0
    elif avl_eligible == 0:
        avl_redundancy_score = 15.0
    else:
        avl_redundancy_score = round(15.0 * (avl_pts / avl_eligible), 2)
    safety_score = round(max(0.0, min(10.0, 10.0 - safety_penalties)), 2)

    total_score = round(
        max(0.0, min(100.0, basic_score + risk_free_score + stock_score + avl_redundancy_score + safety_score)),
        1,
    )
    return SupplyChainHealthScore(
        score=total_score,
        grade=_score_to_grade(total_score),
        basic_score=basic_score,
        risk_free_score=risk_free_score,
        stock_score=stock_score,
        avl_redundancy_score=avl_redundancy_score,
        safety_score=safety_score,
    )
