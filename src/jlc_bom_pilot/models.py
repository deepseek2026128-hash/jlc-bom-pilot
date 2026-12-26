"""Core typed data models for JLC-BOM-Pilot."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
from typing import Any


@dataclass
class OptimizationPolicy:
    """Configurable engineering guardrails for BOM optimization (CLI flags or .jlc-bom-pilot.json)."""

    rail_derating_factor: float = 1.5
    min_stock: int = 100
    feeder_fee_cny: float = 20.0
    locked_designators: list[str] = field(default_factory=list)
    protected_net_prefixes: list[str] = field(default_factory=lambda: ["VREF_", "RF_", "ANT_"])

    def __post_init__(self) -> None:
        if not math.isfinite(self.rail_derating_factor) or self.rail_derating_factor < 1.0:
            raise ValueError(f"rail_derating_factor must be finite and >= 1.0, got {self.rail_derating_factor!r}")
        if self.min_stock < 0:
            raise ValueError(f"min_stock must be >= 0, got {self.min_stock!r}")
        if not math.isfinite(self.feeder_fee_cny) or self.feeder_fee_cny < 0:
            raise ValueError(f"feeder_fee_cny must be finite and >= 0, got {self.feeder_fee_cny!r}")

    def is_designator_locked(self, designator: str) -> bool:
        des = (designator or "").strip().upper()
        return any(des == x.strip().upper() for x in self.locked_designators if x.strip())

    def matched_protected_net(self, nets: list[str]) -> str | None:
        prefixes = [p.strip().upper() for p in self.protected_net_prefixes if p.strip()]
        for net in nets:
            nu = net.strip().upper()
            for pref in prefixes:
                if nu.startswith(pref):
                    return net
        return None

    @classmethod
    def load_from_project(cls, project_dir: str | Path) -> "OptimizationPolicy":
        p = Path(project_dir).resolve()
        if p.is_file():
            p = p.parent
        cfg_path = p / ".jlc-bom-pilot.json"
        if not cfg_path.exists():
            return cls()
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid policy file {cfg_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Policy file {cfg_path} must contain a JSON object")
        locked = data.get("locked_designators", [])
        prefixes = data.get("protected_net_prefixes", ["VREF_", "RF_", "ANT_"])
        if not isinstance(locked, list) or not isinstance(prefixes, list):
            raise ValueError(f"Policy file {cfg_path}: locked_designators and protected_net_prefixes must be lists")
        try:
            return cls(
                rail_derating_factor=float(data.get("rail_derating_factor", 1.5)),
                min_stock=int(data.get("min_stock", 100)),
                feeder_fee_cny=float(data.get("feeder_fee_cny", 20.0)),
                locked_designators=[str(x) for x in locked],
                protected_net_prefixes=[str(x) for x in prefixes],
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid policy settings in {cfg_path}: {exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Eprj3Record:
    """Single log-document line in EasyEDA Pro V3 format."""

    rec_type: str
    rec_id: str | None
    ticket: int
    payload: Any
    line_no: int
    raw_outer: dict[str, Any] = field(default_factory=dict)
    deleted: bool = False


@dataclass
class BomComponent:
    """A physical BOM component extracted from a .eprj3 schematic sheet."""

    primitive_id: str
    unique_id: str
    designator: str
    sheet_path: str
    doc_uuid: str
    name: str
    value: str
    package: str
    footprint_name: str
    lcsc_part: str
    manufacturer: str
    manufacturer_part: str
    jlc_part_class: str  # "Basic Part" | "Extended Part" | "Unknown"
    description: str = ""
    datasheet: str = ""
    device_uuid: str = ""
    symbol_uuid: str = ""
    footprint_uuid: str = ""
    add_into_bom: bool = True
    convert_to_pcb: bool = True
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    connected_nets: list[str] = field(default_factory=list)
    inferred_rail_voltage: float | None = None
    tolerance: str = ""
    voltage_rating: str = ""
    power_rating: str = ""
    dielectric: str = ""
    output_voltage: str = ""
    output_current: str = ""
    dropout_voltage: str = ""
    input_voltage_max: str = ""
    component_category: str = "other"  # resistor | capacitor | ldo | diode | mosfet | led | ic | other
    raw_attrs: dict[str, str] = field(default_factory=dict)
    attr_record_ids: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CatalogPart:
    """Candidate part from EasyEDA Pro system library (LCSC / JLCPCB SMT)."""

    lcsc_part: str
    title: str
    display_title: str
    device_uuid: str = ""
    library_uuid: str = "0819f05c4eef4c71ace90d822a990e87"
    symbol_uuid: str = ""
    footprint_uuid: str = ""
    footprint_name: str = ""
    package: str = ""
    manufacturer: str = ""
    manufacturer_part: str = ""
    jlc_part_class: str = "Extended Part"  # "Basic Part" | "Extended Part"
    description: str = ""
    datasheet: str = ""
    value: str = ""
    tolerance: str = ""
    voltage_rating: str = ""
    power_rating: str = ""
    dielectric: str = ""
    output_voltage: str = ""
    output_current: str = ""
    dropout_voltage: str = ""
    input_voltage_max: str = ""
    category: str = "other"
    stock: int = 10000
    unit_price_cny: float = 0.05
    status: str = "active"  # active | low_stock | out_of_stock | obsolete
    source: str = "builtin_snapshot"  # live_lceda_cli | live_jlcsearch | builtin_snapshot
    price_tiers: list[dict[str, Any]] = field(default_factory=list)
    price_source: str = "builtin_snapshot"  # live_jlcsearch | live_lcsc_api | cached_24h | builtin_snapshot
    price_checked_at: str = ""
    raw_attributes: dict[str, Any] = field(default_factory=dict)

    def unit_price_for_qty(self, total_qty: int) -> float:
        """Return applicable volume-break unit price (CNY) for `total_qty` pieces."""
        fallback = float(self.unit_price_cny) if (math.isfinite(self.unit_price_cny) and self.unit_price_cny >= 0) else 0.0
        if not self.price_tiers:
            return fallback
        qty = max(1, int(total_qty))
        valid_tiers: list[tuple[int, float]] = []
        for tier in self.price_tiers:
            if not isinstance(tier, dict):
                continue
            try:
                mq = max(1, int(tier.get("min_qty", 1)))
                val = float(tier["unit_price_cny"])
            except (KeyError, ValueError, TypeError):
                continue
            if math.isfinite(val) and val >= 0:
                valid_tiers.append((mq, val))
        if not valid_tiers:
            return fallback
        valid_tiers.sort(key=lambda pair: pair[0])
        chosen_price = valid_tiers[0][1]
        for mq, val in valid_tiers:
            if mq <= qty:
                chosen_price = val
            else:
                break
        return chosen_price

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SafetyCheckResult:
    """Result of deterministic electrical & supply-chain safety verification."""

    passed: bool
    hard_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked_rules: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SupplyChainHealthScore:
    """Deterministic 0-100 supply-chain resilience & manufacturability score (Grade A-F)."""

    score: float
    grade: str
    basic_score: float
    risk_free_score: float
    stock_score: float
    avl_redundancy_score: float
    safety_score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReplacementProposal:
    """Agent decision for one BOM component."""

    designator: str
    unique_id: str
    primitive_id: str
    action: str  # "replace" | "consolidate" | "keep" | "flag_manual"
    original_lcsc: str
    original_class: str
    original_package: str
    original_value: str
    doc_uuid: str = ""
    target_part: CatalogPart | None = None
    alternate_parts: list[CatalogPart] = field(default_factory=list)
    breakeven_qty: int | None = None
    net_savings_at_qty_cny: float | None = None
    reason: str = ""
    safety: SafetyCheckResult = field(default_factory=lambda: SafetyCheckResult(passed=True))
    rejected_candidates: list[dict[str, Any]] = field(default_factory=list)
    llm_provider: str = "deterministic"
    llm_model: str = "rule-engine"
    retry_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


@dataclass
class CostBreakdown:
    """Quantified JLCPCB SMT & BOM cost analysis."""

    board_qty: int
    total_bom_components: int
    unique_part_count: int
    basic_component_count: int
    extended_component_count: int
    unknown_or_fake_count: int
    out_of_stock_count: int
    basic_coverage_pct: float
    unique_basic_count: int
    unique_extended_count: int
    feeder_fee_per_extended_cny: float
    smt_feeder_fee_cny: float
    component_cost_cny: float
    total_estimated_cny: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationCheck:
    """Outcome of one validation gate."""

    name: str
    passed: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationReport:
    """Combined post-write verification report."""

    passed: bool
    rolled_back: bool = False
    backup_dir: str | None = None
    checks: list[ValidationCheck] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OptimizationResult:
    """Full end-to-end result of auditing, planning, optionally applying, and verifying BOM optimization."""

    project_dir: str
    mode: str
    provider: str
    model: str
    applied: bool
    cost_before: CostBreakdown
    cost_after: CostBreakdown
    savings_cny: float
    feeder_fee_saved_cny: float
    basic_coverage_delta_pct: float
    strategy: str = "auto"
    health_before: SupplyChainHealthScore | None = None
    health_after: SupplyChainHealthScore | None = None
    cross_package_hints: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[ReplacementProposal] = field(default_factory=list)
    risks_detected: list[dict[str, Any]] = field(default_factory=list)
    verification: VerificationReport | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    pricing_summary: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
