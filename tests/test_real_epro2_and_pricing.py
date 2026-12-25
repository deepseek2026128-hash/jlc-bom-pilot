"""Tests for Item 2 (real .epro2/.epru format hardening) and Item 3 (live LCSC pricing + 24h cache)."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, _simulate_post_components
from jlc_bom_pilot.eprj3.archive import open_project_workspace, pack_epro2
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project, parse_v3_line
from jlc_bom_pilot.eprj3.validator import (
    capture_eda_format_baseline,
    validate_engineering_conservation,
    validate_v3_structure,
    verify_project_after_patch,
)
from jlc_bom_pilot.mcp.server import handle_tool_call
from jlc_bom_pilot.models import BomComponent, CatalogPart, ReplacementProposal, SafetyCheckResult
from jlc_bom_pilot.supply_chain.catalog import PartCatalog
from jlc_bom_pilot.supply_chain.cost_model import compute_cost_breakdown
from jlc_bom_pilot.supply_chain.live_pricing import (
    LivePriceStockClient,
    parse_jlcsearch_price_tiers,
    parse_lcsc_price_tiers,
    select_unit_price_cny,
)


def _v3(outer: dict[str, Any], inner: Any) -> str:
    return (
        json.dumps(outer, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def _build_realistic_epru_epro2(archive_path: Path) -> Path:
    """Build a realistic EasyEDA Pro v3/v4 `.epro2` archive (`project2.json` + `board.epru`)."""
    lines: list[str] = []

    # 1. DEVICE: Extended 10k 0402 resistor (to be upgraded to Basic C25744)
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "DEVICE", "client": "c1", "uuid": "dev_r10k"}))
    lines.append(
        _v3(
            {"type": "META", "id": "META", "ticket": 1},
            {
                "title": "EXT_10K_0402",
                "tags": ["电阻", "贴片电阻"],
                "attributes": {
                    "Supplier Part": "C6961669",
                    "JLCPCB Part Class": "扩展库",
                    "Manufacturer": "UNI-ROYAL",
                    "Manufacturer Part": "0402WGF1002TCE_EXT",
                    "Supplier Footprint": "0402",
                    "Value": "10kΩ",
                    "Tolerance": "±1%",
                    "Power(Watts)": "62.5mW",
                    "Add into BOM": "yes",
                    "Description": "厚膜电阻 10kΩ ±1% 62.5mW",
                },
            },
        )
    )

    # 2. DEVICE: 10uF 0603 50V capacitor on 24V power flag rail (must block 10V/25V Basic caps)
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "DEVICE", "client": "c1", "uuid": "dev_c24v"}))
    lines.append(
        _v3(
            {"type": "META", "id": "META", "ticket": 1},
            {
                "title": "CAP_10UF_50V_0603",
                "tags": ["电容", "贴片电容"],
                "attributes": {
                    "Supplier Part": "C5123456",
                    "JLCPCB Part Class": "Extended Part",
                    "Manufacturer": "Murata",
                    "Manufacturer Part": "GRM188R61H106K",
                    "Supplier Footprint": "0603",
                    "Value": "10uF",
                    "Voltage Rating": "50V",
                    "Temperature Coefficient": "X5R",
                    "Tolerance": "±10%",
                    "Add into BOM": "yes",
                },
            },
        )
    )

    # 3. DEVICE: Potentiometer with Designator R? (MUST NOT be treated as chip resistor!)
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "DEVICE", "client": "c1", "uuid": "dev_pot"}))
    lines.append(
        _v3(
            {"type": "META", "id": "META", "ticket": 1},
            {
                "title": "RS6011SP6003",
                "tags": ["电阻", "可调电阻/电位器"],
                "attributes": {
                    "Supplier Part": "C370993",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0402",
                    "Value": "10kΩ",
                    "Add into BOM": "yes",
                    "Description": "可调电阻/电位器 阻值:10kΩ;",
                },
            },
        )
    )

    # 4. DEVICE: Electrolytic capacitor (MUST NOT be treated as generic MLCC!)
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "DEVICE", "client": "c1", "uuid": "dev_elec"}))
    lines.append(
        _v3(
            {"type": "META", "id": "META", "ticket": 1},
            {
                "title": "ELEC_100UF",
                "tags": ["电容", "铝电解电容"],
                "attributes": {
                    "Supplier Part": "C123456",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                    "Value": "10uF",
                    "Voltage Rating": "50V",
                    "Add into BOM": "yes",
                    "Description": "铝电解电容 10uF 50V",
                },
            },
        )
    )

    # 5. DEVICE: +24V Power Flag
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "DEVICE", "client": "c1", "uuid": "dev_pwr24"}))
    lines.append(
        _v3(
            {"type": "META", "id": "META", "ticket": 1},
            {
                "title": "Power_+24V",
                "attributes": {"Global Net Name": "+24V", "Name": "+24V"},
            },
        )
    )

    # 6. DELETED SCH_PAGE (must be completely skipped!)
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "SCH_PAGE", "client": "c1", "uuid": "page_deleted"}))
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "ghost_c", "ticket": 1},
            {"partId": "p1", "x": 100, "y": 100, "rotation": 0, "attrs": {}},
        )
    )
    lines.append(
        _v3(
            {"type": "ATTR", "id": "a_ghost_d", "ticket": 2},
            {"parentId": "ghost_c", "key": "Designator", "value": "R999"},
        )
    )
    lines.append(
        _v3(
            {"type": "ATTR", "id": "a_ghost_dev", "ticket": 3},
            {"parentId": "ghost_c", "key": "Device", "value": "dev_r10k"},
        )
    )
    lines.append(_v3({"type": "DELETE_DOC", "id": "DELETE_DOC", "ticket": 99}, {"isDelete": True}))

    # 7. ACTIVE SCH_PAGE with real-world V3 quirks:
    #    - `|||` empty deletion lines
    #    - `||` no-trailing-pipe deletion line
    #    - `ATTR` `value: null` inheritance
    #    - `DeviceName: null` in COMPONENT.attrs
    #    - Power flag `+24V` propagating across unlabeled WIRE/LINE graph to C1
    #    - Last line without trailing `|`
    lines.append(_v3({"type": "DOCHEAD"}, {"docType": "SCH_PAGE", "client": "c1", "uuid": "page_active"}))
    lines.append('{"type":"ATTR","id":"del_empty_pipe","ticket":2}|||')
    lines.append('{"type":"ATTR","id":"del_no_trailing","ticket":3}||')

    # R1: Extended 10k 0402 with `DeviceName: null` and `Value: null` (inherits from dev_r10k!)
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "c_r1", "ticket": 10},
            {"partId": "p1", "x": 200, "y": 200, "rotation": 0, "attrs": {"DeviceName": None}},
        )
    )
    lines.append(_v3({"type": "ATTR", "id": "a_r1_des", "ticket": 11}, {"parentId": "c_r1", "key": "Designator", "value": "R1"}))
    lines.append(_v3({"type": "ATTR", "id": "a_r1_uid", "ticket": 12}, {"parentId": "c_r1", "key": "Unique ID", "value": "gge1"}))
    lines.append(_v3({"type": "ATTR", "id": "a_r1_dev", "ticket": 13}, {"parentId": "c_r1", "key": "Device", "value": "dev_r10k"}))
    lines.append(_v3({"type": "ATTR", "id": "a_r1_val", "ticket": 14}, {"parentId": "c_r1", "key": "Value", "value": None}))
    lines.append(_v3({"type": "ATTR", "id": "a_r1_fp", "ticket": 15}, {"parentId": "c_r1", "key": "Footprint", "value": None}))

    # C1 at (500, 300) connected via unlabeled wire to +24V power flag at (500, 500)
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "c_c1", "ticket": 20},
            {"partId": "p2", "x": 500, "y": 300, "rotation": 0, "attrs": {}},
        )
    )
    lines.append(_v3({"type": "ATTR", "id": "a_c1_des", "ticket": 21}, {"parentId": "c_c1", "key": "Designator", "value": "C1"}))
    lines.append(_v3({"type": "ATTR", "id": "a_c1_uid", "ticket": 22}, {"parentId": "c_c1", "key": "Unique ID", "value": "gge2"}))
    lines.append(_v3({"type": "ATTR", "id": "a_c1_dev", "ticket": 23}, {"parentId": "c_c1", "key": "Device", "value": "dev_c24v"}))

    # Power flag +24V at (500, 500)
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "flag_24v", "ticket": 24},
            {"partId": "p_flag", "x": 500, "y": 500, "rotation": 0, "attrs": {}},
        )
    )
    lines.append(_v3({"type": "ATTR", "id": "a_f_dev", "ticket": 25}, {"parentId": "flag_24v", "key": "Device", "value": "dev_pwr24"}))
    lines.append(_v3({"type": "ATTR", "id": "a_f_gn", "ticket": 26}, {"parentId": "flag_24v", "key": "Global Net Name", "value": None}))

    # R9: Potentiometer (must classify as 'other' and never be replaced with chip resistor)
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "c_pot", "ticket": 30},
            {"partId": "p3", "x": 800, "y": 200, "rotation": 0, "attrs": {}},
        )
    )
    lines.append(_v3({"type": "ATTR", "id": "a_pot_des", "ticket": 31}, {"parentId": "c_pot", "key": "Designator", "value": "R9"}))
    lines.append(_v3({"type": "ATTR", "id": "a_pot_uid", "ticket": 32}, {"parentId": "c_pot", "key": "Unique ID", "value": "gge3"}))
    lines.append(_v3({"type": "ATTR", "id": "a_pot_dev", "ticket": 33}, {"parentId": "c_pot", "key": "Device", "value": "dev_pot"}))

    # C9: Electrolytic capacitor (must classify as 'other' and never be replaced with MLCC)
    lines.append(
        _v3(
            {"type": "COMPONENT", "id": "c_elec", "ticket": 34},
            {"partId": "p4", "x": 950, "y": 200, "rotation": 0, "attrs": {}},
        )
    )
    lines.append(_v3({"type": "ATTR", "id": "a_el_des", "ticket": 35}, {"parentId": "c_elec", "key": "Designator", "value": "C9"}))
    lines.append(_v3({"type": "ATTR", "id": "a_el_uid", "ticket": 36}, {"parentId": "c_elec", "key": "Unique ID", "value": "gge4"}))
    lines.append(_v3({"type": "ATTR", "id": "a_el_dev", "ticket": 37}, {"parentId": "c_elec", "key": "Device", "value": "dev_elec"}))

    # Unlabeled wire connecting (500, 500) -> (500, 400) -> (500, 320) (within 65 units of C1 at 500,300)
    lines.append(_v3({"type": "WIRE", "id": "w1", "ticket": 40}, {"zIndex": 1}))
    lines.append(_v3({"type": "ATTR", "id": "a_w1_net", "ticket": 41}, {"parentId": "w1", "key": "NET", "value": ""}))
    lines.append(
        _v3(
            {"type": "LINE", "id": "l1", "ticket": 42},
            {"startX": 500, "startY": 500, "endX": 500, "endY": 400, "lineGroup": "w1"},
        )
    )
    # Intentionally omit trailing `|` on final line (matches official EasyEDA Pro P1.esch2 L399 quirk!)
    last_line = _v3(
        {"type": "LINE", "id": "l2", "ticket": 43},
        {"startX": 500, "startY": 400, "endX": 500, "endY": 320, "lineGroup": "w1"},
    )[:-1]
    lines.append(last_line)

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("project2.json", json.dumps({"title": "RealBoardEpru", "editorVersion": "4.1.46"}))
        zf.writestr("RealBoardEpru.epru", ("\n".join(lines) + "\n").encode("utf-8"))
    return archive_path


class TestLivePriceStockClient(unittest.TestCase):
    def test_price_tiers_parsing_and_volume_breaks(self) -> None:
        tiers = parse_jlcsearch_price_tiers("1-999:0.0010,1000-2999:0.0007,10000-:0.0005", usd_to_cny=7.0)
        self.assertEqual(len(tiers), 3)
        self.assertAlmostEqual(select_unit_price_cny(tiers, 5, 99.0), 0.007, places=5)
        self.assertAlmostEqual(select_unit_price_cny(tiers, 1500, 99.0), 0.0049, places=5)
        self.assertAlmostEqual(select_unit_price_cny(tiers, 20000, 99.0), 0.0035, places=5)

        lcsc_tiers = parse_lcsc_price_tiers(
            [{"ladder": 100, "usdPrice": 0.01}, {"ladder": 1000, "usdPrice": 0.006}], usd_to_cny=7.0
        )
        # Below min ladder (qty=5) falls back cleanly to lowest ladder
        self.assertAlmostEqual(select_unit_price_cny(lcsc_tiers, 5, 99.0), 0.07, places=5)
        self.assertAlmostEqual(select_unit_price_cny(lcsc_tiers, 2000, 99.0), 0.042, places=5)

    def test_24h_cache_hit_and_ttl_expiry(self) -> None:
        calls: list[str] = []
        clock = {"t": 1_700_000_000.0}

        def fake_http(url: str, _timeout: float) -> dict[str, Any]:
            calls.append(url)
            return {
                "components": [
                    {
                        "lcsc": 25744,
                        "mfr": "0402WGF1002TCE",
                        "package": "0402",
                        "description": "10kΩ 50V 62.5mW ±1% 0402 Chip Resistor",
                        "stock": 36_000_000,
                        "price": "1-999:0.001,1000-:0.0005",
                        "is_basic": True,
                        "is_preferred": False,
                        "price_checked_at": "2026-12-25T16:00:00Z",
                    }
                ]
            }

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "pricing_cache.json"
            client = LivePriceStockClient(
                cache_path=cache_file,
                cache_ttl_sec=86400,
                usd_to_cny=7.0,
                http_get_json=fake_http,
                now_fn=lambda: clock["t"],
            )
            quotes1, stats1 = client.fetch_batch(["C25744", "C9900001298"])  # fake code must be skipped
            self.assertEqual(len(calls), 1)
            self.assertEqual(stats1["live_jlcsearch_hits"], 1)
            self.assertEqual(stats1["cache_hits"], 0)
            self.assertEqual(quotes1["C25744"].stock, 36_000_000)
            self.assertTrue(quotes1["C25744"].is_basic)
            self.assertTrue(cache_file.exists())

            # Second client instance reading persisted disk cache 1 hour later -> 0 HTTP calls!
            clock["t"] += 3600.0
            client2 = LivePriceStockClient(
                cache_path=cache_file,
                cache_ttl_sec=86400,
                usd_to_cny=7.0,
                http_get_json=fake_http,
                now_fn=lambda: clock["t"],
            )
            quotes2, stats2 = client2.fetch_batch(["C25744"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(stats2["cache_hits"], 1)
            self.assertEqual(quotes2["C25744"].source, "cached_24h")

            # After 25 hours -> cache expired -> re-fetches live
            clock["t"] += 86401.0
            quotes3, stats3 = client2.fetch_batch(["C25744"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(stats3["live_jlcsearch_hits"], 1)
            self.assertEqual(quotes3["C25744"].source, "live_jlcsearch")

    def test_lcsc_fallback_and_offline_corrupt_cache_resilience(self) -> None:
        def fallback_http(url: str, _timeout: float) -> dict[str, Any]:
            if "jlcsearch" in url:
                return {"components": []}
            return {
                "code": 200,
                "result": {
                    "productCode": "C777777",
                    "productModel": "CUSTOM-EXT-1",
                    "brandNameEn": "YAGEO",
                    "encapStandard": "0603",
                    "stockNumber": 4200,
                    "productPriceList": [{"ladder": 10, "usdPrice": 0.02}],
                },
            }

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "corrupt_cache.json"
            cache_file.write_text("{NOT_VALID_JSON", encoding="utf-8")

            client = LivePriceStockClient(
                cache_path=cache_file,
                usd_to_cny=7.25,
                http_get_json=fallback_http,
            )
            quotes, stats = client.fetch_batch(["C777777"])
            self.assertEqual(stats["live_lcsc_fallback_hits"], 1)
            self.assertEqual(quotes["C777777"].stock, 4200)
            self.assertEqual(quotes["C777777"].source, "live_lcsc_api")

            # Offline client must never raise
            def offline_http(_url: str, _timeout: float) -> dict[str, Any]:
                raise OSError("Network unreachable")

            offline_client = LivePriceStockClient(
                cache_path=Path(td) / "offline_cache.json",
                http_get_json=offline_http,
            )
            q_off, st_off = offline_client.fetch_batch(["C25744"])
            self.assertEqual(q_off, {})
            self.assertEqual(st_off["misses_or_offline"], 1)

    def test_cost_model_applies_tiered_volume_price_breaks(self) -> None:
        comp = BomComponent(
            primitive_id="p1",
            unique_id="gge1",
            designator="R1",
            sheet_path="s.esch2",
            doc_uuid="d1",
            name="R1",
            value="10kΩ",
            package="0402",
            footprint_name="0402",
            lcsc_part="C25744",
            manufacturer="UNI-ROYAL",
            manufacturer_part="0402WGF1002TCE",
            jlc_part_class="Basic Part",
            component_category="resistor",
        )
        part = CatalogPart(
            lcsc_part="C25744",
            title="10k",
            display_title="10k",
            jlc_part_class="Basic Part",
            unit_price_cny=1.0,
            price_tiers=[
                {"min_qty": 1, "unit_price_cny": 1.0},
                {"min_qty": 100, "unit_price_cny": 0.2},
            ],
        )
        c5 = compute_cost_breakdown([comp], {"C25744": part}, board_qty=5)
        c500 = compute_cost_breakdown([comp], {"C25744": part}, board_qty=500)
        self.assertAlmostEqual(c5.component_cost_cny, 5.0, places=2)
        self.assertAlmostEqual(c500.component_cost_cny, 100.0, places=2)

    def test_catalog_discovers_live_basic_candidates_via_pricing_api(self) -> None:
        def mock_http(url: str, _timeout: float) -> dict[str, Any]:
            if "search=200" in url or "search=C2933534" in url:
                return {
                    "components": [
                        {
                            "lcsc": 17514,
                            "mfr": "0805W8F2000T5E",
                            "package": "0805",
                            "description": "200Ω 150V 125mW Thick Film Resistor ±1% 0805 Chip Resistor",
                            "stock": 5_000_000,
                            "price": "1-999:0.0012",
                            "category": "Resistors",
                            "subcategory": "Chip Resistor",
                            "is_basic": True,
                        },
                        {
                            "lcsc": 2933534,
                            "mfr": "FRC0805J201",
                            "package": "0805",
                            "description": "200Ω 150V 125mW ±5% 0805 Chip Resistor",
                            "stock": 600_000,
                            "price": "1-999:0.0021",
                            "category": "Resistors",
                            "subcategory": "Chip Resistor",
                            "is_basic": False,
                        },
                    ]
                }
            return {"components": []}

        with tempfile.TemporaryDirectory() as td:
            pclient = LivePriceStockClient(cache_path=Path(td) / "c.json", http_get_json=mock_http)
            catalog = PartCatalog(use_live=False, use_live_pricing=True, pricing_client=pclient)
            comp = BomComponent(
                primitive_id="p1",
                unique_id="gge1",
                designator="R10",
                sheet_path="s.epru",
                doc_uuid="d1",
                name="FRC0805J201",
                value="200Ω",
                package="0805",
                footprint_name="0805",
                lcsc_part="C2933534",
                manufacturer="FOJAN",
                manufacturer_part="FRC0805J201",
                jlc_part_class="Extended Part",
                tolerance="±5%",
                power_rating="125mW",
                component_category="resistor",
            )
            info = catalog.enrich_for_components([comp])
            self.assertTrue(info["live_pricing"]["enabled"])
            cands = catalog.find_candidates(comp)
            self.assertTrue(any(p.lcsc_part == "C17514" and p.jlc_part_class == "Basic Part" for p in cands))


class TestRealEpro2FormatHardening(unittest.TestCase):
    def test_parse_v3_line_all_deletion_variants(self) -> None:
        r1 = parse_v3_line('{"type":"ATTR","id":"e1","ticket":5}|||', 1)
        r2 = parse_v3_line('{"type":"ATTR","id":"e2","ticket":6}||', 2)
        r3 = parse_v3_line('{"type":"ATTR","id":"e3","ticket":7}||""|', 3)
        self.assertIsNotNone(r1)
        self.assertTrue(r1.deleted)
        self.assertIsNotNone(r2)
        self.assertTrue(r2.deleted)
        self.assertIsNotNone(r3)
        self.assertTrue(r3.deleted)

    def test_epru_archive_end_to_end_parse_optimize_patch_repack_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_epro2 = _build_realistic_epru_epro2(Path(td) / "real_board.epro2")
            out_epro2 = Path(td) / "real_board_opt.epro2"

            with open_project_workspace(src_epro2, repack_output=out_epro2) as (wd, is_z, out_p):
                self.assertTrue(is_z)
                before = parse_eprj3_project(wd)
                self.assertEqual(before.project_name, "RealBoardEpru")
                by_des = {c.designator: c for c in before.components}

                # Ghost component on DELETE_DOC page must NOT appear
                self.assertNotIn("R999", by_des)
                self.assertEqual(set(by_des.keys()), {"R1", "C1", "R9", "C9"})

                # R1 inherited Value/Supplier Part from DEVICE META despite component ATTR value: null
                self.assertEqual(by_des["R1"].value, "10kΩ")
                self.assertEqual(by_des["R1"].lcsc_part, "C6961669")
                self.assertEqual(by_des["R1"].jlc_part_class, "Extended Part")

                # C1 inferred +24V rail via power flag -> unlabeled wire graph propagation
                self.assertIn("+24V", by_des["C1"].connected_nets)
                self.assertEqual(by_des["C1"].inferred_rail_voltage, 24.0)

                # Potentiometer R9 & Electrolytic cap C9 guarded as 'other' (never misclassified as SMD R/C)
                self.assertEqual(by_des["R9"].component_category, "other")
                self.assertEqual(by_des["C9"].component_category, "other")

                # Optimize & apply patch (tests DeviceName: null & missing trailing `|` handling!)
                agent = BomOptimizationAgent(provider="deterministic", use_live_eda=False)
                res = agent.optimize(wd, board_qty=5, apply=True, verify_with_eda=False)
                self.assertTrue(res.applied)
                self.assertIsNotNone(res.verification)
                self.assertTrue(res.verification.passed)

                prop_by_des = {p.designator: p for p in res.proposals}
                self.assertEqual(prop_by_des["R1"].action, "replace")
                self.assertEqual(prop_by_des["R1"].target_part.lcsc_part, "C25744")
                # C1 on 24V rail (requires >= 36V) must reject 10V/25V 0603 Basic caps & keep safely
                self.assertEqual(prop_by_des["C1"].action, "keep")
                self.assertGreaterEqual(len(prop_by_des["C1"].rejected_candidates), 1)
                # R9 potentiometer & C9 electrolytic cap must be kept untouched
                self.assertEqual(prop_by_des["R9"].action, "keep")
                self.assertEqual(prop_by_des["C9"].action, "keep")

                pack_epro2(wd, out_p)

            # Round-trip re-open packed .epro2 and verify structure + patched attributes
            with open_project_workspace(out_epro2) as (wd2, _, _):
                self.assertTrue(validate_v3_structure(wd2).passed)
                after = parse_eprj3_project(wd2)
                self.assertTrue(validate_engineering_conservation(before, after).passed)
                r1_after = next(c for c in after.components if c.designator == "R1")
                self.assertEqual(r1_after.lcsc_part, "C25744")
                self.assertEqual(r1_after.jlc_part_class, "Basic Part")
                self.assertEqual(r1_after.unique_id, "gge1")

            # Verify MCP tools seamlessly accept `.epro2` archives
            mcp_ins = handle_tool_call("jlc_bom_inspect", {"project_dir": str(src_epro2)})
            self.assertEqual(mcp_ins["component_count"], 4)
            mcp_aud = handle_tool_call("jlc_bom_audit", {"project_dir": str(src_epro2), "board_qty": 5})
            self.assertEqual(mcp_aud["cost"]["total_bom_components"], 4)

    def test_differential_eda_format_validate_ignores_preexisting_catches_new(self) -> None:
        class FakeEdaClient:
            def __init__(self, problems: list[dict[str, Any]]) -> None:
                self.problems = problems

            def is_available(self) -> bool:
                return True

            def format_validate(self, _path: Path) -> dict[str, Any]:
                return {"ok": True, "value": {"problems": self.problems}}

        legacy_err = {
            "severity": "error",
            "code": "SCHEMA_REQUIRED",
            "docUuid": "fp_legacy",
            "type": "PRIMITIVE",
            "id": "['PRIMITIVE','DRC']",
            "field": "display",
            "fileLine": 12,
            "message": "missing display",
        }
        new_patch_err = {
            "severity": "error",
            "code": "SCHEMA_INVALID",
            "docUuid": "page_active",
            "type": "ATTR",
            "id": "bad_attr",
            "field": "key",
            "fileLine": 999,
            "message": "bad attr injected",
        }

        with tempfile.TemporaryDirectory() as td:
            src_epro2 = _build_realistic_epru_epro2(Path(td) / "diff.epro2")
            with open_project_workspace(src_epro2) as (wd, _, _):
                eda = FakeEdaClient([legacy_err])
                baseline = capture_eda_format_baseline(wd, eda)
                self.assertIsNotNone(baseline)
                self.assertEqual(len(baseline), 1)

                # Same legacy error only -> differential gate PASSES with 0 introduced errors
                rep_ok = verify_project_after_patch(wd, eda_client=eda, baseline_eda_errors=baseline)
                self.assertTrue(rep_ok.passed)
                fmt_chk = next(c for c in rep_ok.checks if c.name == "lceda_pro_format_validate")
                self.assertEqual(fmt_chk.details["introduced_errors"], 0)
                self.assertEqual(fmt_chk.details["pre_existing_errors"], 1)

                # Introduce 1 new error -> differential gate FAILS immediately
                eda.problems = [legacy_err, new_patch_err]
                rep_fail = verify_project_after_patch(wd, eda_client=eda, baseline_eda_errors=baseline)
                self.assertFalse(rep_fail.passed)
                fmt_chk2 = next(c for c in rep_fail.checks if c.name == "lceda_pro_format_validate")
                self.assertEqual(fmt_chk2.details["introduced_errors"], 1)

    def test_multisheet_simulate_post_components_no_primitive_id_collision(self) -> None:
        c_sheet1 = BomComponent(
            primitive_id="e1",
            unique_id="gge1",
            designator="R1",
            sheet_path="P1.esch2",
            doc_uuid="sheet_1",
            name="R1",
            value="10k",
            package="0402",
            footprint_name="0402",
            lcsc_part="C6961669",
            manufacturer="A",
            manufacturer_part="A",
            jlc_part_class="Extended Part",
        )
        c_sheet2 = BomComponent(
            primitive_id="e1",
            unique_id="gge2",
            designator="R2",
            sheet_path="P2.esch2",
            doc_uuid="sheet_2",
            name="R2",
            value="10k",
            package="0402",
            footprint_name="0402",
            lcsc_part="C999999",
            manufacturer="B",
            manufacturer_part="B",
            jlc_part_class="Extended Part",
        )
        target = CatalogPart(lcsc_part="C25744", title="10k", display_title="10k", jlc_part_class="Basic Part")
        props = [
            ReplacementProposal(
                designator="R1",
                unique_id="gge1",
                primitive_id="e1",
                doc_uuid="sheet_1",
                action="replace",
                original_lcsc="C6961669",
                original_class="Extended Part",
                original_package="0402",
                original_value="10k",
                target_part=target,
                safety=SafetyCheckResult(passed=True),
            ),
            ReplacementProposal(
                designator="R2",
                unique_id="gge2",
                primitive_id="e1",
                doc_uuid="sheet_2",
                action="keep",
                original_lcsc="C999999",
                original_class="Extended Part",
                original_package="0402",
                original_value="10k",
                target_part=None,
                safety=SafetyCheckResult(passed=True),
            ),
        ]
        post = _simulate_post_components([c_sheet1, c_sheet2], props)
        self.assertEqual(post[0].lcsc_part, "C25744")
        self.assertEqual(post[1].lcsc_part, "C999999")

    def test_semiconductor_and_ldo_realworld_safety_guards(self) -> None:
        from jlc_bom_pilot.supply_chain.electrical_rules import check_electrical_compatibility

        # 1. Unknown SOT-23 3.3V reference (e.g. REF3033 C36658) must NEVER swap to XC6206P332MR
        vref = BomComponent(
            primitive_id="u1",
            unique_id="gge1",
            designator="U23",
            sheet_path="s.epru",
            doc_uuid="d1",
            name="REF3033AIDBZR",
            value="3.3V",
            package="SOT-23",
            footprint_name="SOT-23",
            lcsc_part="C36658",
            manufacturer="TI",
            manufacturer_part="REF3033AIDBZR",
            jlc_part_class="Extended Part",
            output_voltage="3.3V",
            component_category="ldo",
        )
        xc6206 = CatalogPart(
            lcsc_part="C5446",
            title="XC6206P332MR",
            display_title="XC6206P332MR",
            package="SOT-23",
            manufacturer_part="XC6206P332MR",
            jlc_part_class="Basic Part",
            output_voltage="3.3V",
            output_current="200mA",
            category="ldo",
            stock=500000,
        )
        chk_ldo = check_electrical_compatibility(vref, xc6206)
        self.assertFalse(chk_ldo.passed)
        self.assertTrue(any("Unverified LDO pinout family" in f for f in chk_ldo.hard_failures))

        # 2. Zener diode must NEVER swap to Schottky diode even in same SMA package
        zener = BomComponent(
            primitive_id="d1",
            unique_id="gge2",
            designator="D2",
            sheet_path="s.epru",
            doc_uuid="d1",
            name="1N4733A",
            value="5.1V",
            package="SMA",
            footprint_name="SMA",
            lcsc_part="C100001",
            manufacturer="MDD",
            manufacturer_part="1N4733A",
            jlc_part_class="Extended Part",
            description="稳压二极管 5.1V",
            component_category="diode",
        )
        ss34 = CatalogPart(
            lcsc_part="C8678",
            title="SS34",
            display_title="SS34",
            package="SMA",
            manufacturer_part="SS34",
            jlc_part_class="Basic Part",
            description="肖特基二极管 40V 3A",
            voltage_rating="40V",
            output_current="3A",
            category="diode",
            stock=500000,
        )
        chk_zener = check_electrical_compatibility(zener, ss34)
        self.assertFalse(chk_zener.passed)
        self.assertTrue(any("ZENER" in f for f in chk_zener.hard_failures))

        # 3. P-channel MOSFET must NEVER swap to N-channel MOSFET
        pmos = BomComponent(
            primitive_id="q1",
            unique_id="gge3",
            designator="Q1",
            sheet_path="s.epru",
            doc_uuid="d1",
            name="AO3401A",
            value="AO3401A",
            package="SOT-23",
            footprint_name="SOT-23",
            lcsc_part="C15127",
            manufacturer="AOS",
            manufacturer_part="AO3401A",
            jlc_part_class="Extended Part",
            description="P沟道 -30V -4A",
            component_category="mosfet",
        )
        nmos = CatalogPart(
            lcsc_part="C20917",
            title="AO3400A",
            display_title="AO3400A",
            package="SOT-23",
            manufacturer_part="AO3400A",
            jlc_part_class="Basic Part",
            description="N沟道 30V 5.8A",
            voltage_rating="30V",
            output_current="5.8A",
            category="mosfet",
            stock=500000,
        )
        chk_mos = check_electrical_compatibility(pmos, nmos)
        self.assertFalse(chk_mos.passed)
        self.assertTrue(any("channel polarity mismatch" in f for f in chk_mos.hard_failures))


if __name__ == "__main__":
    unittest.main()
