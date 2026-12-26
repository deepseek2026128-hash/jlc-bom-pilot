"""JLC-BOM-Pilot core Agent orchestrator.

Implements the full closed loop:
1. Parse `.eprj3` schematic & infer circuit net/rail-voltage context
2. Compute SMT cost breakdown & detect supply-chain risks (Extended, OOS, C99 fake, duplicates)
3. Retrieve candidate parts (live `lceda-pro` CLI or offline verified snapshot)
4. Plan optimal replacements via LLM (or deterministic baseline)
5. Enforce Deterministic Electrical Safety Gate + ReAct self-correction retries
6. Optionally apply incremental `.eprj3` patch with snapshot backup, dual-gate validation, and auto-rollback
"""

from __future__ import annotations

from collections import defaultdict
import copy
import math
import time
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.eprj3.parser import (
    ParsedProject,
    _safe_float,
    classify_component,
    infer_voltage_from_net_name,
    parse_eprj3_project,
)
from jlc_bom_pilot.eprj3.patcher import apply_proposals_to_eprj3, rollback_backup
from jlc_bom_pilot.eprj3.validator import capture_eda_format_baseline, verify_project_after_patch
from jlc_bom_pilot.llm.prompts import SYSTEM_PROMPT, build_correction_prompt, build_planning_prompt
from jlc_bom_pilot.llm.providers import MultiProviderLlmClient
from jlc_bom_pilot.models import (
    BomComponent,
    CatalogPart,
    OptimizationPolicy,
    OptimizationResult,
    ReplacementProposal,
    SafetyCheckResult,
    ValidationCheck,
    VerificationReport,
)
from jlc_bom_pilot.supply_chain.catalog import PartCatalog
from jlc_bom_pilot.supply_chain.cost_model import (
    DEFAULT_EXTENDED_FEEDER_FEE_CNY,
    compute_cost_breakdown,
    compute_health_score,
    evaluate_group_economics,
    find_consolidation_groups,
    is_basic_class,
)
from jlc_bom_pilot.supply_chain.electrical_rules import (
    check_electrical_compatibility,
    is_fake_or_invalid_lcsc,
    normalize_package,
    parse_capacitance_farads,
    parse_resistance_ohms,
)

VALID_STRATEGIES = {"auto", "min_cost", "max_basic"}
_NEXT_SMD_PACKAGES: dict[str, tuple[str, ...]] = {
    "0201": ("0402",),
    "0402": ("0603",),
    "0603": ("0805",),
    "0805": ("1206",),
}


def _backfill_component_specs(comp: BomComponent, cur_part: CatalogPart | None) -> BomComponent:
    """Return an ephemeral copy of `comp` backfilled with live-enriched catalog specs for safety checks."""
    if cur_part is None:
        return comp
    eval_comp = copy.copy(comp)
    if not eval_comp.voltage_rating and cur_part.voltage_rating:
        eval_comp.voltage_rating = cur_part.voltage_rating
    if not eval_comp.dielectric and cur_part.dielectric:
        eval_comp.dielectric = cur_part.dielectric
    if not eval_comp.tolerance and cur_part.tolerance:
        eval_comp.tolerance = cur_part.tolerance
    if not eval_comp.power_rating and cur_part.power_rating:
        eval_comp.power_rating = cur_part.power_rating
    if not eval_comp.output_current and cur_part.output_current:
        eval_comp.output_current = cur_part.output_current
    if not eval_comp.description and cur_part.description:
        eval_comp.description = cur_part.description
    return eval_comp


def _needs_optimization(comp: BomComponent, cat_part: CatalogPart | None, redundant_designators: set[str]) -> bool:
    if is_fake_or_invalid_lcsc(comp.lcsc_part):
        return True
    if cat_part and (cat_part.stock <= 0 or cat_part.status in {"out_of_stock", "obsolete"}):
        return True
    part_class = cat_part.jlc_part_class if cat_part else comp.jlc_part_class
    if not is_basic_class(part_class):
        return True
    if comp.designator in redundant_designators:
        return True
    return False


def _detect_risks(
    components: list[BomComponent],
    catalog: PartCatalog,
) -> list[dict[str, Any]]:
    risks: list[dict[str, Any]] = []
    for comp in components:
        lcsc = (comp.lcsc_part or "").strip().upper()
        cat_part = catalog.get(lcsc)
        if not lcsc:
            risks.append(
                {
                    "severity": "high",
                    "type": "missing_lcsc_part",
                    "designator": comp.designator,
                    "lcsc_part": "",
                    "message": f"{comp.designator} ({comp.name or comp.value}) 未绑定立创编号（Supplier Part 为空），无法直接 SMT 贴片下单",
                }
            )
        elif is_fake_or_invalid_lcsc(lcsc):
            risks.append(
                {
                    "severity": "high",
                    "type": "fake_or_invalid_lcsc",
                    "designator": comp.designator,
                    "lcsc_part": lcsc,
                    "message": f"{comp.designator} 使用了社区伪编号或无效立创编号 ({lcsc})，无法直接 SMT 贴片下单",
                }
            )
        elif cat_part and (cat_part.stock <= 0 or cat_part.status in {"out_of_stock", "obsolete"}):
            risks.append(
                {
                    "severity": "high",
                    "type": "out_of_stock",
                    "designator": comp.designator,
                    "lcsc_part": lcsc,
                    "message": f"{comp.designator} ({lcsc} {comp.manufacturer_part}) 当前缺货/停产（库存={cat_part.stock}）",
                }
            )
        elif not is_basic_class(cat_part.jlc_part_class if cat_part else comp.jlc_part_class):
            risks.append(
                {
                    "severity": "medium",
                    "type": "extended_feeder_fee",
                    "designator": comp.designator,
                    "lcsc_part": lcsc,
                    "message": f"{comp.designator} ({lcsc}) 为扩展库器件，单独占用 SMT 换料费槽位",
                }
            )
        if comp.component_category == "capacitor" and comp.inferred_rail_voltage and comp.inferred_rail_voltage >= 12.0:
            risks.append(
                {
                    "severity": "info",
                    "type": "high_voltage_rail_guard",
                    "designator": comp.designator,
                    "lcsc_part": lcsc,
                    "message": (
                        f"{comp.designator} 位于高压网络 {comp.connected_nets} (推断 {comp.inferred_rail_voltage:g}V)，"
                        f"已启用 1.5x 耐压降额门禁（>= {comp.inferred_rail_voltage * 1.5:g}V）"
                    ),
                }
            )
    return risks


def _simulate_post_components(
    components: list[BomComponent],
    proposals: list[ReplacementProposal],
) -> list[BomComponent]:
    prop_by_doc_prim: dict[tuple[str, str], ReplacementProposal] = {}
    prop_by_prim: dict[str, ReplacementProposal] = {}
    for p in proposals:
        if p.doc_uuid:
            prop_by_doc_prim[(p.doc_uuid, p.primitive_id)] = p
        prop_by_prim[p.primitive_id] = p

    after: list[BomComponent] = []
    for c in components:
        c2 = copy.deepcopy(c)
        prop = prop_by_doc_prim.get((c.doc_uuid, c.primitive_id)) or prop_by_prim.get(c.primitive_id)
        if prop and prop.action in {"replace", "consolidate"} and prop.target_part and prop.safety.passed:
            t = prop.target_part
            c2.lcsc_part = t.lcsc_part
            c2.jlc_part_class = t.jlc_part_class
            c2.manufacturer = t.manufacturer
            c2.manufacturer_part = t.manufacturer_part or t.display_title
            if t.value:
                c2.value = t.value
            if t.tolerance:
                c2.tolerance = t.tolerance
            if t.voltage_rating:
                c2.voltage_rating = t.voltage_rating
            if t.dielectric:
                c2.dielectric = t.dielectric
        after.append(c2)
    return after


