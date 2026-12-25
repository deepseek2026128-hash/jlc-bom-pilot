"""Tests for .eprj3 V3 log parser, incremental patcher, conservation gate, and rollback."""

import shutil
import tempfile
import unittest
from pathlib import Path

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
from jlc_bom_pilot.eprj3.patcher import apply_proposals_to_eprj3, rollback_backup
from jlc_bom_pilot.eprj3.validator import validate_engineering_conservation, validate_v3_structure

ROOT = Path(__file__).resolve().parent.parent
CASE1 = ROOT / "examples" / "case1_esp32_iot_node"
CASE2 = ROOT / "examples" / "case2_typec_pd_power"


class TestEprj3ParserPatcher(unittest.TestCase):
    def test_parse_case2_rail_voltage_inference(self) -> None:
        parsed = parse_eprj3_project(CASE2)
        self.assertEqual(len(parsed.components), 8)
        by_des = {c.designator: c for c in parsed.components}
        self.assertEqual(by_des["C1"].inferred_rail_voltage, 20.0)
        self.assertEqual(by_des["C2"].inferred_rail_voltage, 20.0)
        self.assertEqual(by_des["C3"].inferred_rail_voltage, 20.0)
        self.assertEqual(by_des["U2"].inferred_rail_voltage, 5.0)
        self.assertIn("VBUS_20V", parsed.nets)

    def test_patch_preserves_unique_id_and_lf_and_passes_conservation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case1"
            shutil.copytree(CASE1, work_dir)
            before = parse_eprj3_project(work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            res = agent.optimize(work_dir, board_qty=5, apply=True, verify_with_eda=False)

            self.assertTrue(res.applied)
            self.assertIsNotNone(res.verification)
            self.assertTrue(res.verification.passed)

            after = parse_eprj3_project(work_dir)
            cons = validate_engineering_conservation(before, after)
            self.assertTrue(cons.passed, cons.errors)

            struct = validate_v3_structure(work_dir)
            self.assertTrue(struct.passed, struct.errors)

            # Verify R1 was upgraded to Basic C25744 while keeping exact Unique ID
            r1_before = next(c for c in before.components if c.designator == "R1")
            r1_after = next(c for c in after.components if c.designator == "R1")
            self.assertEqual(r1_before.unique_id, r1_after.unique_id)
            self.assertEqual(r1_after.lcsc_part, "C25744")
            self.assertEqual(r1_after.jlc_part_class, "Basic Part")

    def test_rollback_on_validation_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case1"
            shutil.copytree(CASE1, work_dir)
            esch = work_dir / "sch" / "MainSchematic" / "Sheet1.esch2"
            orig_bytes = esch.read_bytes()

            before = parse_eprj3_project(work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            dry = agent.optimize(work_dir, board_qty=5, apply=False)
            backup_dir, _ = apply_proposals_to_eprj3(work_dir, dry.proposals, parsed=before)

            # Corrupt file with CRLF + invalid line to simulate failure
            esch.write_bytes(b"CORRUPTED_LINE\r\n")
            self.assertFalse(validate_v3_structure(work_dir).passed)

            # Rollback must restore byte-for-byte original
            rollback_backup(work_dir, backup_dir)
            self.assertEqual(esch.read_bytes(), orig_bytes)
            self.assertTrue(validate_v3_structure(work_dir).passed)


if __name__ == "__main__":
    unittest.main()
