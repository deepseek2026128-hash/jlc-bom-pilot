"""Regression tests for all 12 audited bugs & OptimizationPolicy guardrails."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent
from jlc_bom_pilot.cli import main as cli_main
from jlc_bom_pilot.eprj3.parser import ParsedProject, infer_voltage_from_net_name
from jlc_bom_pilot.llm.providers import LlmResponse, extract_json_object
from jlc_bom_pilot.mcp.server import handle_jsonrpc_request
from jlc_bom_pilot.models import BomComponent, CatalogPart, OptimizationPolicy
from jlc_bom_pilot.supply_chain.cost_model import find_consolidation_groups
from jlc_bom_pilot.supply_chain.electrical_rules import (
    check_electrical_compatibility,
    parse_labeled_voltage_v,
    parse_resistance_ohms,
)

ROOT = Path(__file__).resolve().parent.parent
CASE1 = ROOT / "examples" / "case1_esp32_iot_node"


class TestAuditRegressions(unittest.TestCase):
    def test_bug5_resistance_parser_ignores_package_and_tolerance_numbers(self) -> None:
        self.assertEqual(parse_resistance_ohms("0402 10kΩ"), 10000.0)
        self.assertEqual(parse_resistance_ohms("1% 4.7kΩ"), 4700.0)
        self.assertEqual(parse_resistance_ohms("厚膜电阻;阻值:5.1kΩ;精度:±1%;功率:62.5mW;"), 5100.0)
        self.assertEqual(parse_resistance_ohms("2R2"), 2.2)
        self.assertEqual(parse_resistance_ohms("22Ω"), 22.0)

    def test_bug6_labeled_ldo_output_voltage_not_confused_with_input_voltage(self) -> None:
        desc = "输出极性:正极;工作电压:18V;输出电压:3.3V;输出电流:1A;"
        self.assertEqual(parse_labeled_voltage_v(desc, ("输出电压", "Output Voltage")), 3.3)

    def test_bug8_extract_json_strips_think_block_and_picks_final_json(self) -> None:
        raw = (
            "<think>Let me analyze: ```json\n{\"example\": \"wrong\"}\n```</think>\n"
            "Here is the final answer:\n"
            "```json\n{\"decisions\": [{\"designator\": \"R1\", \"action\": \"replace\"}]}\n```"
        )
        obj = extract_json_object(raw)
        self.assertIn("decisions", obj)
        self.assertEqual(obj["decisions"][0]["designator"], "R1")

    def test_bug10_canonical_consolidation_merges_mixed_unit_and_package_spellings(self) -> None:
        r1 = BomComponent(
            primitive_id="p1", unique_id="gge1", designator="R1", sheet_path="s.esch2", doc_uuid="d1",
            name="10k", value="10k", package="R0402", footprint_name="R0402", lcsc_part="C6961669",
            manufacturer="Y", manufacturer_part="M1", jlc_part_class="Extended Part", component_category="resistor",
        )
        r2 = BomComponent(
            primitive_id="p2", unique_id="gge2", designator="R2", sheet_path="s.esch2", doc_uuid="d1",
            name="10kΩ", value="10kΩ", package="0402", footprint_name="0402", lcsc_part="C380740",
            manufacturer="S", manufacturer_part="M2", jlc_part_class="Extended Part", component_category="resistor",
        )
        c1 = BomComponent(
            primitive_id="p3", unique_id="gge3", designator="C1", sheet_path="s.esch2", doc_uuid="d1",
            name="100nF", value="100nF", package="C0402", footprint_name="C0402", lcsc_part="C159001",
            manufacturer="M", manufacturer_part="M3", jlc_part_class="Extended Part", component_category="capacitor",
        )
        c2 = BomComponent(
            primitive_id="p4", unique_id="gge4", designator="C2", sheet_path="s.esch2", doc_uuid="d1",
            name="0.1uF", value="0.1uF", package="0402", footprint_name="0402", lcsc_part="C307331",
            manufacturer="S", manufacturer_part="M4", jlc_part_class="Basic Part", component_category="capacitor",
        )
        groups = find_consolidation_groups([r1, r2, c1, c2])
        self.assertEqual(len(groups), 2)
        des_sets = [set(g["designators"]) for g in groups]
        self.assertIn({"R1", "R2"}, des_sets)
        self.assertIn({"C1", "C2"}, des_sets)

    def test_bug2_multipart_components_sharing_unique_id_do_not_collide_in_snapshot(self) -> None:
        u3a = BomComponent(
            primitive_id="p_u3a", unique_id="gge42", designator="U3.1", sheet_path="s.esch2", doc_uuid="doc1",
            name="LM358", value="LM358", package="SOIC-8", footprint_name="SOIC-8", lcsc_part="C7950",
            manufacturer="TI", manufacturer_part="LM358", jlc_part_class="Basic Part", component_category="ic",
        )
        u3b = BomComponent(
            primitive_id="p_u3b", unique_id="gge42", designator="U3.2", sheet_path="s.esch2", doc_uuid="doc1",
            name="LM358", value="LM358", package="SOIC-8", footprint_name="SOIC-8", lcsc_part="C7950",
            manufacturer="TI", manufacturer_part="LM358", jlc_part_class="Basic Part", component_category="ic",
        )
        proj = ParsedProject(project_dir="p", project_name="p", components=[u3a, u3b])
        sig = proj.snapshot_signature()
        self.assertEqual(len(sig["components"]), 2)

    def test_bug7_react_retry_exception_safely_falls_back_to_keep(self) -> None:
        agent = BomOptimizationAgent(provider="openai", model="mock", api_key="sk-test", use_live_eda=False)
        calls = {"n": 0}

        def fake_complete(_sys: str, _usr: str) -> LlmResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return LlmResponse(
                    provider="openai", vendor="OpenAI", model="mock", raw_text="{}",
                    parsed={"decisions": [{"designator": "C1", "action": "replace", "target_lcsc": "C19702", "reason": "bad"}]},
                )
            raise RuntimeError("Simulated malformed LLM retry output")

        with patch.object(agent.llm, "complete_json", side_effect=fake_complete):
            res = agent.optimize(ROOT / "examples" / "case2_typec_pd_power", board_qty=5, apply=False)
        c1 = next(p for p in res.proposals if p.designator == "C1")
        self.assertEqual(c1.action, "keep")
        self.assertTrue(any(t.get("step") == "react_retry_error" for t in res.trace))

    def test_bug9_mcp_lifecycle_methods(self) -> None:
        self.assertEqual(handle_jsonrpc_request({"jsonrpc": "2.0", "id": 10, "method": "ping"})["result"], {})
        self.assertEqual(handle_jsonrpc_request({"jsonrpc": "2.0", "id": 11, "method": "resources/list"})["result"], {"resources": []})
        self.assertEqual(handle_jsonrpc_request({"jsonrpc": "2.0", "id": 12, "method": "prompts/list"})["result"], {"prompts": []})

    def test_policy_locks_min_stock_and_project_config_file(self) -> None:
        # 1. Min stock floor blocks low-stock candidate
        orig = BomComponent(
            primitive_id="r1", unique_id="gge1", designator="R1", sheet_path="s.esch2", doc_uuid="d1",
            name="10k", value="10kΩ", package="0402", footprint_name="R0402", lcsc_part="C6961669",
            manufacturer="Y", manufacturer_part="RC", jlc_part_class="Extended Part",
            tolerance="±1%", power_rating="62.5mW", component_category="resistor",
        )
        low_stock_cand = CatalogPart(
            lcsc_part="C25744", title="r", display_title="r", package="0402", jlc_part_class="Basic Part",
            value="10kΩ", tolerance="±1%", power_rating="62.5mW", category="resistor", stock=50,
        )
        chk = check_electrical_compatibility(orig, low_stock_cand, min_stock=500)
        self.assertFalse(chk.passed)
        self.assertTrue(any("min_stock=500" in f for f in chk.hard_failures))

        # 2. Project `.jlc-bom-pilot.json` locks R1 and U2
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case1"
            shutil.copytree(CASE1, work_dir)
            (work_dir / ".jlc-bom-pilot.json").write_text(
                json.dumps({"locked_designators": ["R1", "U2"], "min_stock": 1000, "rail_derating_factor": 1.8}),
                encoding="utf-8",
            )
            policy = OptimizationPolicy.load_from_project(work_dir)
            agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False, policy=policy)
            res = agent.optimize(work_dir, board_qty=5, apply=False)
            by_des = {p.designator: p for p in res.proposals}
            self.assertEqual(by_des["R1"].action, "keep")
            self.assertEqual(by_des["U2"].action, "keep")
            self.assertIn("LOCKED_BY_POLICY", by_des["R1"].safety.checked_rules)
            # Unlocked R2 should still optimize normally
            self.assertEqual(by_des["R2"].action, "replace")

    def test_cli_rejects_invalid_qty(self) -> None:
        rc = cli_main(["optimize", str(CASE1), "--qty", "0"])
        self.assertEqual(rc, 2)

    def test_net_voltage_inference_avoids_false_positives(self) -> None:
        self.assertEqual(infer_voltage_from_net_name("VBUS_20V"), 20.0)
        self.assertEqual(infer_voltage_from_net_name("VDD_3V3"), 3.3)
        self.assertEqual(infer_voltage_from_net_name("+12V"), 12.0)
        self.assertEqual(infer_voltage_from_net_name("GND"), 0.0)
        self.assertIsNone(infer_voltage_from_net_name("REV2"))
        self.assertIsNone(infer_voltage_from_net_name("SPI_MOSI"))


if __name__ == "__main__":
    unittest.main()