class BomOptimizationAgent:
    """Closed-loop AI Agent for EasyEDA Pro BOM optimization."""

    def __init__(
        self,
        provider: str = "deterministic",
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        use_live_eda: bool = False,
        use_live_pricing: bool = False,
        pricing_client: Any = None,
        feeder_fee_cny: float = DEFAULT_EXTENDED_FEEDER_FEE_CNY,
        max_react_retries: int = 2,
        policy: OptimizationPolicy | None = None,
        strategy: str = "auto",
    ) -> None:
        if strategy not in VALID_STRATEGIES:
            raise ValueError(f"strategy must be one of {sorted(VALID_STRATEGIES)}, got {strategy!r}")
        self.eda_client = EasyEdaCliClient()
        self.catalog = PartCatalog(
            eda_client=self.eda_client,
            use_live=use_live_eda,
            use_live_pricing=use_live_pricing,
            pricing_client=pricing_client,
        )
        self.llm = MultiProviderLlmClient(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        self.use_live_eda = use_live_eda
        self.use_live_pricing = use_live_pricing
        self.policy = policy or OptimizationPolicy(feeder_fee_cny=feeder_fee_cny)
        self.feeder_fee_cny = self.policy.feeder_fee_cny
        self.max_react_retries = max_react_retries
        self.strategy = strategy

    def _effective_mode(self) -> str:
        if self.use_live_eda and self.use_live_pricing:
            return "live_lceda+live_pricing"
        if self.use_live_eda:
            return "live_lceda"
        if self.use_live_pricing:
            return "live_pricing_api"
        return "offline_deterministic_catalog"

    def _partition_components_by_policy(
        self,
        components: list[BomComponent],
        redundant_designators: set[str],
    ) -> tuple[list[tuple[BomComponent, list[CatalogPart]]], list[ReplacementProposal]]:
        """Partition components into policy-protected/already-Basic keeps vs optimizable candidates."""
        eval_items: list[tuple[BomComponent, list[CatalogPart]]] = []
        kept_proposals: list[ReplacementProposal] = []

        for comp in components:
            cur_part = self.catalog.get(comp.lcsc_part)
            cur_class = cur_part.jlc_part_class if cur_part else comp.jlc_part_class
            orig_pkg = normalize_package(comp.package or comp.footprint_name)

            if self.policy.is_designator_locked(comp.designator):
                kept_proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_class,
                        original_package=orig_pkg,
                        original_value=comp.value,
                        reason=f"受工程策略锁定保护（locked_designators 包含 {comp.designator}），跳过替换。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["LOCKED_BY_POLICY"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue

            prot_net = self.policy.matched_protected_net(comp.connected_nets)
            if prot_net is not None:
                kept_proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_class,
                        original_package=orig_pkg,
                        original_value=comp.value,
                        reason=f"位于精密/射频保护网络 `{prot_net}`（匹配 protected_net_prefixes），保守锁定原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["PROTECTED_NET_POLICY"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue

            if not _needs_optimization(comp, cur_part, redundant_designators):
                kept_proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_class,
                        original_package=orig_pkg,
                        original_value=comp.value,
                        reason="已是立创基础库现货器件且无冗余合并需求，保持原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["SKIP_ALREADY_BASIC"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue

            eval_items.append((comp, self.catalog.find_candidates(comp, max_results=6)))

        return eval_items, kept_proposals

    def audit(self, project_dir: str | Path, board_qty: int = 5) -> dict[str, Any]:
        """Perform non-destructive BOM cost & supply-chain risk audit."""
        if board_qty < 1:
            raise ValueError(f"board_qty must be >= 1, got {board_qty!r}")
        parsed = parse_eprj3_project(project_dir)
        enrich_info = self.catalog.enrich_for_components(parsed.components)
        cost = compute_cost_breakdown(
            parsed.components,
            self.catalog.parts_by_lcsc,
            board_qty=board_qty,
            feeder_fee_per_extended_cny=self.feeder_fee_cny,
        )
        health = compute_health_score(
            parsed.components,
            self.catalog.parts_by_lcsc,
            proposals=None,
            rail_derating_factor=self.policy.rail_derating_factor,
        )
        risks = _detect_risks(parsed.components, self.catalog)
        consolidations = find_consolidation_groups(parsed.components)
        return {
            "project_dir": parsed.project_dir,
            "project_name": parsed.project_name,
            "catalog_enrichment": enrich_info,
            "cost": cost.to_dict(),
            "health_score": health.to_dict(),
            "risks": risks,
            "consolidation_opportunities": consolidations,
            "components": [c.to_dict() for c in parsed.components],
        }

    def optimize(
        self,
        project_dir: str | Path,
        board_qty: int = 5,
        apply: bool = False,
        verify_with_eda: bool = True,
        strategy: str | None = None,
    ) -> OptimizationResult:
        """Run full audit -> candidate search -> LLM/rule reasoning -> safety gate -> optional apply & verify."""
        eff_strategy = strategy or self.strategy
        if eff_strategy not in VALID_STRATEGIES:
            raise ValueError(f"strategy must be one of {sorted(VALID_STRATEGIES)}, got {eff_strategy!r}")
        t0 = time.perf_counter()
        trace: list[dict[str, Any]] = []

        parsed: ParsedProject = parse_eprj3_project(project_dir)
        trace.append(
            {
                "step": "parse_eprj3",
                "project_name": parsed.project_name,
                "components": len(parsed.components),
                "nets": len(parsed.nets),
                "wires": parsed.wire_count,
            }
        )

        enrich_info = self.catalog.enrich_for_components(parsed.components)
        trace.append({"step": "catalog_enrich", **enrich_info})

        cost_before = compute_cost_breakdown(
            parsed.components,
            self.catalog.parts_by_lcsc,
            board_qty=board_qty,
            feeder_fee_per_extended_cny=self.feeder_fee_cny,
        )
        health_before = compute_health_score(
            parsed.components,
            self.catalog.parts_by_lcsc,
            proposals=None,
            rail_derating_factor=self.policy.rail_derating_factor,
        )
        risks = _detect_risks(parsed.components, self.catalog)
        consolidations = find_consolidation_groups(parsed.components)
        redundant_designators = {d for g in consolidations for d in g["designators"]}

        # Prepare candidate pools for all components needing attention
        eval_items, proposals = self._partition_components_by_policy(
            parsed.components, redundant_designators
        )

        # Step 4: Plan decisions (LLM with ReAct safety gate OR deterministic engine)
        planned = self._plan_with_safety_gate(
            parsed=parsed,
            board_qty=board_qty,
            eval_items=eval_items,
            redundant_designators=redundant_designators,
            trace=trace,
        )
        proposals.extend(planned)

        # Step 4b: Volume-aware group breakeven economics + verified AVL backups + cross-package hints
        self._apply_volume_economics_and_strategy(
            components=parsed.components,
            proposals=proposals,
            board_qty=board_qty,
            strategy=eff_strategy,
            trace=trace,
        )
        self._attach_avl_backups_for_kept(parsed.components, proposals)
        cross_package_hints = self._find_cross_package_hints(parsed.components, proposals)
        proposals.sort(key=lambda p: p.designator)

        # Compute projected post-optimization costs & health score
        post_components = _simulate_post_components(parsed.components, proposals)
        cost_after = compute_cost_breakdown(
            post_components,
            self.catalog.parts_by_lcsc,
            board_qty=board_qty,
            feeder_fee_per_extended_cny=self.feeder_fee_cny,
        )
        health_after = compute_health_score(
            post_components,
            self.catalog.parts_by_lcsc,
            proposals=proposals,
            rail_derating_factor=self.policy.rail_derating_factor,
        )

        verification = None
        actually_applied = False
        if apply:
            baseline_eda_errors = (
                capture_eda_format_baseline(parsed.project_dir, self.eda_client)
                if verify_with_eda
                else None
            )
            backup_dir, modified_files = apply_proposals_to_eprj3(
                project_dir=parsed.project_dir,
                proposals=proposals,
                parsed=parsed,
            )
            trace.append(
                {
                    "step": "apply_patch",
                    "backup_dir": str(backup_dir) if backup_dir else None,
                    "modified_files": modified_files,
                }
            )
            verification = verify_project_after_patch(
                project_dir=parsed.project_dir,
                before_project=parsed,
                eda_client=self.eda_client if verify_with_eda else None,
                baseline_eda_errors=baseline_eda_errors,
            )
            verification.backup_dir = str(backup_dir) if backup_dir else None
            if not verification.passed:
                if backup_dir is not None:
                    rollback_backup(parsed.project_dir, backup_dir)
                    verification.rolled_back = True
                actually_applied = False
                trace.append({"step": "rollback_triggered", "reason": "Post-write verification gate failed"})
            else:
                actually_applied = True
                trace.append({"step": "verification_passed", "checks": [c.name for c in verification.checks]})

        duration_ms = int((time.perf_counter() - t0) * 1000)
        return OptimizationResult(
            project_dir=parsed.project_dir,
            mode=self._effective_mode(),
            provider=self.llm.provider,
            model=self.llm.model,
            applied=actually_applied,
            cost_before=cost_before,
            cost_after=cost_after,
            savings_cny=round(cost_before.total_estimated_cny - cost_after.total_estimated_cny, 2),
            feeder_fee_saved_cny=round(cost_before.smt_feeder_fee_cny - cost_after.smt_feeder_fee_cny, 2),
            basic_coverage_delta_pct=round(cost_after.basic_coverage_pct - cost_before.basic_coverage_pct, 2),
            strategy=eff_strategy,
            health_before=health_before,
            health_after=health_after,
            cross_package_hints=cross_package_hints,
            proposals=proposals,
            risks_detected=risks,
            verification=verification,
            trace=trace,
            pricing_summary=dict(self.catalog.last_pricing_stats),
            duration_ms=duration_ms,
        )

    def optimize_live_session(
        self,
        session_id: str | None = None,
        board_qty: int = 5,
        apply: bool = False,
        sync_pcb: bool = False,
        strategy: str | None = None,
    ) -> OptimizationResult:
        """Run full BOM optimization directly against a live open EasyEDA Pro GUI session."""
        eff_strategy = strategy or self.strategy
        if eff_strategy not in VALID_STRATEGIES:
            raise ValueError(f"strategy must be one of {sorted(VALID_STRATEGIES)}, got {eff_strategy!r}")
        t0 = time.perf_counter()
        trace: list[dict[str, Any]] = []
        sid = session_id or self.eda_client.find_alive_user_session()
        if not sid:
            raise RuntimeError("未检测到已打开的嘉立创EDA专业版会话，请先打开客户端并加载目标工程。")

        live_raw = self.eda_client.read_active_schematic_components(sid)
        if not live_raw.get("ok") or not live_raw.get("value", {}).get("hasProject"):
            raise RuntimeError(f"无法读取当前打开的工程原理图：{live_raw}")

        v = live_raw["value"]
        project_uuid = str(v["projectUuid"])
        project_name = str(v.get("projectName") or project_uuid)
        sch_uuid = str(v.get("schematicUuid") or "")
        sch_name = str(v.get("schematicName") or "Schematic1")
        page_name = str(v.get("pageName") or "P1")

        components: list[BomComponent] = []
        all_nets: set[str] = set()
        for item in v.get("components", []):
            other = {str(k): str(val) for k, val in (item.get("otherProperty") or {}).items() if val is not None}
            nets = sorted(set(item.get("nets") or []))
            all_nets.update(nets)
            volts = [vv for n in nets if (vv := infer_voltage_from_net_name(n)) is not None]
            inferred_rail = max(volts) if volts else None
            val_str = other.get("Value") or item.get("name") or ""
            desc = other.get("Description", "")
            pkg = other.get("Supplier Footprint") or item.get("footprintName") or ""
            lcsc = item.get("lcscPart") or other.get("Supplier Part", "")
            cat = classify_component(item["designator"], val_str, desc, other)
            components.append(
                BomComponent(
                    primitive_id=item["primitiveId"],
                    unique_id=item["uniqueId"] or item["primitiveId"],
                    designator=item["designator"],
                    sheet_path=f"live://{project_name}/{sch_name}/{page_name}",
                    doc_uuid=sch_uuid,
                    name=item.get("name") or val_str,
                    value=val_str,
                    package=pkg,
                    footprint_name=item.get("footprintName") or pkg,
                    lcsc_part=lcsc,
                    manufacturer=item.get("manufacturer") or other.get("Manufacturer", ""),
                    manufacturer_part=item.get("manufacturerPart") or other.get("Manufacturer Part", ""),
                    jlc_part_class=other.get("JLCPCB Part Class") or "Unknown",
                    description=desc,
                    datasheet=other.get("Datasheet", ""),
                    x=_safe_float(item.get("x"), 0.0),
                    y=_safe_float(item.get("y"), 0.0),
                    rotation=_safe_float(item.get("rotation"), 0.0),
                    connected_nets=nets,
                    inferred_rail_voltage=inferred_rail,
                    tolerance=other.get("Tolerance", ""),
                    voltage_rating=other.get("Voltage Rating") or other.get("Voltage-Supply(Max)", ""),
                    power_rating=other.get("Power(Watts)", ""),
                    dielectric=other.get("Temperature Coefficient", ""),
                    output_voltage=other.get("Output Voltage", ""),
                    output_current=other.get("Output Current", ""),
                    dropout_voltage=other.get("Voltage Dropout", ""),
                    input_voltage_max=other.get("Voltage - Supply", ""),
                    component_category=cat,
                    raw_attrs=other,
                )
            )

        parsed_live = ParsedProject(
            project_dir=f"live://{project_name}",
            project_name=project_name,
            components=components,
            nets=all_nets,
        )
        trace.append({"step": "read_live_session", "session_id": sid, "project": project_name, "components": len(components)})

        self.catalog.use_live = True
        enrich_info = self.catalog.enrich_for_components(components)
        trace.append({"step": "live_catalog_enrich", **enrich_info})

        cost_before = compute_cost_breakdown(
            components, self.catalog.parts_by_lcsc, board_qty=board_qty, feeder_fee_per_extended_cny=self.feeder_fee_cny
        )
        health_before = compute_health_score(
            components,
            self.catalog.parts_by_lcsc,
            proposals=None,
            rail_derating_factor=self.policy.rail_derating_factor,
        )
        risks = _detect_risks(components, self.catalog)
        consolidations = find_consolidation_groups(components)
        redundant_designators = {d for g in consolidations for d in g["designators"]}

        eval_items, proposals = self._partition_components_by_policy(
            components, redundant_designators
        )

        proposals.extend(
            self._plan_with_safety_gate(parsed_live, board_qty, eval_items, redundant_designators, trace)
        )
        self._apply_volume_economics_and_strategy(
            components=components,
            proposals=proposals,
            board_qty=board_qty,
            strategy=eff_strategy,
            trace=trace,
        )
        self._attach_avl_backups_for_kept(components, proposals)
        cross_package_hints = self._find_cross_package_hints(components, proposals)
        proposals.sort(key=lambda p: p.designator)

        post_components = _simulate_post_components(components, proposals)
        cost_after = compute_cost_breakdown(
            post_components, self.catalog.parts_by_lcsc, board_qty=board_qty, feeder_fee_per_extended_cny=self.feeder_fee_cny
        )
        health_after = compute_health_score(
            post_components,
            self.catalog.parts_by_lcsc,
            proposals=proposals,
            rail_derating_factor=self.policy.rail_derating_factor,
        )

        verification = None
        actually_applied = False
        if apply:
            actionable = [
                p
                for p in proposals
                if p.action in {"replace", "consolidate"} and p.target_part is not None and p.safety.passed
            ]
            rep_payload = [
                {
                    "designator": p.designator,
                    "libraryUuid": p.target_part.library_uuid,
                    "targetName": p.target_part.display_title or p.target_part.manufacturer_part,
                    "updatedProperties": {
                        "Supplier": "LCSC",
                        "Supplier Part": p.target_part.lcsc_part,
                        "Manufacturer": p.target_part.manufacturer,
                        "Manufacturer Part": p.target_part.manufacturer_part or p.target_part.display_title,
                        "JLCPCB Part Class": p.target_part.jlc_part_class,
                        "Value": p.target_part.value,
                        "Tolerance": p.target_part.tolerance,
                        "Voltage Rating": p.target_part.voltage_rating,
                        "Temperature Coefficient": p.target_part.dielectric,
                        "Datasheet": p.target_part.datasheet,
                        "Description": p.target_part.description,
                    },
                }
                for p in actionable
                if p.target_part is not None
            ]
            live_apply = self.eda_client.apply_replacements_in_session(
                session_id=sid,
                project_id=project_uuid,
                schematic_name=sch_name,
                page_name=page_name,
                replacements=rep_payload,
                run_drc=True,
            )
            checks: list[ValidationCheck] = []
            if live_apply.get("ok"):
                val = live_apply["value"]
                all_uid_ok = all(r.get("ok") and r.get("uniqueIdConserved") for r in val.get("results", []))
                checks.append(
                    ValidationCheck(
                        name="live_session_two_stage_replace",
                        passed=all_uid_ok and val.get("appliedCount") == len(rep_payload),
                        details=val,
                    )
                )
                drc_info = val.get("drc") or {}
                checks.append(
                    ValidationCheck(
                        name="live_schematic_drc",
                        passed=int(drc_info.get("errorCount", 0)) == 0,
                        warnings=[f"Schematic DRC warnings: {drc_info.get('warningCount', 0)}"]
                        if drc_info.get("warningCount", 0)
                        else [],
                        details=drc_info,
                    )
                )
                if sync_pcb:
                    pcb_res = self.eda_client.sync_pcb_and_drc(sid, schematic_uuid=sch_uuid)
                    pcb_ok = bool(pcb_res.get("ok"))
                    checks.append(ValidationCheck(name="live_pcb_sync_and_drc", passed=pcb_ok, details=pcb_res))
                actually_applied = all(c.passed for c in checks)
            else:
                checks.append(
                    ValidationCheck(
                        name="live_session_two_stage_replace",
                        passed=False,
                        errors=[str(live_apply.get("error", live_apply))],
                    )
                )
            verification = VerificationReport(passed=all(c.passed for c in checks), checks=checks)

        duration_ms = int((time.perf_counter() - t0) * 1000)
        return OptimizationResult(
            project_dir=f"live://{project_name}",
            mode="live_gui_session",
            provider=self.llm.provider,
            model=self.llm.model,
            applied=actually_applied,
            cost_before=cost_before,
            cost_after=cost_after,
            savings_cny=round(cost_before.total_estimated_cny - cost_after.total_estimated_cny, 2),
            feeder_fee_saved_cny=round(cost_before.smt_feeder_fee_cny - cost_after.smt_feeder_fee_cny, 2),
            basic_coverage_delta_pct=round(cost_after.basic_coverage_pct - cost_before.basic_coverage_pct, 2),
            strategy=eff_strategy,
            health_before=health_before,
            health_after=health_after,
            cross_package_hints=cross_package_hints,
            proposals=proposals,
            risks_detected=risks,
            verification=verification,
            trace=trace,
            pricing_summary=dict(self.catalog.last_pricing_stats),
            duration_ms=duration_ms,
        )

    def _plan_with_safety_gate(
        self,
        parsed: ParsedProject,
        board_qty: int,
        eval_items: list[tuple[BomComponent, list[CatalogPart]]],
        redundant_designators: set[str],
        trace: list[dict[str, Any]],
    ) -> list[ReplacementProposal]:
        if not eval_items:
            return []

        llm_decisions_by_prim: dict[str, dict[str, Any]] = {}
        llm_decisions_by_des: dict[str, dict[str, Any]] = {}
        des_counts: dict[str, int] = defaultdict(int)
        for comp, _cands in eval_items:
            des_counts[comp.designator] += 1
        use_llm = self.llm.spec.protocol != "deterministic"

        if use_llm:
            payload = []
            for comp, cands in eval_items:
                cur_part = self.catalog.get(comp.lcsc_part)
                payload.append(
                    {
                        "primitive_id": comp.primitive_id,
                        "designator": comp.designator,
                        "category": comp.component_category,
                        "value": comp.value,
                        "package": normalize_package(comp.package or comp.footprint_name),
                        "current_lcsc": comp.lcsc_part,
                        "current_class": cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        "current_status": cur_part.status if cur_part else "unknown",
                        "current_stock": cur_part.stock if cur_part else 0,
                        "voltage_rating": comp.voltage_rating,
                        "tolerance": comp.tolerance,
                        "power_rating": comp.power_rating,
                        "dielectric": comp.dielectric,
                        "connected_nets": comp.connected_nets,
                        "inferred_rail_voltage": comp.inferred_rail_voltage,
                        "candidates": [
                            {
                                "lcsc_part": p.lcsc_part,
                                "jlc_part_class": p.jlc_part_class,
                                "package": normalize_package(p.package or p.footprint_name),
                                "value": p.value,
                                "voltage_rating": p.voltage_rating,
                                "tolerance": p.tolerance,
                                "power_rating": p.power_rating,
                                "dielectric": p.dielectric,
                                "output_current": p.output_current,
                                "stock": p.stock,
                                "status": p.status,
                                "unit_price_cny": p.unit_price_cny,
                                "manufacturer": p.manufacturer,
                                "manufacturer_part": p.manufacturer_part,
                            }
                            for p in cands
                        ],
                    }
                )

            user_prompt = build_planning_prompt(parsed.project_name, board_qty, payload)
            llm_resp = self.llm.complete_json(SYSTEM_PROMPT, user_prompt)
            trace.append(
                {
                    "step": "llm_plan",
                    "provider": llm_resp.provider,
                    "vendor": llm_resp.vendor,
                    "model": llm_resp.model,
                    "latency_ms": llm_resp.latency_ms,
                    "prompt_tokens": llm_resp.prompt_tokens,
                    "completion_tokens": llm_resp.completion_tokens,
                }
            )
            decisions_raw = llm_resp.parsed.get("decisions")
            if isinstance(decisions_raw, list):
                for item in decisions_raw:
                    if not isinstance(item, dict):
                        continue
                    if item.get("primitive_id"):
                        llm_decisions_by_prim[str(item["primitive_id"])] = item
                    if item.get("designator"):
                        des_s = str(item["designator"])
                        if des_s not in llm_decisions_by_des:
                            llm_decisions_by_des[des_s] = item

        results: list[ReplacementProposal] = []
        for comp, cands in eval_items:
            cand_by_lcsc = {p.lcsc_part.upper(): p for p in cands}
            cur_part = self.catalog.get(comp.lcsc_part)
            cur_class = cur_part.jlc_part_class if cur_part else comp.jlc_part_class
            orig_pkg = normalize_package(comp.package or comp.footprint_name)

            # Evaluate all candidates deterministically for safety audit trail & fallback.
            eval_comp = _backfill_component_specs(comp, cur_part)

            rejected_log: list[dict[str, Any]] = []
            safe_candidates: list[tuple[CatalogPart, SafetyCheckResult]] = []
            for cand in cands:
                chk = check_electrical_compatibility(
                    eval_comp,
                    cand,
                    rail_derating_factor=self.policy.rail_derating_factor,
                    min_stock=self.policy.min_stock,
                )
                if chk.passed:
                    safe_candidates.append((cand, chk))
                else:
                    rejected_log.append(
                        {
                            "lcsc_part": cand.lcsc_part,
                            "jlc_part_class": cand.jlc_part_class,
                            "voltage_rating": cand.voltage_rating,
                            "hard_failures": chk.hard_failures,
                        }
                    )

            def _select_alternates(exclude_lcsc: str = "") -> list[CatalogPart]:
                ex = (exclude_lcsc or "").strip().upper()
                alts: list[CatalogPart] = []
                seen_codes: set[str] = {ex} if ex else set()
                for sc, _chk in safe_candidates:
                    code = sc.lcsc_part.upper()
                    if code not in seen_codes:
                        seen_codes.add(code)
                        alts.append(sc)
                        if len(alts) >= 2:
                            break
                return alts

            llm_dec = llm_decisions_by_prim.get(comp.primitive_id)
            if llm_dec is None and des_counts.get(comp.designator, 0) == 1:
                llm_dec = llm_decisions_by_des.get(comp.designator)

            if use_llm and llm_dec is not None:
                dec = llm_dec
                action = str(dec.get("action", "keep")).strip().lower()
                target_lcsc = str(dec.get("target_lcsc") or "").strip().upper()
                reason = str(dec.get("reason", "")).strip()
                retry_count = 0
                tried_lcsc: set[str] = set()
                accepted = False

                # ReAct safety gate verification loop
                while action in {"replace", "consolidate"} and target_lcsc:
                    tried_lcsc.add(target_lcsc)
                    cand = cand_by_lcsc.get(target_lcsc) or self.catalog.get(target_lcsc)
                    if cand is None:
                        failures = [f"Selected LCSC part '{target_lcsc}' not found in verified candidate pool"]
                    else:
                        safety = check_electrical_compatibility(
                            eval_comp,
                            cand,
                            rail_derating_factor=self.policy.rail_derating_factor,
                            min_stock=self.policy.min_stock,
                        )
                        if safety.passed:
                            results.append(
                                ReplacementProposal(
                                    designator=comp.designator,
                                    unique_id=comp.unique_id,
                                    primitive_id=comp.primitive_id,
                                    doc_uuid=comp.doc_uuid,
                                    action="consolidate" if comp.designator in redundant_designators else "replace",
                                    original_lcsc=comp.lcsc_part,
                                    original_class=cur_class,
                                    original_package=orig_pkg,
                                    original_value=comp.value,
                                    target_part=cand,
                                    alternate_parts=_select_alternates(cand.lcsc_part),
                                    reason=reason or f"经电气安全门禁校验通过，替换为 {cand.lcsc_part} ({cand.jlc_part_class})。",
                                    safety=safety,
                                    rejected_candidates=rejected_log,
                                    llm_provider=self.llm.provider,
                                    llm_model=self.llm.model,
                                    retry_count=retry_count,
                                )
                            )
                            accepted = True
                            break
                        failures = safety.hard_failures

                    # Safety gate REJECTED LLM choice -> ReAct self-correction retry
                    trace.append(
                        {
                            "step": "safety_gate_rejection",
                            "designator": comp.designator,
                            "rejected_lcsc": target_lcsc,
                            "failures": failures,
                            "retry": retry_count + 1,
                        }
                    )
                    if retry_count >= self.max_react_retries:
                        action = "keep"
                        target_lcsc = ""
                        reason = f"模型提案未通过安全门禁（{'; '.join(failures)}），已自动回退保护。"
                        break

                    retry_count += 1
                    remaining = [
                        {
                            "lcsc_part": p.lcsc_part,
                            "jlc_part_class": p.jlc_part_class,
                            "voltage_rating": p.voltage_rating,
                            "dielectric": p.dielectric,
                            "tolerance": p.tolerance,
                            "stock": p.stock,
                        }
                        for p in cands
                        if p.lcsc_part.upper() not in tried_lcsc
                    ]
                    corr_prompt = build_correction_prompt(comp.designator, target_lcsc, failures, remaining)
                    try:
                        corr_resp = self.llm.complete_json(SYSTEM_PROMPT, corr_prompt)
                        dec = corr_resp.parsed
                        action = str(dec.get("action", "keep")).strip().lower()
                        target_lcsc = str(dec.get("target_lcsc") or "").strip().upper()
                        reason = str(dec.get("reason", "")).strip()
                    except Exception as exc:
                        trace.append(
                            {
                                "step": "react_retry_error",
                                "designator": comp.designator,
                                "error": str(exc),
                            }
                        )
                        action = "keep"
                        target_lcsc = ""
                        reason = f"ReAct 重试解析异常（{exc}），安全门禁自动保守留用原器件。"
                        break

                if not accepted:
                    # LLM chose keep/flag_manual, exhausted retries, or retry failed -> safe keep
                    results.append(
                        ReplacementProposal(
                            designator=comp.designator,
                            unique_id=comp.unique_id,
                            primitive_id=comp.primitive_id,
                            doc_uuid=comp.doc_uuid,
                            action=action if action in {"keep", "flag_manual"} else "keep",
                            original_lcsc=comp.lcsc_part,
                            original_class=cur_class,
                            original_package=orig_pkg,
                            original_value=comp.value,
                            target_part=None,
                            alternate_parts=_select_alternates(comp.lcsc_part),
                            reason=reason or self._default_keep_reason(comp, rejected_log),
                            safety=SafetyCheckResult(passed=True, checked_rules=["SAFE_KEEP"]),
                            rejected_candidates=rejected_log,
                            llm_provider=self.llm.provider,
                            llm_model=self.llm.model,
                            retry_count=retry_count,
                        )
                    )
                continue

            # Deterministic baseline planner (also used when LLM omitted a designator)
            best = self._pick_best_safe_candidate(comp, cur_part, safe_candidates)
            if best is not None:
                cand, safety = best
                is_consolidate = comp.designator in redundant_designators
                action_label = "consolidate" if is_consolidate else "replace"
                reason = self._build_replace_reason(comp, cur_part, cand, is_consolidate, rejected_log)
                results.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action=action_label,
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_class,
                        original_package=orig_pkg,
                        original_value=comp.value,
                        target_part=cand,
                        alternate_parts=_select_alternates(cand.lcsc_part),
                        reason=reason,
                        safety=safety,
                        rejected_candidates=rejected_log,
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
            else:
                needs_manual = is_fake_or_invalid_lcsc(comp.lcsc_part) or (
                    cur_part is not None and (cur_part.stock <= 0 or cur_part.status in {"out_of_stock", "obsolete"})
                )
                results.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="flag_manual" if needs_manual else "keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_class,
                        original_package=orig_pkg,
                        original_value=comp.value,
                        target_part=None,
                        alternate_parts=_select_alternates(comp.lcsc_part),
                        reason=self._default_keep_reason(comp, rejected_log),
                        safety=SafetyCheckResult(passed=True, checked_rules=["SAFE_KEEP_NO_VALID_SWAP"]),
                        rejected_candidates=rejected_log,
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )

        return results

    def _apply_volume_economics_and_strategy(
        self,
        components: list[BomComponent],
        proposals: list[ReplacementProposal],
        board_qty: int,
        strategy: str,
        trace: list[dict[str, Any]],
    ) -> None:
        """Apply group-level volume breakeven accounting and cost-optimal strategy guard.

        - Fake/unlinked/out-of-stock parts are ALWAYS rescued regardless of strategy or volume.
        - Healthy Extended parts are evaluated per unique original LCSC group (accounting for
          whether all instances of that Extended LCSC leave the board so the feeder slot is truly
          eliminated, plus tiered volume unit pricing).
        - Under `auto` / `min_cost`, swaps whose net cost at `board_qty` is unfavorable are kept
          and annotated with exact `breakeven_qty` while preserving the verified Basic part in
          `alternate_parts`. Under `max_basic`, Basic upgrades proceed unconditionally.
        """
        total_occ_by_lcsc: dict[str, int] = defaultdict(int)
        for c in components:
            code = (c.lcsc_part or "").strip().upper()
            if code:
                total_occ_by_lcsc[code] += 1

        swappable_by_orig: dict[str, list[ReplacementProposal]] = defaultdict(list)
        for p in proposals:
            if p.action in {"replace", "consolidate"} and p.target_part is not None and p.safety.passed:
                orig_code = (p.original_lcsc or "").strip().upper()
                group_key = orig_code if orig_code else f"UNLINKED:{p.doc_uuid}:{p.primitive_id}"
                swappable_by_orig[group_key].append(p)

        for group_key, group_props in swappable_by_orig.items():
            orig_code = "" if group_key.startswith("UNLINKED:") else group_key
            cur_part = self.catalog.get(orig_code) if orig_code else None
            orig_class = cur_part.jlc_part_class if cur_part else group_props[0].original_class
            orig_is_basic = is_basic_class(orig_class)
            orig_broken = (
                not orig_code
                or is_fake_or_invalid_lcsc(orig_code)
                or (cur_part is not None and (cur_part.stock <= 0 or cur_part.status in {"out_of_stock", "obsolete"}))
            )

            # Feeder slot is only truly eliminated if ALL board occurrences of `orig_code` swap away
            # to Basic target(s) (or consolidate into a Basic/already-present part).
            eliminates_feeder = (
                (not orig_is_basic)
                and (not orig_code or len(group_props) >= total_occ_by_lcsc.get(orig_code, len(group_props)))
                and all(p.target_part is not None and is_basic_class(p.target_part.jlc_part_class) for p in group_props)
            )
            eff_feeder = self.feeder_fee_cny if eliminates_feeder else 0.0
            rep_target = group_props[0].target_part
            if rep_target is None:
                continue

            distinct_targets = {p.target_part.lcsc_part.upper() for p in group_props if p.target_part is not None}
            if len(distinct_targets) == 1:
                econ = evaluate_group_economics(
                    group_count_per_board=len(group_props),
                    orig_part=cur_part,
                    cand_part=rep_target,
                    board_qty=board_qty,
                    feeder_fee_cny=eff_feeder,
                    orig_is_basic=orig_is_basic,
                )
            else:
                # Heterogeneous LLM targets for one original LCSC group: sum exact per-target unit deltas
                total_orig_pcs = len(group_props) * max(1, int(board_qty))
                orig_unit = cur_part.unit_price_for_qty(total_orig_pcs) if cur_part else 0.20
                counts_by_tgt: dict[str, int] = defaultdict(int)
                for p in group_props:
                    if p.target_part is not None:
                        counts_by_tgt[p.target_part.lcsc_part.upper()] += 1
                unit_delta = 0.0
                for p in group_props:
                    if p.target_part is not None:
                        t_pcs = counts_by_tgt[p.target_part.lcsc_part.upper()] * max(1, int(board_qty))
                        unit_delta += (p.target_part.unit_price_for_qty(t_pcs) - orig_unit) * max(1, int(board_qty))
                econ = {
                    "feeder_saved_cny": round(eff_feeder, 2),
                    "unit_cost_delta_cny": round(unit_delta, 2),
                    "net_savings_cny": round(eff_feeder - unit_delta, 2),
                    "breakeven_qty": None,
                }

            for p in group_props:
                p.breakeven_qty = econ["breakeven_qty"]
                p.net_savings_at_qty_cny = econ["net_savings_cny"]

            # Healthy non-broken parts: enforce volume-aware net-cost guard under auto/min_cost
            if (not orig_broken) and strategy in {"auto", "min_cost"} and econ["net_savings_cny"] < 0.0:
                be = econ["breakeven_qty"]
                be_text = f"{be} 片" if be is not None else "1 片（原扩展库仍被同料号锁定/拦截位号占用，未释放换料费槽位）"
                delta = econ["unit_cost_delta_cny"]
                net = econ["net_savings_cny"]
                trace.append(
                    {
                        "step": "volume_breakeven_guard",
                        "strategy": strategy,
                        "original_lcsc": orig_code,
                        "candidate_lcsc": rep_target.lcsc_part,
                        "designators": [p.designator for p in group_props],
                        "board_qty": board_qty,
                        "breakeven_qty": be,
                        "net_savings_cny": net,
                    }
                )
                for p in group_props:
                    prev_target = p.target_part
                    if prev_target is not None:
                        existing_codes = {a.lcsc_part.upper() for a in p.alternate_parts}
                        if prev_target.lcsc_part.upper() not in existing_codes:
                            p.alternate_parts = [prev_target, *p.alternate_parts][:2]
                    p.action = "keep"
                    p.target_part = None
                    p.safety = SafetyCheckResult(
                        passed=True,
                        checked_rules=[*p.safety.checked_rules, "VOLUME_BREAKEVEN_GUARD"],
                    )
                    p.reason = (
                        f"批量成本拐点保护（strategy={strategy}）：当前下单 {board_qty} 片超过换料费盈亏平衡点"
                        f"（{be_text}），切换至基础库 {rep_target.lcsc_part} 将净增成本 ¥{abs(net):.2f}"
                        f"（物料单价差 ¥{delta:+.2f}，换料费节省 ¥{eff_feeder:.0f}）；已保留原扩展库 {orig_code}"
                        f" 并将 {rep_target.lcsc_part} 记入验证备选 AVL（强制优先基础库可用 --strategy max_basic）。"
                    )

    def _attach_avl_backups_for_kept(
        self,
        components: list[BomComponent],
        proposals: list[ReplacementProposal],
    ) -> None:
        """Populate verified R01-R10 second-source AVL backups for already-Basic kept parts (local-only)."""
        comp_by_doc_prim: dict[tuple[str, str], BomComponent] = {
            (c.doc_uuid, c.primitive_id): c for c in components
        }
        comp_by_prim: dict[str, BomComponent] = {c.primitive_id: c for c in components}

        for p in proposals:
            if p.alternate_parts:
                continue
            comp = comp_by_doc_prim.get((p.doc_uuid, p.primitive_id)) or comp_by_prim.get(p.primitive_id)
            if comp is None or comp.component_category not in {"resistor", "capacitor", "ldo", "diode", "mosfet", "led"}:
                continue
            cur_part = self.catalog.get(comp.lcsc_part)
            eval_comp = _backfill_component_specs(comp, cur_part)
            exclude = (p.target_part.lcsc_part if p.target_part else comp.lcsc_part).strip().upper()
            alts: list[CatalogPart] = []
            seen: set[str] = {exclude} if exclude else set()
            for cand in self.catalog.find_candidates(comp, max_results=6):
                code = cand.lcsc_part.upper()
                if code in seen:
                    continue
                chk = check_electrical_compatibility(
                    eval_comp,
                    cand,
                    rail_derating_factor=self.policy.rail_derating_factor,
                    min_stock=self.policy.min_stock,
                )
                if chk.passed:
                    seen.add(code)
                    alts.append(cand)
                    if len(alts) >= 2:
                        break
            if alts:
                p.alternate_parts = alts

    def _find_cross_package_hints(
        self,
        components: list[BomComponent],
        proposals: list[ReplacementProposal],
    ) -> list[dict[str, Any]]:
        """Suggest next-step larger SMD Basic Part alternatives when same-package swaps were safety-blocked."""
        comp_by_doc_prim: dict[tuple[str, str], BomComponent] = {
            (c.doc_uuid, c.primitive_id): c for c in components
        }
        comp_by_prim: dict[str, BomComponent] = {c.primitive_id: c for c in components}

        grouped_hints: dict[tuple[str, str], dict[str, Any]] = {}
        for p in proposals:
            if p.action != "keep" or is_basic_class(p.original_class) or not p.rejected_candidates:
                continue
            comp = comp_by_doc_prim.get((p.doc_uuid, p.primitive_id)) or comp_by_prim.get(p.primitive_id)
            if comp is None or comp.component_category not in {"capacitor", "resistor"}:
                continue
            orig_pkg = normalize_package(comp.package or comp.footprint_name)
            next_pkgs = _NEXT_SMD_PACKAGES.get(orig_pkg)
            if not next_pkgs:
                continue

            cur_part = self.catalog.get(comp.lcsc_part)
            eval_comp = _backfill_component_specs(comp, cur_part)

            best_cand: CatalogPart | None = None
            for cand in self.catalog.parts_by_lcsc.values():
                if cand.category != comp.component_category or not is_basic_class(cand.jlc_part_class):
                    continue
                cand_pkg = normalize_package(cand.package or cand.footprint_name)
                if cand_pkg not in next_pkgs:
                    continue
                if comp.component_category == "capacitor":
                    c1 = parse_capacitance_farads(eval_comp.value or eval_comp.description)
                    c2 = parse_capacitance_farads(cand.value or cand.description)
                    if c1 is None or c2 is None or not math.isclose(c1, c2, rel_tol=1e-3):
                        continue
                else:
                    r1 = parse_resistance_ohms(eval_comp.value or eval_comp.description)
                    r2 = parse_resistance_ohms(cand.value or cand.description)
                    if r1 is None or r2 is None or not math.isclose(r1, r2, rel_tol=1e-3):
                        continue
                # Temporarily align package to verify all electrical rules (voltage, derating, dielectric, stock)
                probe_comp = copy.copy(eval_comp)
                probe_comp.package = cand_pkg
                probe_comp.footprint_name = cand_pkg
                chk = check_electrical_compatibility(
                    probe_comp,
                    cand,
                    rail_derating_factor=self.policy.rail_derating_factor,
                    min_stock=self.policy.min_stock,
                )
                if chk.passed:
                    if best_cand is None or cand.unit_price_cny < best_cand.unit_price_cny:
                        best_cand = cand

            if best_cand is not None:
                key = ((comp.lcsc_part or "").upper(), orig_pkg, best_cand.lcsc_part.upper())
                if key not in grouped_hints:
                    sug_pkg = normalize_package(best_cand.package or best_cand.footprint_name)
                    grouped_hints[key] = {
                        "designators": [comp.designator],
                        "original_lcsc": comp.lcsc_part,
                        "original_package": orig_pkg,
                        "value": comp.value,
                        "inferred_rail_voltage": comp.inferred_rail_voltage,
                        "suggested_lcsc": best_cand.lcsc_part,
                        "suggested_package": sug_pkg,
                        "suggested_mpn": best_cand.manufacturer_part or best_cand.display_title,
                        "suggested_voltage": best_cand.voltage_rating,
                        "suggested_dielectric": best_cand.dielectric,
                        "suggested_stock": best_cand.stock,
                        "estimated_feeder_saved_cny": round(self.feeder_fee_cny, 2),
                        "note": (
                            f"若 PCB 布局空间允许将焊盘从 {orig_pkg} 调整为 {sug_pkg}，"
                            f"可安全切换至基础库 {best_cand.lcsc_part}（{best_cand.voltage_rating or ''} "
                            f"{best_cand.dielectric or ''}，库存 {best_cand.stock:,}），"
                            f"预计额外节省 SMT 换料费 ¥{self.feeder_fee_cny:g}。"
                        ).replace("  ", " "),
                    }
                else:
                    if comp.designator not in grouped_hints[key]["designators"]:
                        grouped_hints[key]["designators"].append(comp.designator)

        return list(grouped_hints.values())

    @staticmethod
    def _pick_best_safe_candidate(
        comp: BomComponent,
        cur_part: CatalogPart | None,
        safe_candidates: list[tuple[CatalogPart, SafetyCheckResult]],
    ) -> tuple[CatalogPart, SafetyCheckResult] | None:
        if not safe_candidates:
            return None
        # Must improve supply chain: either Basic Part, or rescues fake/out-of-stock original
        orig_broken = is_fake_or_invalid_lcsc(comp.lcsc_part) or (
            cur_part is not None and (cur_part.stock <= 0 or cur_part.status in {"out_of_stock", "obsolete"})
        )
        for cand, chk in safe_candidates:
            if is_basic_class(cand.jlc_part_class):
                return cand, chk
        if orig_broken:
            return safe_candidates[0]
        return None

    @staticmethod
    def _build_replace_reason(
        comp: BomComponent,
        cur_part: CatalogPart | None,
        cand: CatalogPart,
        is_consolidate: bool,
        rejected_log: list[dict[str, Any]],
    ) -> str:
        tags: list[str] = []
        if is_fake_or_invalid_lcsc(comp.lcsc_part):
            tags.append(f"拦截社区伪编号 {comp.lcsc_part}")
        elif cur_part and (cur_part.stock <= 0 or cur_part.status in {"out_of_stock", "obsolete"}):
            tags.append(f"替换缺货/停产器件 {comp.lcsc_part}")
        if is_consolidate:
            tags.append("合并同值冗余料号")
        if is_basic_class(cand.jlc_part_class):
            tags.append("升级为立创基础库（免 SMT 换料费）")
        extra = ""
        if rejected_log:
            extra = f"；同时安全门禁拦截了 {len(rejected_log)} 个不达标候选（如耐压/介质/伪号不符）"
        return (
            f"{'、'.join(tags)} → {cand.lcsc_part}（{cand.manufacturer} {cand.manufacturer_part}，"
            f"封装 {normalize_package(cand.package or cand.footprint_name)}，电气安全门禁全项通过{extra}）。"
        )

    @staticmethod
    def _default_keep_reason(comp: BomComponent, rejected_log: list[dict[str, Any]]) -> str:
        if not (comp.lcsc_part or "").strip():
            return "器件未绑定立创编号（Supplier Part 为空），需人工补全立创编号后方可 SMT 贴片下单。"
        if rejected_log:
            sample = "; ".join(
                f"{r['lcsc_part']}({r['hard_failures'][0]})" for r in rejected_log[:2] if r.get("hard_failures")
            )
            return (
                f"保持原器件 {comp.lcsc_part}：同封装基础库候选均未通过电气安全门禁（已拦截：{sample}）。"
                + (
                    " 若需降本，可人工评估调整 PCB 焊盘至更大封装（如 0805 50V 基础库 C440198）。"
                    if comp.component_category == "capacitor" and (comp.inferred_rail_voltage or 0) >= 15
                    else ""
                )
            )
        return f"保持原器件 {comp.lcsc_part}（专用 IC 或同封装暂无更优基础库现货替代）。"


