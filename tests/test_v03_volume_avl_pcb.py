"""Comprehensive tests for v0.3.0 features:
- Volume-aware breakeven optimizer & strategies (`auto` / `min_cost` / `max_basic`)
- Verified AVL second-source backups, Supply-Chain Health Score (A-F), & cross-package hints
- Deterministic V3 PCB parser, multi-board SCH<->PCB cross-audit, & JLCPCB CPL CSV exporter
- Upgraded interactive HTML dashboard (SVG chart, Health KPI, XSS safety, client export)
- CLI (`cross-check`, `export-cpl`, `--strategy`) and MCP (`jlc_bom_cross_check`, `jlc_bom_export_cpl`)
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, render_markdown_report
from jlc_bom_pilot.cli import main as cli_main
from jlc_bom_pilot.eprj3.pcb import cross_check_sch_pcb, export_jlc_smt_cpl_csv, parse_pcb_project
from jlc_bom_pilot.mcp.server import handle_jsonrpc_request
from jlc_bom_pilot.models import CatalogPart
from jlc_bom_pilot.reporting import export_jlc_smt_bom_csv, render_html_dashboard
from jlc_bom_pilot.supply_chain.cost_model import compute_health_score, evaluate_group_economics

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


def _v3(outer: dict, inner) -> str:
    return f"{json.dumps(outer, separators=(',', ':'))}||{json.dumps(inner, separators=(',', ':'))}|"


def _write_v3_doc(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def _make_synthetic_sch_pcb_project(
    root: Path,
    *,
    include_drift: bool = False,
    multi_board: bool = False,
) -> Path:
    """Create a realistic V3 `.eprj3` project containing BOARD, SCH, SCH_PAGE, FOOTPRINT, and PCB docs."""
    lines: list[str] = []

    # Shared footprints
    for fp_uuid, fp_title in [("fp_0402", "R0402"), ("fp_0603", "C0603"), ("fp_sot23", "SOT-23")]:
        lines.extend(
            [
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "1"}),
                _v3({"type": "META", "id": "META", "ticket": 1}, {"title": fp_title}),
            ]
        )

    boards = [("brd_main", "MainBoard", "sch_main", "pg_main", "pcb_main", "PCB_Main")]
    if multi_board:
        boards.append(("brd_sub", "SubBoard", "sch_sub", "pg_sub", "pcb_sub", "PCB_Sub"))

    for b_uuid, b_title, s_uuid, pg_uuid, pcb_uuid, pcb_title in boards:
        lines.extend(
            [
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "BOARD", "uuid": b_uuid, "client": "1"}),
                _v3({"type": "META", "id": "META", "ticket": 1}, {"title": b_title}),
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH", "uuid": s_uuid, "client": "1"}),
                _v3({"type": "META", "id": "META", "ticket": 1}, {"title": f"Sch_{b_title}", "board": b_uuid}),
                # Schematic Page
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": pg_uuid, "client": "1"}),
                _v3({"type": "META", "id": "META", "ticket": 1}, {"title": "P1", "schematic": s_uuid}),
                # R1 (0402, gge1)
                _v3({"type": "COMPONENT", "id": "c_r1", "ticket": 1}, {"x": 100, "y": 100, "rotation": 0, "attrs": {}}),
                _v3({"type": "ATTR", "id": "a_r1_1", "ticket": 1}, {"parentId": "c_r1", "key": "Designator", "value": "R1"}),
                _v3({"type": "ATTR", "id": "a_r1_2", "ticket": 1}, {"parentId": "c_r1", "key": "Unique ID", "value": "gge1"}),
                _v3({"type": "ATTR", "id": "a_r1_3", "ticket": 1}, {"parentId": "c_r1", "key": "Value", "value": "10kΩ"}),
                _v3({"type": "ATTR", "id": "a_r1_4", "ticket": 1}, {"parentId": "c_r1", "key": "Supplier Footprint", "value": "0402"}),
                _v3({"type": "ATTR", "id": "a_r1_5", "ticket": 1}, {"parentId": "c_r1", "key": "Supplier Part", "value": "C25744"}),
                _v3({"type": "ATTR", "id": "a_r1_6", "ticket": 1}, {"parentId": "c_r1", "key": "JLCPCB Part Class", "value": "Basic Part"}),
                # C1 (0603, gge2)
                _v3({"type": "COMPONENT", "id": "c_c1", "ticket": 1}, {"x": 200, "y": 100, "rotation": 0, "attrs": {}}),
                _v3({"type": "ATTR", "id": "a_c1_1", "ticket": 1}, {"parentId": "c_c1", "key": "Designator", "value": "C1"}),
                _v3({"type": "ATTR", "id": "a_c1_2", "ticket": 1}, {"parentId": "c_c1", "key": "Unique ID", "value": "gge2"}),
                _v3({"type": "ATTR", "id": "a_c1_3", "ticket": 1}, {"parentId": "c_c1", "key": "Value", "value": "100nF"}),
                _v3({"type": "ATTR", "id": "a_c1_4", "ticket": 1}, {"parentId": "c_c1", "key": "Supplier Footprint", "value": "0603"}),
                _v3({"type": "ATTR", "id": "a_c1_5", "ticket": 1}, {"parentId": "c_c1", "key": "Supplier Part", "value": "C14663"}),
                # Multi-part U1.1 and U1.2 sharing gge3
                _v3({"type": "COMPONENT", "id": "c_u1a", "ticket": 1}, {"x": 300, "y": 100, "rotation": 0, "attrs": {}}),
                _v3({"type": "ATTR", "id": "a_u1a_1", "ticket": 1}, {"parentId": "c_u1a", "key": "Designator", "value": "U1.1"}),
                _v3({"type": "ATTR", "id": "a_u1a_2", "ticket": 1}, {"parentId": "c_u1a", "key": "Unique ID", "value": "gge3"}),
                _v3({"type": "ATTR", "id": "a_u1a_3", "ticket": 1}, {"parentId": "c_u1a", "key": "Supplier Footprint", "value": "SOT-23"}),
                _v3({"type": "COMPONENT", "id": "c_u1b", "ticket": 1}, {"x": 350, "y": 100, "rotation": 0, "attrs": {}}),
                _v3({"type": "ATTR", "id": "a_u1b_1", "ticket": 1}, {"parentId": "c_u1b", "key": "Designator", "value": "U1.2"}),
                _v3({"type": "ATTR", "id": "a_u1b_2", "ticket": 1}, {"parentId": "c_u1b", "key": "Unique ID", "value": "gge3"}),
                _v3({"type": "ATTR", "id": "a_u1b_3", "ticket": 1}, {"parentId": "c_u1b", "key": "Supplier Footprint", "value": "SOT-23"}),
            ]
        )
        if include_drift and b_uuid == "brd_main":
            # Add R99 missing on PCB
            lines.extend(
                [
                    _v3({"type": "COMPONENT", "id": "c_r99", "ticket": 1}, {"x": 400, "y": 100, "rotation": 0, "attrs": {}}),
                    _v3({"type": "ATTR", "id": "a_r99_1", "ticket": 1}, {"parentId": "c_r99", "key": "Designator", "value": "R99"}),
                    _v3({"type": "ATTR", "id": "a_r99_2", "ticket": 1}, {"parentId": "c_r99", "key": "Unique ID", "value": "gge99"}),
                    _v3({"type": "ATTR", "id": "a_r99_3", "ticket": 1}, {"parentId": "c_r99", "key": "Supplier Footprint", "value": "0402"}),
                ]
            )

        # PCB Document (origin at 100 mil, 200 mil so coordinate subtraction is tested)
        r1_fp = "fp_0603" if (include_drift and b_uuid == "brd_main") else "fp_0402"
        c1_des = "C100" if (include_drift and b_uuid == "brd_main") else "C1"
        lines.extend(
            [
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": pcb_uuid, "client": "1"}),
                _v3({"type": "META", "id": "META", "ticket": 1}, {"title": pcb_title, "board": b_uuid}),
                _v3({"type": "CANVAS", "id": "CANVAS", "ticket": 1}, {"originX": 100.0, "originY": 200.0, "unit": "mil"}),
                _v3({"type": "LAYER", "id": '["LAYER",1]', "ticket": 1}, {"layerId": 1, "layerType": "TOP", "layerName": "Top Layer"}),
                _v3({"type": "LAYER", "id": '["LAYER",2]', "ticket": 1}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom Layer"}),
                # R1 at (200, 300) mil -> relative (100, 100) mil = (2.54, 2.54) mm, Top, angle -90 -> 270
                _v3({"type": "COMPONENT", "id": "p_r1", "ticket": 1}, {"layerId": 1, "x": 200.0, "y": 300.0, "angle": -90, "attrs": {"Unique ID": "gge1"}}),
                _v3({"type": "ATTR", "id": "pa_r1_1", "ticket": 1}, {"parentId": "p_r1", "key": "Designator", "value": "R1"}),
                _v3({"type": "ATTR", "id": "pa_r1_2", "ticket": 1}, {"parentId": "p_r1", "key": "Footprint", "value": r1_fp}),
                # C1 at (300, 400) mil -> relative (200, 200) mil = (5.08, 5.08) mm, Bottom, angle 180
                _v3({"type": "COMPONENT", "id": "p_c1", "ticket": 1}, {"layerId": 2, "x": 300.0, "y": 400.0, "angle": 180, "attrs": {"Unique ID": "gge2"}}),
                _v3({"type": "ATTR", "id": "pa_c1_1", "ticket": 1}, {"parentId": "p_c1", "key": "Designator", "value": c1_des}),
                _v3({"type": "ATTR", "id": "pa_c1_2", "ticket": 1}, {"parentId": "p_c1", "key": "Footprint", "value": "fp_0603"}),
                # U1 single physical footprint for U1.1 / U1.2
                _v3({"type": "COMPONENT", "id": "p_u1", "ticket": 1}, {"layerId": 1, "x": 100.0, "y": 200.0, "angle": -0.0, "attrs": {"Unique ID": "gge3"}}),
                _v3({"type": "ATTR", "id": "pa_u1_1", "ticket": 1}, {"parentId": "p_u1", "key": "Designator", "value": "U1"}),
                _v3({"type": "ATTR", "id": "pa_u1_2", "ticket": 1}, {"parentId": "p_u1", "key": "Footprint", "value": "fp_sot23"}),
                # Mechanical mounting hole (must be excluded from orphan errors & CPL by default)
                _v3({"type": "COMPONENT", "id": "p_hole1", "ticket": 1}, {"layerId": 1, "x": 150.0, "y": 250.0, "angle": 0, "attrs": {"Unique ID": "gge_h1", "Check": "false"}}),
                _v3({"type": "ATTR", "id": "pa_h1_1", "ticket": 1}, {"parentId": "p_hole1", "key": "Designator", "value": "hole1"}),
            ]
        )
        if include_drift and b_uuid == "brd_main":
            # Add orphan D8 on PCB
            lines.extend(
                [
                    _v3({"type": "COMPONENT", "id": "p_d8", "ticket": 1}, {"layerId": 1, "x": 500.0, "y": 500.0, "angle": 90, "attrs": {"Unique ID": "gge888"}}),
                    _v3({"type": "ATTR", "id": "pa_d8_1", "ticket": 1}, {"parentId": "p_d8", "key": "Designator", "value": "D8"}),
                    _v3({"type": "ATTR", "id": "pa_d8_2", "ticket": 1}, {"parentId": "p_d8", "key": "Footprint", "value": "fp_0402"}),
                ]
            )

    _write_v3_doc(root / "unified.epru", lines)
    (root / "project2.json").write_text(json.dumps({"title": "SyntheticPcbBoard"}), encoding="utf-8")
    return root


class TestVolumeBreakevenAndStrategy(unittest.TestCase):
    def test_evaluate_group_economics_exact_breakeven_with_tiers(self) -> None:
        orig = CatalogPart(
            lcsc_part="C_EXT_CHEAP",
            title="EXT",
            display_title="EXT",
            jlc_part_class="Extended Part",
            unit_price_cny=0.002,
            price_tiers=[{"min_qty": 1, "unit_price_cny": 0.002}],
        )
        cand = CatalogPart(
            lcsc_part="C_BASIC_PRICY",
            title="BASIC",
            display_title="BASIC",
            jlc_part_class="Basic Part",
            unit_price_cny=0.015,
            price_tiers=[
                {"min_qty": 1, "unit_price_cny": 0.015},
                {"min_qty": 1000, "unit_price_cny": 0.012},
            ],
        )
        # 20 pcs/board, feeder=¥20. At qty=5 (100 pcs): delta=0.013*100=¥1.30 -> net=+¥18.70
        e5 = evaluate_group_economics(20, orig, cand, board_qty=5, feeder_fee_cny=20.0)
        self.assertGreater(e5["net_savings_cny"], 18.0)
        self.assertIsNotNone(e5["breakeven_qty"])
        be = e5["breakeven_qty"]
        # Verify exact boundary: profitable at be-1, unprofitable at be!
        self.assertGreaterEqual(evaluate_group_economics(20, orig, cand, board_qty=be - 1)["net_savings_cny"], 0.0)
        self.assertLess(evaluate_group_economics(20, orig, cand, board_qty=be)["net_savings_cny"], 0.0)

        # If Basic is strictly cheaper per piece, breakeven_qty must be None (Basic always wins!)
        cheap_basic = CatalogPart(
            lcsc_part="C_BASIC_WIN",
            title="WIN",
            display_title="WIN",
            jlc_part_class="Basic Part",
            unit_price_cny=0.001,
        )
        e_win = evaluate_group_economics(20, orig, cheap_basic, board_qty=500, feeder_fee_cny=20.0)
        self.assertIsNone(e_win["breakeven_qty"])
        self.assertGreater(e_win["net_savings_cny"], 20.0)

    def test_optimizer_strategy_auto_vs_max_basic_and_always_rescues_oos(self) -> None:
        """At qty=5 auto upgrades to Basic; at qty=500 auto guards breakeven while ALWAYS rescuing OOS."""
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "vol_board"
            lines = [
                _v3({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "pg1", "client": "1"}),
            ]
            # 25 identical healthy Extended 10k 0402 resistors (C_CHEAP_EXT: ¥0.002)
            for i in range(1, 26):
                cid = f"c_r{i}"
                lines.extend(
                    [
                        _v3({"type": "COMPONENT", "id": cid, "ticket": 1}, {"x": i * 20, "y": 100, "rotation": 0, "attrs": {}}),
                        _v3({"type": "ATTR", "id": f"a_{i}_1", "ticket": 1}, {"parentId": cid, "key": "Designator", "value": f"R{i}"}),
                        _v3({"type": "ATTR", "id": f"a_{i}_2", "ticket": 1}, {"parentId": cid, "key": "Unique ID", "value": f"gge{i}"}),
                        _v3({"type": "ATTR", "id": f"a_{i}_3", "ticket": 1}, {"parentId": cid, "key": "Value", "value": "10kΩ"}),
                        _v3({"type": "ATTR", "id": f"a_{i}_4", "ticket": 1}, {"parentId": cid, "key": "Supplier Footprint", "value": "0402"}),
                        _v3({"type": "ATTR", "id": f"a_{i}_5", "ticket": 1}, {"parentId": cid, "key": "Supplier Part", "value": "C8880001"}),
                        _v3({"type": "ATTR", "id": f"a_{i}_6", "ticket": 1}, {"parentId": cid, "key": "JLCPCB Part Class", "value": "Extended Part"}),
                    ]
                )
            # 1 OOS Extended resistor (C8880002, stock=0) that MUST be rescued even at qty=500!
            lines.extend(
                [
                    _v3({"type": "COMPONENT", "id": "c_roos", "ticket": 1}, {"x": 600, "y": 100, "rotation": 0, "attrs": {}}),
                    _v3({"type": "ATTR", "id": "a_o_1", "ticket": 1}, {"parentId": "c_roos", "key": "Designator", "value": "R99"}),
                    _v3({"type": "ATTR", "id": "a_o_2", "ticket": 1}, {"parentId": "c_roos", "key": "Unique ID", "value": "gge99"}),
                    _v3({"type": "ATTR", "id": "a_o_3", "ticket": 1}, {"parentId": "c_roos", "key": "Value", "value": "10kΩ"}),
                    _v3({"type": "ATTR", "id": "a_o_4", "ticket": 1}, {"parentId": "c_roos", "key": "Supplier Footprint", "value": "0402"}),
                    _v3({"type": "ATTR", "id": "a_o_5", "ticket": 1}, {"parentId": "c_roos", "key": "Supplier Part", "value": "C8880002"}),
                    _v3({"type": "ATTR", "id": "a_o_6", "ticket": 1}, {"parentId": "c_roos", "key": "JLCPCB Part Class", "value": "Extended Part"}),
                ]
            )
            _write_v3_doc(proj / "sch" / "S1.esch2", lines)

            def _make_agent(strategy: str) -> BomOptimizationAgent:
                ag = BomOptimizationAgent(provider="deterministic", strategy=strategy)
                ag.catalog.parts_by_lcsc["C8880001"] = CatalogPart(
                    lcsc_part="C8880001",
                    title="CHEAP-EXT",
                    display_title="CHEAP-EXT",
                    package="0402",
                    value="10kΩ",
                    tolerance="±1%",
                    jlc_part_class="Extended Part",
                    category="resistor",
                    stock=500000,
                    unit_price_cny=0.001,
                    status="active",
                )
                ag.catalog.parts_by_lcsc["C8880002"] = CatalogPart(
                    lcsc_part="C8880002",
                    title="OOS-EXT",
                    display_title="OOS-EXT",
                    package="0402",
                    value="10kΩ",
                    tolerance="±1%",
                    jlc_part_class="Extended Part",
                    category="resistor",
                    stock=0,
                    unit_price_cny=0.001,
                    status="out_of_stock",
                )
                # Ensure Basic C25744 has a higher unit price so crossover occurs well below 500 pcs
                ag.catalog.parts_by_lcsc["C25744"].unit_price_cny = 0.020
                return ag

            # 1) Prototype qty=5 under auto -> upgrades ALL 25 healthy + 1 OOS to Basic
            res5 = _make_agent("auto").optimize(proj, board_qty=5, apply=False, verify_with_eda=False)
            by5 = {p.designator: p for p in res5.proposals}
            self.assertIn(by5["R1"].action, {"replace", "consolidate"})
            self.assertEqual(by5["R1"].target_part.lcsc_part, "C25744")
            self.assertIsNotNone(by5["R1"].breakeven_qty)
            self.assertGreater(res5.savings_cny, 0.0)

            # 2) Volume qty=500 under auto -> keeps healthy C8880001 (avoids unit-cost loss!) & STILL rescues OOS R99!
            res500_auto = _make_agent("auto").optimize(proj, board_qty=500, apply=False, verify_with_eda=False)
            by500 = {p.designator: p for p in res500_auto.proposals}
            self.assertEqual(by500["R1"].action, "keep")
            self.assertIn("VOLUME_BREAKEVEN_GUARD", by500["R1"].safety.checked_rules)
            # Verified Basic C25744 must still be recorded in AVL alternate_parts!
            self.assertTrue(any(ap.lcsc_part == "C25744" for ap in by500["R1"].alternate_parts))
            # OOS R99 MUST STILL be rescued even at 500 pcs!
            self.assertIn(by500["R99"].action, {"replace", "consolidate"})
            self.assertEqual(by500["R99"].target_part.lcsc_part, "C25744")
            self.assertEqual(res500_auto.cost_after.out_of_stock_count, 0)

            # 3) Volume qty=500 under max_basic -> forces Basic upgrade for all 26 resistors
            res500_max = _make_agent("max_basic").optimize(proj, board_qty=500, apply=False, verify_with_eda=False)
            by500m = {p.designator: p for p in res500_max.proposals}
            self.assertIn(by500m["R1"].action, {"replace", "consolidate"})
            self.assertEqual(res500_max.cost_after.basic_coverage_pct, 100.0)
            # Verify auto actually saved significantly more money than max_basic at 500 pcs!
            self.assertLess(res500_auto.cost_after.total_estimated_cny, res500_max.cost_after.total_estimated_cny)


class TestAvlHealthScoreAndCrossPackageHints(unittest.TestCase):
    def test_health_score_improves_and_cross_package_hint_generated(self) -> None:
        # Empty BOM boundary
        empty_hs = compute_health_score([], {})
        self.assertEqual(empty_hs.score, 100.0)
        self.assertEqual(empty_hs.grade, "A")

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case2"
            shutil.copytree(EXAMPLES / "case2_typec_pd_power", work_dir)
            agent = BomOptimizationAgent(provider="deterministic")
            res = agent.optimize(work_dir, board_qty=5, apply=False, verify_with_eda=False)

            self.assertIsNotNone(res.health_before)
            self.assertIsNotNone(res.health_after)
            self.assertGreater(res.health_after.score, res.health_before.score)
            self.assertGreaterEqual(res.health_after.score, 0.0)
            self.assertLessEqual(res.health_after.score, 100.0)
            self.assertIn(res.health_after.grade, {"A", "B", "C", "D", "F"})

            # Case 2 C1 (0603 10uF 50V on 20V rail) should produce cross-package hint -> 0805 C440198
            self.assertTrue(res.cross_package_hints)
            hint = next(h for h in res.cross_package_hints if "C1" in h["designators"])
            self.assertEqual(hint["original_package"], "0603")
            self.assertEqual(hint["suggested_package"], "0805")
            self.assertEqual(hint["suggested_lcsc"], "C440198")

            # Markdown report renders Health Score, AVL column, and Cross-Package section
            md = render_markdown_report(res)
            self.assertIn("BOM 供应链健康评分", md)
            self.assertIn("已验证备选 AVL", md)
            self.assertIn("跨封装改板降本建议", md)
            self.assertIn("C440198", md)


class TestPcbCrossCheckAndCplExport(unittest.TestCase):
    def test_multiboard_clean_sync_and_cpl_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_synthetic_sch_pcb_project(Path(td) / "mb", include_drift=False, multi_board=True)
            parsed_pcb = parse_pcb_project(proj)
            self.assertEqual(len(parsed_pcb.pcb_docs), 2)
            # Both boards share Unique ID gge1/gge2/gge3 without collision!
            rep = cross_check_sch_pcb(proj)
            self.assertTrue(rep.sync_passed)
            self.assertEqual(rep.pcb_count, 2)
            self.assertEqual(rep.schematic_bom_count, 6)  # 3 physical parts x 2 boards (U1.1/U1.2 merged)
            self.assertEqual(rep.matched_count, 6)
            self.assertEqual(rep.pcb_mechanical_count, 2)  # hole1 x 2 ignored cleanly

            # Export CPL filtered to MainBoard only
            cpl_path = Path(td) / "main_cpl.csv"
            info = export_jlc_smt_cpl_csv(proj, cpl_path, board_filter="MainBoard")
            self.assertEqual(info["placement_count"], 3)
            self.assertEqual(info["top_count"], 2)
            self.assertEqual(info["bottom_count"], 1)

            with cpl_path.open("r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            by_des = {r["Designator"]: r for r in rows}
            # R1: (200-100) mil = 2.54mm, Top, angle -90 -> 270
            self.assertEqual(by_des["R1"]["Mid X"], "2.5400mm")
            self.assertEqual(by_des["R1"]["Mid Y"], "2.5400mm")
            self.assertEqual(by_des["R1"]["Layer"], "Top")
            self.assertEqual(by_des["R1"]["Rotation"], "270")
            # C1: (300-100) mil = 5.08mm, Bottom, angle 180
            self.assertEqual(by_des["C1"]["Mid X"], "5.0800mm")
            self.assertEqual(by_des["C1"]["Layer"], "Bottom")
            self.assertEqual(by_des["C1"]["Rotation"], "180")
            # U1: angle -0.0 -> "0"
            self.assertEqual(by_des["U1"]["Rotation"], "0")
            # Mechanical hole excluded
            self.assertNotIn("hole1", by_des)

    def test_cross_check_detects_missing_orphan_designator_and_footprint_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_synthetic_sch_pcb_project(Path(td) / "drift", include_drift=True, multi_board=False)
            rep = cross_check_sch_pcb(proj)
            self.assertFalse(rep.sync_passed)
            self.assertEqual([x["designator"] for x in rep.missing_on_pcb], ["R99"])
            self.assertEqual([x["designator"] for x in rep.orphan_on_pcb], ["D8"])
            self.assertEqual(len(rep.designator_mismatches), 1)
            self.assertEqual(rep.designator_mismatches[0]["schematic_designator"], "C1")
            self.assertEqual(rep.designator_mismatches[0]["pcb_designator"], "C100")
            self.assertEqual(len(rep.footprint_mismatches), 1)
            self.assertEqual(rep.footprint_mismatches[0]["designator"], "R1")
            self.assertEqual(rep.footprint_mismatches[0]["schematic_package"], "0402")
            self.assertEqual(rep.footprint_mismatches[0]["pcb_normalized_package"], "0603")


class TestDashboardXssCliAndMcpV03(unittest.TestCase):
    def test_html_dashboard_svg_export_and_xss_safe_script_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case2"
            shutil.copytree(EXAMPLES / "case2_typec_pd_power", work_dir)
            agent = BomOptimizationAgent(provider="deterministic")
            res = agent.optimize(work_dir, board_qty=5, apply=False, verify_with_eda=False)
            # Inject hostile </script> payload into a proposal value/reason to prove XSS safety
            res.proposals[0].original_value = "</script><script>alert('xss')</script>"
            vc = [
                {"board_qty": 5, "before_total_cny": 153.12, "after_total_cny": 52.25, "saved_cny": 100.87, "saved_pct": 65.9},
                {"board_qty": 500, "before_total_cny": 1452.5, "after_total_cny": 1264.5, "saved_cny": 188.0, "saved_pct": 12.9},
            ]
            html_out = render_html_dashboard(res, vc)
            self.assertIn("<svg viewBox=", html_out)
            self.assertIn("供应链健康评分", html_out)
            self.assertIn("跨封装改板降本建议", html_out)
            self.assertIn("downloadBomCsv()", html_out)
            self.assertIn("copyLcscList()", html_out)
            # Hostile </script> must NEVER appear raw inside the document!
            self.assertNotIn("<script>alert('xss')</script>", html_out)
            self.assertIn("<\\/script>", html_out)

            # Optional AVL column in BOM CSV export
            from jlc_bom_pilot.eprj3.parser import parse_eprj3_project

            bom_csv = Path(td) / "bom_with_avl.csv"
            export_jlc_smt_bom_csv(parse_eprj3_project(work_dir).components, bom_csv, proposals=res.proposals, include_avl=True)
            header = bom_csv.read_text(encoding="utf-8-sig").splitlines()[0]
            self.assertIn("Backup LCSC (AVL)", header)

    def test_cli_and_mcp_v03_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_synthetic_sch_pcb_project(Path(td) / "cli_pcb", include_drift=False, multi_board=False)
            cpl_cli = Path(td) / "cli_cpl.csv"
            cpl_mcp = Path(td) / "mcp_cpl.csv"

            # CLI cross-check
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["cross-check", str(proj), "--json"])
            self.assertEqual(rc, 0)
            cc_data = json.loads(buf.getvalue())
            self.assertTrue(cc_data["sync_passed"])

            # CLI export-cpl
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["export-cpl", str(proj), "--out", str(cpl_cli)])
            self.assertEqual(rc, 0)
            self.assertTrue(cpl_cli.exists())

            # MCP jlc_bom_cross_check & jlc_bom_export_cpl
            r1 = handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {"name": "jlc_bom_cross_check", "arguments": {"project_dir": str(proj)}},
                }
            )
            self.assertFalse(r1["result"]["isError"])
            self.assertTrue(json.loads(r1["result"]["content"][0]["text"])["sync_passed"])

            r2 = handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 22,
                    "method": "tools/call",
                    "params": {
                        "name": "jlc_bom_export_cpl",
                        "arguments": {"project_dir": str(proj), "output_path": str(cpl_mcp)},
                    },
                }
            )
            self.assertFalse(r2["result"]["isError"])
            self.assertEqual(json.loads(r2["result"]["content"][0]["text"])["placement_count"], 3)
            self.assertTrue(cpl_mcp.exists())


if __name__ == "__main__":
    unittest.main()
