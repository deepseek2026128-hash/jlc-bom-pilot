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

    def test_forensic_audit_pass3_bug_regressions(self) -> None:
        import csv
        from jlc_bom_pilot.eprj3.parser import classify_component
        from jlc_bom_pilot.eprj3.patcher import apply_proposals_to_eprj3
        from jlc_bom_pilot.mcp.server import handle_tool_call
        from jlc_bom_pilot.reporting import export_jlc_smt_bom_csv, render_html_dashboard
        from jlc_bom_pilot.supply_chain.catalog import PartCatalog
        from jlc_bom_pilot.supply_chain.electrical_rules import (
            parse_capacitance_farads,
            parse_labeled_current_a,
            parse_voltage_v,
        )

        # Bug A: Builtin catalog has zero misclassified electrolytic caps or NPN BJTs; BJT Q? != mosfet
        cat = PartCatalog(use_live=False)
        for code in ("C46867109", "C48970727", "C5263900", "C8512"):
            self.assertEqual(cat.get(code).category, "other", f"{code} should be 'other'")
        self.assertEqual(
            classify_component("Q1", "S8050", "晶体管类型:NPN;集电极电流(Ic):600mA;", {}),
            "other",
        )

        # Bug B & D: parse_voltage_v supports 1kV and skips Vf when 直流反向耐压 is labeled
        self.assertEqual(parse_voltage_v("1kV"), 1000.0)
        us1m_desc = "二极管配置:1个独立式;正向压降(Vf):1.65V@1A;直流反向耐压(Vr):1kV;整流电流:1A;"
        self.assertEqual(
            parse_labeled_voltage_v(us1m_desc, ("直流反向耐压", "反向耐压", "Voltage")),
            1000.0,
        )
        self.assertEqual(
            parse_labeled_current_a(us1m_desc, ("平均整流电流", "整流电流", "Current")),
            1.0,
        )

        # Bug C: Red LED must NEVER be swapped to White Basic LED; word boundaries avoid 'soldered' -> 'red'
        red_led = BomComponent(
            primitive_id="led1", unique_id="gge1", designator="LED1", sheet_path="s.esch2", doc_uuid="d1",
            name="LED_RED", value="RED", package="0603", footprint_name="LED0603", lcsc_part="C2286",
            manufacturer="Hubei", manufacturer_part="KT-0603R", jlc_part_class="Extended Part",
            description="发光颜色:红色; 0603 LED", component_category="led",
        )
        white_led = CatalogPart(
            lcsc_part="C2290", title="LED_W", display_title="LED_W", package="0603",
            jlc_part_class="Basic Part", description="发光颜色:白色; soldered 0603 LED",
            category="led", stock=100000,
        )
        chk_led = check_electrical_compatibility(red_led, white_led)
        self.assertFalse(chk_led.passed)
        self.assertTrue(any("LED color" in f for f in chk_led.hard_failures))

        # Bug E: Shorthand capacitance '100n' / '0.1u' / '22p' & milli-ohm '100mR'
        self.assertAlmostEqual(parse_capacitance_farads("100n") or 0.0, 1e-7, places=12)
        self.assertAlmostEqual(parse_capacitance_farads("0.1u") or 0.0, 1e-7, places=12)
        self.assertAlmostEqual(parse_capacitance_farads("22p") or 0.0, 2.2e-11, places=14)
        self.assertIsNone(parse_capacitance_farads("5mm"))
        self.assertAlmostEqual(parse_resistance_ohms("100mR") or 0.0, 0.1, places=6)

        # Bug F: MCP jlc_bom_optimize honors project `.jlc-bom-pilot.json` locks
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / "case1"
            shutil.copytree(CASE1, work_dir)
            (work_dir / ".jlc-bom-pilot.json").write_text(
                json.dumps({"locked_designators": ["R1"]}), encoding="utf-8"
            )
            mcp_res = handle_tool_call("jlc_bom_optimize", {"project_dir": str(work_dir), "apply": False})
            r1_prop = next(p for p in mcp_res["proposals"] if p["designator"] == "R1")
            self.assertEqual(r1_prop["action"], "keep")
            self.assertIn("LOCKED_BY_POLICY", r1_prop["safety"]["checked_rules"])

            # Bug G: No-op patch does NOT create redundant backup directory
            bdir, mods = apply_proposals_to_eprj3(work_dir, [])
            self.assertIsNone(bdir)
            self.assertEqual(mods, [])
            self.assertFalse((work_dir / ".jlc_bom_pilot_backup").exists())

        # Bug I: CSV groups identical LCSC part despite '10k' vs '10kΩ' value spelling,
        # and HTML dashboard formats negative mass-production savings as '增 ¥...'
        c_a = BomComponent(
            primitive_id="p1", unique_id="g1", designator="R1", sheet_path="s", doc_uuid="d1",
            name="10k", value="10k", package="0402", footprint_name="0402", lcsc_part="C25744",
            manufacturer="U", manufacturer_part="M", jlc_part_class="Basic Part", component_category="resistor",
        )
        c_b = BomComponent(
            primitive_id="p2", unique_id="g2", designator="R2", sheet_path="s", doc_uuid="d1",
            name="10kΩ", value="10kΩ", package="0402", footprint_name="0402", lcsc_part="C25744",
            manufacturer="U", manufacturer_part="M", jlc_part_class="Basic Part", component_category="resistor",
        )
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "bom.csv"
            info = export_jlc_smt_bom_csv([c_a, c_b], csv_path)
            self.assertEqual(info["bom_groups"], 1)
            with csv_path.open("r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["Quantity"], "2")

        agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
        dry = agent.optimize(CASE1, board_qty=5, apply=False)
        html_out = render_html_dashboard(
            dry,
            volume_curve=[
                {
                    "board_qty": 500,
                    "before_total_cny": 1000.0,
                    "after_total_cny": 1162.08,
                    "saved_cny": -162.08,
                    "saved_pct": -16.2,
                }
            ],
        )
        self.assertIn("增 ¥162.08 (+16.2%)", html_out)
        self.assertNotIn("省 ¥-162.08", html_out)

        # Bug J: Uppercase ```JSON fence extraction
        obj = extract_json_object('```JSON\n{"decisions": []}\n```')
        self.assertEqual(obj, {"decisions": []})

    def test_fuzz_security_and_boundary_invariants(self) -> None:
        import zipfile
        from jlc_bom_pilot.agent.optimizer import render_markdown_report
        from jlc_bom_pilot.eprj3.archive import pack_epro2
        from jlc_bom_pilot.eprj3.parser import parse_eprj3_project, parse_v3_line
        from jlc_bom_pilot.eprj3.patcher import resolve_backup_snapshot
        from jlc_bom_pilot.supply_chain.cost_model import compute_cost_breakdown
        from jlc_bom_pilot.supply_chain.electrical_rules import parse_capacitance_farads
        from jlc_bom_pilot.supply_chain.live_pricing import parse_jlcsearch_price_tiers, parse_lcsc_price_tiers

        # 1. Rollback backup_id path traversal must be rejected in helper, CLI, and MCP
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj"
            (proj / ".jlc_bom_pilot_backup" / "20261225T000000Z").mkdir(parents=True)
            outside = Path(td) / "outside_secret"
            outside.mkdir()
            (outside / "pwned.txt").write_text("bad", encoding="utf-8")

            with self.assertRaises(ValueError):
                resolve_backup_snapshot(proj, "../../outside_secret")
            with self.assertRaises(ValueError):
                resolve_backup_snapshot(proj, "../outside_secret")
            resp_mcp = handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {
                        "name": "jlc_bom_rollback",
                        "arguments": {"project_dir": str(proj), "backup_id": "../../outside_secret"},
                    },
                }
            )
            self.assertTrue(resp_mcp["result"]["isError"])
            self.assertFalse((proj / "pwned.txt").exists())

            # 2. pack_epro2 targeting a file inside source_dir must NOT include itself recursively
            (proj / "sample.txt").write_text("ok", encoding="utf-8")
            self_zip = proj / "nested_out.epro2"
            pack_epro2(proj, self_zip)
            with zipfile.ZipFile(self_zip, "r") as zf:
                self.assertNotIn("nested_out.epro2", zf.namelist())
                self.assertIn("sample.txt", zf.namelist())

        # 3. MCP strictly rejects board_qty <= 0 and invalid policy parameters
        for bad_qty in (0, -3):
            r_aud = handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {"name": "jlc_bom_audit", "arguments": {"project_dir": str(CASE1), "board_qty": bad_qty}},
                }
            )
            self.assertTrue(r_aud["result"]["isError"])
            r_opt = handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 22,
                    "method": "tools/call",
                    "params": {"name": "jlc_bom_optimize", "arguments": {"project_dir": str(CASE1), "board_qty": bad_qty}},
                }
            )
            self.assertTrue(r_opt["result"]["isError"])

        with self.assertRaises(ValueError):
            compute_cost_breakdown([], {}, board_qty=0)

        # 4. OptimizationPolicy rejects unsafe/corrupt settings
        with self.assertRaises(ValueError):
            OptimizationPolicy(rail_derating_factor=0.5)
        with self.assertRaises(ValueError):
            OptimizationPolicy(rail_derating_factor=float("nan"))
        with self.assertRaises(ValueError):
            OptimizationPolicy(min_stock=-1)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".jlc-bom-pilot.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ValueError):
                OptimizationPolicy.load_from_project(td)

        # 5. parse_v3_line rejects non-dict outer & non-int ticket cleanly with ValueError; null coords survive
        with self.assertRaises(ValueError):
            parse_v3_line("[]||{}|", 1)
        with self.assertRaises(ValueError):
            parse_v3_line('{"type":"ATTR","id":"1","ticket":"bad"}||{}|', 1)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "null_coords.esch2"
            p.write_text(
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SCH_PAGE","uuid":"u1","client":"c1"}|\n'
                '{"type":"COMPONENT","id":"e1","ticket":2}||{"x":null,"y":null,"rotation":null,"attrs":{}}|\n'
                '{"type":"ATTR","id":"a1","ticket":3}||{"parentId":"e1","key":"Designator","value":"R1"}|\n'
                '{"type":"ATTR","id":"a2","ticket":4}||{"parentId":"e1","key":"Value","value":"R47"}|\n',
                encoding="utf-8",
            )
            parsed_null = parse_eprj3_project(td)
            self.assertEqual(len(parsed_null.components), 1)
            self.assertEqual(parsed_null.components[0].x, 0.0)
            self.assertEqual(parsed_null.components[0].rotation, 0.0)

        # 6. NaN / inf prices are filtered out in live_pricing parsers
        self.assertEqual(parse_jlcsearch_price_tiers("1-:NaN,10-:inf,100-:-1"), [])
        self.assertEqual(parse_lcsc_price_tiers([{"ladder": 1, "usdPrice": float("nan")}]), [])

        # 7. Unclosed <think> block never leaks internal reasoning JSON
        with self.assertRaises(ValueError):
            extract_json_object('<think>partial reasoning {"decisions": [{"designator": "R1"}]}')

        # 8. IEC infix passive notations & safe boundary on R0402
        self.assertAlmostEqual(parse_resistance_ohms("R47") or 0.0, 0.47, places=6)
        self.assertAlmostEqual(parse_resistance_ohms("R05") or 0.0, 0.05, places=6)
        self.assertEqual(parse_resistance_ohms("R0402 10kΩ"), 10000.0)
        self.assertAlmostEqual(parse_capacitance_farads("4u7") or 0.0, 4.7e-6, places=12)
        self.assertAlmostEqual(parse_capacitance_farads("2n2") or 0.0, 2.2e-9, places=14)
        self.assertAlmostEqual(parse_capacitance_farads("4p7") or 0.0, 4.7e-12, places=16)

        # 9. Consolidation ignores empty-package components
        c_nopkg1 = BomComponent(
            primitive_id="p1", unique_id="g1", designator="R1", sheet_path="s", doc_uuid="d1",
            name="10k", value="10k", package="", footprint_name="", lcsc_part="C11111",
            manufacturer="A", manufacturer_part="A", jlc_part_class="Extended Part", component_category="resistor",
        )
        c_nopkg2 = BomComponent(
            primitive_id="p2", unique_id="g2", designator="R2", sheet_path="s", doc_uuid="d1",
            name="10k", value="10k", package="", footprint_name="", lcsc_part="C22222",
            manufacturer="B", manufacturer_part="B", jlc_part_class="Extended Part", component_category="resistor",
        )
        self.assertEqual(find_consolidation_groups([c_nopkg1, c_nopkg2]), [])

        # 10. Markdown report escapes pipe characters inside cells
        agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
        dry = agent.optimize(CASE1, board_qty=5, apply=False)
        dry.proposals[0].reason = "A | B\nC"
        md = render_markdown_report(dry)
        self.assertIn("A \\| B C", md)

    def test_pass5_comprehensive_audit_regressions(self) -> None:
        """Pass-5 comprehensive codebase audit regression locks."""
        from jlc_bom_pilot.eprj3.archive import pack_epro2
        from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
        from jlc_bom_pilot.llm.providers import MultiProviderLlmClient
        from jlc_bom_pilot.supply_chain.catalog import _infer_category_from_attrs
        from jlc_bom_pilot.supply_chain.electrical_rules import (
            parse_current_a,
            parse_power_w,
            parse_voltage_v,
        )
        from jlc_bom_pilot.supply_chain.live_pricing import LivePriceStockClient, select_unit_price_cny

        # 1. Greek mu (U+03BC) in parse_current_a must yield 100uA, NEVER 100A!
        self.assertAlmostEqual(parse_current_a("100μA") or 0.0, 1e-4, places=9)
        self.assertAlmostEqual(parse_current_a("100µA") or 0.0, 1e-4, places=9)

        # 2. Zero-denominator power fraction & malformed resistance labels must not crash; overflow never inf
        self.assertIsNone(parse_power_w("1/0W"))
        self.assertIsNone(parse_power_w("0/0W"))
        self.assertIsNone(parse_resistance_ohms("阻值:..."))
        self.assertIsNone(parse_resistance_ohms("阻值:1.2.3kΩ"))
        self.assertIsNone(parse_resistance_ohms("9" * 400 + "Ω"))
        self.assertIsNone(parse_voltage_v("9" * 400 + "V"))
        self.assertIsNone(infer_voltage_from_net_name("VBUS_" + "9" * 400 + "V"))

        # 3. Corrupt price_tiers never crash or return NaN/inf/negative
        bad_tiers = [
            "not_a_dict",
            {"min_qty": None, "unit_price_cny": 0.05},
            {"min_qty": "bad", "unit_price_cny": 0.05},
            {"min_qty": 1, "unit_price_cny": float("nan")},
            {"min_qty": 1, "unit_price_cny": -5.0},
        ]
        cp = CatalogPart(lcsc_part="C1234", title="T", display_title="T", unit_price_cny=0.05, price_tiers=bad_tiers)
        self.assertAlmostEqual(cp.unit_price_for_qty(10), 0.05, places=6)
        self.assertAlmostEqual(select_unit_price_cny(bad_tiers, 10, 0.05), 0.05, places=6)

        # 4. Corrupt pricing cache entries treated cleanly as cache miss
        with tempfile.TemporaryDirectory() as td:
            cpath = Path(td) / "corrupt.json"
            cpath.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {
                            "C14663": {"lcsc_part": "C14663", "stock": 100, "unit_price_cny": 0.01, "fetched_at_epoch": "bad"},
                            "C25744": {"lcsc_part": "C25744", "stock": "bad", "unit_price_cny": 0.01, "fetched_at_epoch": 9e12},
                            "C6186": {"lcsc_part": "C6186", "stock": 100, "unit_price_cny": -1.0, "fetched_at_epoch": 9e12},
                        },
                    }
                ),
                encoding="utf-8",
            )
            lpc = LivePriceStockClient(cache_path=cpath, http_get_json=lambda u, t: (_ for _ in ()).throw(OSError("offline")))
            for code in ("C14663", "C25744", "C6186"):
                self.assertIsNone(lpc.fetch_one(code))

        # 5. Zener diode ("稳压二极管") and voltage ref ("电压基准") must NOT be misclassified as LDO in catalog
        self.assertEqual(_infer_category_from_attrs({"Designator": "D1"}, "稳压二极管 5.1V SOD-123"), "diode")
        self.assertEqual(_infer_category_from_attrs({"Designator": "U2"}, "精密电压基准稳压 TL431 SOT-23"), "other")

        # 6. MCP non-dict request / non-dict params / missing required args return clean JSON-RPC errors
        r_bad_req = handle_jsonrpc_request("not_a_dict")  # type: ignore[arg-type]
        self.assertEqual(r_bad_req["error"]["code"], -32600)
        r_bad_params = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": "bad"})
        self.assertEqual(r_bad_params["error"]["code"], -32602)
        r_missing = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "jlc_bom_inspect", "arguments": {}}})
        self.assertTrue(r_missing["result"]["isError"])
        self.assertIn("project_dir", r_missing["result"]["content"][0]["text"])

        # 7. Google Gemini passes key in x-goog-api-key header (never in URL) and survives usage=null
        captured: dict[str, object] = {}

        def _fake_post(url: str, headers: dict, body: dict, max_retries: int = 2) -> dict:
            captured["url"] = url
            captured["headers"] = headers
            return {
                "candidates": [{"content": {"parts": [{"text": '{"decisions": []}'}]}}],
                "usageMetadata": None,
            }

        gcli = MultiProviderLlmClient(provider="google", api_key="SECRET_GEMINI_KEY")
        gcli._post_json = _fake_post  # type: ignore[method-assign]
        gres = gcli.complete_json("sys", "usr")
        self.assertNotIn("SECRET_GEMINI_KEY", str(captured["url"]))
        self.assertEqual(captured["headers"]["x-goog-api-key"], "SECRET_GEMINI_KEY")  # type: ignore[index]
        self.assertEqual(gres.prompt_tokens, 0)

        # OpenAI response with usage=null also succeeds cleanly
        ocli = MultiProviderLlmClient(provider="openai", api_key="SECRET_OAI")
        ocli._post_json = lambda u, h, b, max_retries=2: {  # type: ignore[method-assign]
            "choices": [{"message": {"content": '{"decisions": []}'}}],
            "usage": None,
        }
        ores = ocli.complete_json("sys", "usr")
        self.assertEqual(ores.prompt_tokens, 0)

        # 8. CLI creates missing parent dirs for --output-html / --output-report AND loads .jlc-bom-pilot.json next to .epro2
        with tempfile.TemporaryDirectory() as td:
            epro2_path = Path(td) / "board.epro2"
            pack_epro2(Path(CASE1), epro2_path)
            # init-policy directly on .epro2 creates sibling .jlc-bom-pilot.json
            rc_pol = cli_main(["init-policy", str(epro2_path)])
            self.assertEqual(rc_pol, 0)
            self.assertTrue((Path(td) / ".jlc-bom-pilot.json").exists())
            nested_html = Path(td) / "nested" / "sub" / "report.html"
            nested_md = Path(td) / "nested" / "sub" / "report.md"
            rc_opt = cli_main(
                [
                    "optimize",
                    str(epro2_path),
                    "--no-eda-verify",
                    "--output-html",
                    str(nested_html),
                    "--output-report",
                    str(nested_md),
                ]
            )
            self.assertEqual(rc_opt, 0)
            self.assertTrue(nested_html.exists())
            self.assertTrue(nested_md.exists())

        # 9. Parser survives non-dict COMPONENT.attrs cleanly
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "weird.esch2").write_text(
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SCH_PAGE","uuid":"u1","client":"c1"}|\n'
                '{"type":"COMPONENT","id":"e1","ticket":2}||{"x":0,"y":0,"rotation":0,"attrs":["not_dict"]}|\n'
                '{"type":"ATTR","id":"a1","ticket":3}||{"parentId":"e1","key":"Designator","value":"R1"}|\n',
                encoding="utf-8",
            )
            self.assertEqual(len(parse_eprj3_project(td).components), 1)


if __name__ == "__main__":
    unittest.main()