def render_markdown_report(result: OptimizationResult) -> str:
    """Render a clean, human-readable Chinese Markdown optimization & verification report."""
    b = result.cost_before
    a = result.cost_after
    pricing_src = (result.pricing_summary or {}).get("source", "builtin_snapshot")
    pricing_note = f"`{pricing_src}`"
    if (result.pricing_summary or {}).get("enabled"):
        ps = result.pricing_summary
        pricing_note = (
            f"`{pricing_src}` (resolved={ps.get('resolved', 0)}/{ps.get('requested', 0)}, "
            f"live={ps.get('live_jlcsearch_hits', 0) + ps.get('live_lcsc_fallback_hits', 0)}, "
            f"cache_24h={ps.get('cache_hits', 0)})"
        )
    lines = [
        f"# JLC-BOM-Pilot 供应链优化报告",
        "",
        f"- **工程目录**：`{result.project_dir}`",
        f"- **运行模式**：`{result.mode}` | **优化策略**：`{result.strategy}` | **推理引擎**：`{result.provider}` (`{result.model}`)",
        f"- **价格/库存数据源**：{pricing_note}",
        f"- **工程回写状态**：`{'已安全回写并通过校验' if result.applied else '预演模式 (Dry-Run) / 未写入'}`",
        f"- **总耗时**：`{result.duration_ms} ms`",
        "",
        "## 一、 量化降本与基础库提升对比",
        "",
        "| 指标 | 优化前 | 优化后 | 改善幅度 |",
        "| :--- | ---: | ---: | ---: |",
        f"| BOM 器件总数 | {b.total_bom_components} | {a.total_bom_components} | 守恒 (0) |",
        f"| 唯一料号种数 | {b.unique_part_count} | {a.unique_part_count} | {a.unique_part_count - b.unique_part_count:+d} |",
        f"| 基础库覆盖率 | {b.basic_coverage_pct:.1f}% | {a.basic_coverage_pct:.1f}% | **{result.basic_coverage_delta_pct:+.1f}%** |",
        f"| 扩展库独立料号数 | {b.unique_extended_count} | {a.unique_extended_count} | {a.unique_extended_count - b.unique_extended_count:+d} |",
        f"| 缺货/停产器件数 | {b.out_of_stock_count} | {a.out_of_stock_count} | {a.out_of_stock_count - b.out_of_stock_count:+d} |",
        f"| 伪编号/无效编号数 | {b.unknown_or_fake_count} | {a.unknown_or_fake_count} | {a.unknown_or_fake_count - b.unknown_or_fake_count:+d} |",
        f"| SMT 扩展库换料费（¥{b.feeder_fee_per_extended_cny:g}/种） | ¥{b.smt_feeder_fee_cny:.2f} | ¥{a.smt_feeder_fee_cny:.2f} | **-¥{result.feeder_fee_saved_cny:.2f}** |",
        f"| 估算物料总价（{b.board_qty}片） | ¥{b.component_cost_cny:.2f} | ¥{a.component_cost_cny:.2f} | {a.component_cost_cny - b.component_cost_cny:+.2f} |",
        f"| **综合估算成本（含换料费）** | **¥{b.total_estimated_cny:.2f}** | **¥{a.total_estimated_cny:.2f}** | **省 ¥{result.savings_cny:.2f}** |",
    ]
    if result.health_before is not None and result.health_after is not None:
        hb, ha = result.health_before, result.health_after
        lines.append(
            f"| **BOM 供应链健康评分（0-100）** | **{hb.score:.1f} ({hb.grade})** | **{ha.score:.1f} ({ha.grade})** | **{ha.score - hb.score:+.1f}** |"
        )
    lines.extend(
        [
            "",
            "## 二、 逐器件优化方案与电气安全门禁审计",
            "",
            "| 位号 | 动作 | 原料号 | 目标料号 | 已验证备选 AVL | 封装 | 门禁 | 工程理由与拦截记录 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    def _md_cell(text: str) -> str:
        return (text or "").replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")

    for p in result.proposals:
        tgt = f"`{p.target_part.lcsc_part}` ({_md_cell(p.target_part.jlc_part_class)})" if p.target_part else "—"
        avl = ", ".join(f"`{ap.lcsc_part}`" for ap in p.alternate_parts[:2]) if p.alternate_parts else "—"
        gate = "PASS" if p.safety.passed else "BLOCKED"
        lines.append(
            f"| `{_md_cell(p.designator)}` | `{p.action}` | `{_md_cell(p.original_lcsc)}` | {tgt} | "
            f"{avl} | {_md_cell(p.original_package)} | {gate} | {_md_cell(p.reason)} |"
        )

    if result.cross_package_hints:
        lines.extend(["", "## 跨封装改板降本建议（仅提示，不自动改焊盘）", ""])
        for h in result.cross_package_hints:
            des_str = ", ".join(h.get("designators", []))
            lines.append(
                f"- **`{des_str}`** (`{h['original_lcsc']}` {h['original_package']} → `{h['suggested_lcsc']}` {h['suggested_package']}): "
                f"{_md_cell(h.get('note', ''))}"
            )

    if result.verification is not None:
        lines.extend(["", "## 三、 回写后双重门禁验证", ""])
        for chk in result.verification.checks:
            status = "PASS" if chk.passed else "FAIL"
            lines.append(f"- **`{chk.name}`**: `{status}`")
            for err in chk.errors:
                lines.append(f"  - ERROR: {err}")
            for warn in chk.warnings:
                lines.append(f"  - WARN: {warn}")
        if result.verification.backup_dir:
            lines.append(f"- **备份快照**：`{result.verification.backup_dir}`（回滚状态：`{result.verification.rolled_back}`）")

    lines.append("")
    return "\n".join(lines)
