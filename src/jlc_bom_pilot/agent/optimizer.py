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

import copy
import time
from pathlib import Path
from typing import Any

from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.eprj3.parser import (
    ParsedProject,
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
    find_consolidation_groups,
    is_basic_class,
)
from jlc_bom_pilot.supply_chain.electrical_rules import (
    check_electrical_compatibility,
    is_fake_or_invalid_lcsc,
    normalize_package,
)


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
    ) -> None:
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

    def _effective_mode(self) -> str:
        if self.use_live_eda and self.use_live_pricing:
            return "live_lceda+live_pricing"
        if self.use_live_eda:
            return "live_lceda"
        if self.use_live_pricing:
            return "live_pricing_api"
        return "offline_deterministic_catalog"

    def audit(self, project_dir: str | Path, board_qty: int = 5) -> dict[str, Any]:
        """Perform non-destructive BOM cost & supply-chain risk audit."""
        parsed = parse_eprj3_project(project_dir)
        enrich_info = self.catalog.enrich_for_components(parsed.components)
        cost = compute_cost_breakdown(
            parsed.components,
            self.catalog.parts_by_lcsc,
            board_qty=board_qty,
            feeder_fee_per_extended_cny=self.feeder_fee_cny,
        )
        risks = _detect_risks(parsed.components, self.catalog)
        consolidations = find_consolidation_groups(parsed.components)
        return {
            "project_dir": parsed.project_dir,
            "project_name": parsed.project_name,
            "catalog_enrichment": enrich_info,
            "cost": cost.to_dict(),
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
    ) -> OptimizationResult:
        """Run full audit -> candidate search -> LLM/rule reasoning -> safety gate -> optional apply & verify."""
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
        risks = _detect_risks(parsed.components, self.catalog)
        consolidations = find_consolidation_groups(parsed.components)
        redundant_designators = {d for g in consolidations for d in g["designators"]}

        # Prepare candidate pools for all components needing attention
        eval_items: list[tuple[BomComponent, list[CatalogPart]]] = []
        proposals: list[ReplacementProposal] = []

        for comp in parsed.components:
            cur_part = self.catalog.get(comp.lcsc_part)
            # Policy Lock Gate: explicitly locked designators or precision/RF protected nets
            if self.policy.is_designator_locked(comp.designator):
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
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
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
                        original_value=comp.value,
                        reason=f"位于精密/射频保护网络 `{prot_net}`（匹配 protected_net_prefixes），保守锁定原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["PROTECTED_NET_POLICY"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue

            if not _needs_optimization(comp, cur_part, redundant_designators):
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
                        original_value=comp.value,
                        reason="已是立创基础库现货器件且无冗余合并需求，保持原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["SKIP_ALREADY_BASIC"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue

            cands = self.catalog.find_candidates(comp, max_results=6)
            eval_items.append((comp, cands))

        # Step 4: Plan decisions (LLM with ReAct safety gate OR deterministic engine)
        planned = self._plan_with_safety_gate(
            parsed=parsed,
            board_qty=board_qty,
            eval_items=eval_items,
            redundant_designators=redundant_designators,
            trace=trace,
        )
        proposals.extend(planned)
        proposals.sort(key=lambda p: p.designator)

        # Compute projected post-optimization costs
        post_components = _simulate_post_components(parsed.components, proposals)
        cost_after = compute_cost_breakdown(
            post_components,
            self.catalog.parts_by_lcsc,
            board_qty=board_qty,
            feeder_fee_per_extended_cny=self.feeder_fee_cny,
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
    ) -> OptimizationResult:
        """Run full BOM optimization directly against a live open EasyEDA Pro GUI session."""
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
                    x=float(item.get("x", 0.0)),
                    y=float(item.get("y", 0.0)),
                    rotation=float(item.get("rotation", 0.0)),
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
        risks = _detect_risks(components, self.catalog)
        consolidations = find_consolidation_groups(components)
        redundant_designators = {d for g in consolidations for d in g["designators"]}

        eval_items: list[tuple[BomComponent, list[CatalogPart]]] = []
        proposals: list[ReplacementProposal] = []
        for comp in components:
            cur_part = self.catalog.get(comp.lcsc_part)
            if self.policy.is_designator_locked(comp.designator):
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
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
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
                        original_value=comp.value,
                        reason=f"位于精密/射频保护网络 `{prot_net}`（匹配 protected_net_prefixes），保守锁定原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["PROTECTED_NET_POLICY"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
                continue
            if not _needs_optimization(comp, cur_part, redundant_designators):
                proposals.append(
                    ReplacementProposal(
                        designator=comp.designator,
                        unique_id=comp.unique_id,
                        primitive_id=comp.primitive_id,
                        doc_uuid=comp.doc_uuid,
                        action="keep",
                        original_lcsc=comp.lcsc_part,
                        original_class=cur_part.jlc_part_class if cur_part else comp.jlc_part_class,
                        original_package=normalize_package(comp.package or comp.footprint_name),
                        original_value=comp.value,
                        reason="已是立创基础库现货器件，保持原选型。",
                        safety=SafetyCheckResult(passed=True, checked_rules=["SKIP_ALREADY_BASIC"]),
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )
            else:
                eval_items.append((comp, self.catalog.find_candidates(comp, max_results=6)))

        proposals.extend(
            self._plan_with_safety_gate(parsed_live, board_qty, eval_items, redundant_designators, trace)
        )
        proposals.sort(key=lambda p: p.designator)

        post_components = _simulate_post_components(components, proposals)
        cost_after = compute_cost_breakdown(
            post_components, self.catalog.parts_by_lcsc, board_qty=board_qty, feeder_fee_per_extended_cny=self.feeder_fee_cny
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

        llm_decisions_by_des: dict[str, dict[str, Any]] = {}
        use_llm = self.llm.spec.protocol != "deterministic"

        if use_llm:
            payload = []
            for comp, cands in eval_items:
                cur_part = self.catalog.get(comp.lcsc_part)
                payload.append(
                    {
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
            for item in llm_resp.parsed.get("decisions", []):
                if isinstance(item, dict) and item.get("designator"):
                    llm_decisions_by_des[str(item["designator"])] = item

        results: list[ReplacementProposal] = []
        for comp, cands in eval_items:
            cand_by_lcsc = {p.lcsc_part.upper(): p for p in cands}
            cur_part = self.catalog.get(comp.lcsc_part)
            cur_class = cur_part.jlc_part_class if cur_part else comp.jlc_part_class
            orig_pkg = normalize_package(comp.package or comp.footprint_name)

            # Evaluate all candidates deterministically for safety audit trail & fallback.
            # Backfill any missing electrical spec fields on an ephemeral copy of `comp` from
            # the live-enriched catalog entry of `comp.lcsc_part` so safety checks never miss specs.
            eval_comp = comp
            if cur_part is not None:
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

            if use_llm and comp.designator in llm_decisions_by_des:
                dec = llm_decisions_by_des[comp.designator]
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
                        reason=self._default_keep_reason(comp, rejected_log),
                        safety=SafetyCheckResult(passed=True, checked_rules=["SAFE_KEEP_NO_VALID_SWAP"]),
                        rejected_candidates=rejected_log,
                        llm_provider=self.llm.provider,
                        llm_model=self.llm.model,
                    )
                )

        return results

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
        f"- **运行模式**：`{result.mode}` | **推理引擎**：`{result.provider}` (`{result.model}`)",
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
        "",
        "## 二、 逐器件优化方案与电气安全门禁审计",
        "",
        "| 位号 | 动作 | 原料号 | 目标料号 | 封装 | 门禁 | 工程理由与拦截记录 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for p in result.proposals:
        tgt = f"`{p.target_part.lcsc_part}` ({p.target_part.jlc_part_class})" if p.target_part else "—"
        gate = "PASS" if p.safety.passed else "BLOCKED"
        lines.append(
            f"| `{p.designator}` | `{p.action}` | `{p.original_lcsc}` | {tgt} | {p.original_package} | {gate} | {p.reason} |"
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
