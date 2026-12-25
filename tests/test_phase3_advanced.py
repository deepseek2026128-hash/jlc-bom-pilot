"""Tests for Phase 3 upgrades: Case 4 semiconductor SOA, ReAct LLM self-correction, HTML dashboard, volume curves, BOM CSV, and rollback CLI."""

import csv
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent
from jlc_bom_pilot.cli import main as cli_main
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
from jlc_bom_pilot.llm.providers import LlmResponse
from jlc_bom_pilot.models import BomComponent, CatalogPart
from jlc_bom_pilot.reporting import (
    compute_volume_cost_curve,
    export_jlc_smt_bom_csv,
    render_html_dashboard,
)
from jlc_bom_pilot.supply_chain.electrical_rules import check_electrical_compatibility

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


class TestPhase3Advanced(unittest.TestCase):
    def test_case4_24v_motor_driver_semiconductor_soa_and_rail_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case4"
            shutil.copytree(EXAMPLES / "case4_motor_24v_driver", work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
            res = agent.optimize(work_dir, board_qty=5, apply=True, verify_with_eda=False)

            self.assertTrue(res.applied)
            by_des = {p.designator: p for p in res.proposals}

            # D1: 3A SS34 MUST upgrade to Basic C8678 (3A) and REJECT Basic C2480 (1A SS14)
            self.assertEqual(by_des["D1"].target_part.lcsc_part, "C8678")
            d1_rejected = {r["lcsc_part"] for r in by_des["D1"].rejected_candidates}
            self.assertIn("C2480", d1_rejected)

            # Q1: AO3400A safely upgraded to Basic C20917
            self.assertEqual(by_des["Q1"].target_part.lcsc_part, "C20917")

            # C3 (0603 10uF 50V on 24V rail -> requires >= 36V) MUST be kept!
            self.assertEqual(by_des["C3"].action, "keep")
            # C1 (0805 10uF 50V on 24V rail) safely upgraded to Basic C440198 (50V), blocking C15850 (25V)
            self.assertEqual(by_des["C1"].target_part.lcsc_part, "C440198")
            c1_rejected = {r["lcsc_part"] for r in by_des["C1"].rejected_candidates}
            self.assertIn("C15850", c1_rejected)

            # U1 (DRV8871 motor driver IC) safely kept
            self.assertEqual(by_des["U1"].action, "keep")

    def test_thermal_power_and_mlcc_dc_bias_warnings(self) -> None:
        res_comp = BomComponent(
            primitive_id="r1", unique_id="gge1", designator="R1", sheet_path="s.esch2", doc_uuid="d1",
            name="1k", value="1kΩ", package="0402", footprint_name="R0402", lcsc_part="C106235",
            manufacturer="YAGEO", manufacturer_part="RC", jlc_part_class="Extended Part",
            tolerance="±1%", power_rating="62.5mW", inferred_rail_voltage=24.0, component_category="resistor",
        )
        res_cand = CatalogPart(
            lcsc_part="C11702", title="1k", display_title="1k", package="0402", jlc_part_class="Basic Part",
            value="1kΩ", tolerance="±1%", power_rating="62.5mW", category="resistor", stock=100000,
        )
        chk_r = check_electrical_compatibility(res_comp, res_cand)
        self.assertTrue(chk_r.passed)
        self.assertTrue(any("R06_THERMAL" in w for w in chk_r.warnings))

        cap_comp = BomComponent(
            primitive_id="c1", unique_id="gge2", designator="C1", sheet_path="s.esch2", doc_uuid="d1",
            name="10uF", value="10uF", package="0805", footprint_name="C0805", lcsc_part="C54916824",
            manufacturer="T", manufacturer_part="M", jlc_part_class="Extended Part",
            tolerance="±10%", voltage_rating="50V", dielectric="X5R", inferred_rail_voltage=30.0, component_category="capacitor",
        )
        cap_cand = CatalogPart(
            lcsc_part="C440198", title="10uF", display_title="10uF", package="0805", jlc_part_class="Basic Part",
            value="10uF", tolerance="±10%", voltage_rating="50V", dielectric="X5R", category="capacitor", stock=100000,
        )
        chk_c = check_electrical_compatibility(cap_comp, cap_cand)
        self.assertTrue(chk_c.passed)
        self.assertTrue(any("R07_DC_BIAS" in w for w in chk_c.warnings))

    def test_react_safety_gate_rejects_unsafe_llm_choice_and_self_corrects(self) -> None:
        """Simulate an LLM initially picking unsafe 16V C1525 on 20V rail, then self-correcting to 50V C307331."""
        agent = BomOptimizationAgent(provider="openai", model="mock-gpt", api_key="sk-test", use_live_eda=False)

        call_count = {"n": 0}

        def fake_complete(system_prompt: str, user_prompt: str) -> LlmResponse:
            call_count["n"] += 1
            if call_count["n"] == 1:
                # Initial plan makes a dangerous mistake on C3 (picks 16V C1525 on VBUS_20V!) and C1 (picks 10V C19702!)
                return LlmResponse(
                    provider="openai", vendor="OpenAI", model="mock-gpt", raw_text="{}",
                    parsed={
                        "decisions": [
                            {"designator": "C1", "action": "replace", "target_lcsc": "C19702", "reason": "cheapest 0603 basic"},
                            {"designator": "C3", "action": "replace", "target_lcsc": "C1525", "reason": "cheapest 0402 basic"},
                        ]
                    },
                )
            if "位号 C1 " in user_prompt:
                # Self-correction for C1: accepts gate rejection and keeps original
                return LlmResponse(
                    provider="openai", vendor="OpenAI", model="mock-gpt", raw_text="{}",
                    parsed={"designator": "C1", "action": "keep", "target_lcsc": None, "reason": "无50V 0603基础库，安全保留"},
                )
            # Self-correction for C3: switches from 16V C1525 to safe 50V C307331!
            return LlmResponse(
                provider="openai", vendor="OpenAI", model="mock-gpt", raw_text="{}",
                parsed={"designator": "C3", "action": "replace", "target_lcsc": "C307331", "reason": "改选50V X7R基础库C307331"},
            )

        with patch.object(agent.llm, "complete_json", side_effect=fake_complete):
            res = agent.optimize(EXAMPLES / "case2_typec_pd_power", board_qty=5, apply=False)

        by_des = {p.designator: p for p in res.proposals}
        self.assertEqual(by_des["C1"].action, "keep")
        self.assertEqual(by_des["C1"].retry_count, 1)
        self.assertEqual(by_des["C3"].action, "replace")
        self.assertEqual(by_des["C3"].target_part.lcsc_part, "C307331")
        self.assertEqual(by_des["C3"].retry_count, 1)
        self.assertTrue(any(t.get("step") == "safety_gate_rejection" for t in res.trace))

    def test_html_dashboard_volume_curve_bom_csv_and_cli_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case2"
            shutil.copytree(EXAMPLES / "case2_typec_pd_power", work_dir)
            html_out = Path(td) / "dashboard.html"
            csv_out = Path(td) / "bom_jlc.csv"
            orig_esch = (work_dir / "sch" / "MainSchematic" / "Sheet1.esch2").read_bytes()

            rc = cli_main(
                [
                    "optimize",
                    str(work_dir),
                    "--apply",
                    "--no-eda-verify",
                    "--output-html",
                    str(html_out),
                    "--export-bom",
                    str(csv_out),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(html_out.exists())
            html_text = html_out.read_text(encoding="utf-8")
            self.assertIn("JLC-BOM-Pilot 供应链优化可视化报告", html_text)
            self.assertIn("C19702", html_text)
            self.assertIn("500 片", html_text)

            self.assertTrue(csv_out.exists())
            with csv_out.open("r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertGreaterEqual(len(rows), 5)
            # R1 and R2 should be grouped into one BOM line with Quantity=2
            r_row = next(r for r in rows if r["LCSC Part #"] == "C25905")
            self.assertEqual(r_row["Quantity"], "2")

            # Test CLI rollback restores original byte-for-byte
            rc_rb = cli_main(["rollback", str(work_dir)])
            self.assertEqual(rc_rb, 0)
            self.assertEqual((work_dir / "sch" / "MainSchematic" / "Sheet1.esch2").read_bytes(), orig_esch)


if __name__ == "__main__":
    unittest.main()
