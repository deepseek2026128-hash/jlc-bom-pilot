"""End-to-end acceptance tests for all 3 .eprj3 benchmark cases (AC-01 through AC-05)."""

import shutil
import tempfile
import unittest
from pathlib import Path

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, render_markdown_report
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


class TestAgentEndToEnd(unittest.TestCase):
    def test_case1_esp32_iot_node_cost_and_basic_coverage(self) -> None:
        """AC-03: Basic coverage <35% -> >=85%, SMT feeder fee reduced >=70%."""
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case1"
            shutil.copytree(EXAMPLES / "case1_esp32_iot_node", work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            res = agent.optimize(work_dir, board_qty=5, apply=True, verify_with_eda=False)

            self.assertTrue(res.applied)
            self.assertLess(res.cost_before.basic_coverage_pct, 35.0)
            self.assertGreaterEqual(res.cost_after.basic_coverage_pct, 85.0)
            fee_reduction_pct = (res.feeder_fee_saved_cny / res.cost_before.smt_feeder_fee_cny) * 100.0
            self.assertGreaterEqual(fee_reduction_pct, 70.0)
            self.assertGreater(res.savings_cny, 140.0)

            # ESP32-C3 MCU must stay kept (never blindly swapped)
            by_des = {p.designator: p for p in res.proposals}
            self.assertEqual(by_des["U1"].action, "keep")
            self.assertEqual(by_des["U2"].target_part.lcsc_part, "C6186")
            self.assertIn("JLC-BOM-Pilot", render_markdown_report(res))

    def test_case2_typec_pd_20v_safety_gate(self) -> None:
        """AC-04: Must BLOCK 10V/25V 0603 Basic caps on VBUS_20V (C1), while safely upgrading C2/C3/R1-R3/U2."""
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case2"
            shutil.copytree(EXAMPLES / "case2_typec_pd_power", work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            res = agent.optimize(work_dir, board_qty=5, apply=True, verify_with_eda=False)

            self.assertTrue(res.applied)
            by_des = {p.designator: p for p in res.proposals}

            # C1: 10uF 0603 50V on VBUS_20V MUST be kept; both C19702 (10V) and C96446 (25V) rejected
            self.assertEqual(by_des["C1"].action, "keep")
            rejected_codes = {r["lcsc_part"] for r in by_des["C1"].rejected_candidates}
            self.assertIn("C19702", rejected_codes)
            self.assertIn("C96446", rejected_codes)

            # C2: 10uF 0805 50V on VBUS_20V safely upgraded to Basic C440198 (50V), NOT C15850 (25V)
            self.assertEqual(by_des["C2"].action, "replace")
            self.assertEqual(by_des["C2"].target_part.lcsc_part, "C440198")

            # C3: 100nF 0402 50V X7R on VBUS_20V safely upgraded to Basic C307331 (50V), NOT C1525 (16V)
            self.assertEqual(by_des["C3"].action, "replace")
            self.assertEqual(by_des["C3"].target_part.lcsc_part, "C307331")

            # Reload from disk and double-check C1 stayed untouched while C2/C3 updated
            after = {c.designator: c for c in parse_eprj3_project(work_dir).components}
            self.assertEqual(after["C1"].lcsc_part, "C96123")
            self.assertEqual(after["C2"].lcsc_part, "C440198")
            self.assertEqual(after["C3"].lcsc_part, "C307331")

    def test_case3_shortage_fake_id_and_consolidation(self) -> None:
        """AC-05: Replace OOS (R1, R2) & fake C9900003397 (U1), and consolidate 3x 10k 0402 into C25744."""
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case3"
            shutil.copytree(EXAMPLES / "case3_sensor_hub_shortage", work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            res = agent.optimize(work_dir, board_qty=5, apply=True, verify_with_eda=False)

            self.assertTrue(res.applied)
            self.assertEqual(res.cost_before.unknown_or_fake_count, 1)
            self.assertEqual(res.cost_before.out_of_stock_count, 2)
            self.assertEqual(res.cost_after.unknown_or_fake_count, 0)
            self.assertEqual(res.cost_after.out_of_stock_count, 0)

            by_des = {p.designator: p for p in res.proposals}
            self.assertEqual(by_des["U1"].target_part.lcsc_part, "C6186")
            self.assertEqual(by_des["R1"].target_part.lcsc_part, "C25741")
            self.assertEqual(by_des["R2"].target_part.lcsc_part, "C25905")
            for des in ("R3", "R4", "R5"):
                self.assertEqual(by_des[des].action, "consolidate")
                self.assertEqual(by_des[des].target_part.lcsc_part, "C25744")
            # Unique parts dropped from 9 to 7 (3 distinct 10k merged to 1)
            self.assertEqual(res.cost_before.unique_part_count, 9)
            self.assertEqual(res.cost_after.unique_part_count, 7)


if __name__ == "__main__":
    unittest.main()
