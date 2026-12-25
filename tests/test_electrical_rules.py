"""Unit tests for deterministic electrical & supply-chain safety rules."""

import unittest

from jlc_bom_pilot.models import BomComponent, CatalogPart
from jlc_bom_pilot.supply_chain.electrical_rules import (
    check_electrical_compatibility,
    is_fake_or_invalid_lcsc,
    normalize_package,
    parse_capacitance_farads,
    parse_power_w,
    parse_resistance_ohms,
    parse_tolerance_pct,
    parse_voltage_v,
)


def _make_cap(
    *,
    designator: str = "C1",
    value: str = "10uF",
    package: str = "0603",
    voltage: str = "50V",
    dielectric: str = "X5R",
    rail_v: float | None = 20.0,
) -> BomComponent:
    return BomComponent(
        primitive_id="comp1",
        unique_id="gge1",
        designator=designator,
        sheet_path="sheet.esch2",
        doc_uuid="doc1",
        name="CAP",
        value=value,
        package=package,
        footprint_name=f"C{package}",
        lcsc_part="C96123",
        manufacturer="muRata",
        manufacturer_part="GRM188R61H106MA73D",
        jlc_part_class="Extended Part",
        voltage_rating=voltage,
        dielectric=dielectric,
        tolerance="±20%",
        inferred_rail_voltage=rail_v,
        component_category="capacitor",
    )


class TestElectricalRules(unittest.TestCase):
    def test_unit_parsers(self) -> None:
        self.assertEqual(parse_resistance_ohms("10kΩ"), 10000.0)
        self.assertEqual(parse_resistance_ohms("4K7"), 4700.0)
        self.assertEqual(parse_resistance_ohms("2R2"), 2.2)
        self.assertAlmostEqual(parse_capacitance_farads("100nF") or 0.0, 1e-7, places=12)
        self.assertAlmostEqual(parse_capacitance_farads("0.1uF") or 0.0, 1e-7, places=12)
        self.assertEqual(parse_voltage_v("50V"), 50.0)
        self.assertEqual(parse_voltage_v("1.3V@(1A)"), 1.3)
        self.assertEqual(parse_power_w("62.5mW"), 0.0625)
        self.assertEqual(parse_power_w("1/16W"), 0.0625)
        self.assertEqual(parse_tolerance_pct("±1%"), 1.0)
        self.assertEqual(normalize_package("R0402"), "0402")
        self.assertEqual(normalize_package("SOT-223-3_L6.5"), "SOT-223")
        self.assertEqual(normalize_package("0603x4"), "0603X4")

    def test_reject_fake_c99_and_out_of_stock(self) -> None:
        self.assertTrue(is_fake_or_invalid_lcsc("C9900003397"))
        self.assertFalse(is_fake_or_invalid_lcsc("C25744"))

        orig = _make_cap(value="100nF", package="0402", voltage="16V", dielectric="X7R", rail_v=3.3)
        fake_cand = CatalogPart(
            lcsc_part="C9900009999",
            title="fake",
            display_title="FAKE",
            package="0402",
            jlc_part_class="Basic Part",
            value="100nF",
            voltage_rating="50V",
            dielectric="X7R",
            tolerance="±10%",
            category="capacitor",
            stock=1000,
        )
        res = check_electrical_compatibility(orig, fake_cand)
        self.assertFalse(res.passed)
        self.assertTrue(any("R01" in f for f in res.hard_failures))

    def test_block_20v_pd_rail_voltage_downgrade(self) -> None:
        orig = _make_cap(value="10uF", package="0603", voltage="50V", dielectric="X5R", rail_v=20.0)
        unsafe_10v = CatalogPart(
            lcsc_part="C19702",
            title="cl10a106kp8nnnc",
            display_title="CL10A106KP8NNNC",
            package="0603",
            jlc_part_class="Basic Part",
            value="10uF",
            voltage_rating="10V",
            dielectric="X5R",
            tolerance="±10%",
            category="capacitor",
            stock=100000,
        )
        unsafe_25v = CatalogPart(
            lcsc_part="C96446",
            title="cl10a106ma8nrnc",
            display_title="CL10A106MA8NRNC",
            package="0603",
            jlc_part_class="Basic Part",
            value="10uF",
            voltage_rating="25V",
            dielectric="X5R",
            tolerance="±20%",
            category="capacitor",
            stock=100000,
        )
        res10 = check_electrical_compatibility(orig, unsafe_10v)
        res25 = check_electrical_compatibility(orig, unsafe_25v)
        self.assertFalse(res10.passed)
        self.assertTrue(any("R04" in f for f in res10.hard_failures))
        self.assertFalse(res25.passed)
        self.assertTrue(any("R04" in f for f in res25.hard_failures))

    def test_allow_safe_50v_basic_upgrade_on_20v_rail(self) -> None:
        orig = _make_cap(value="10uF", package="0805", voltage="50V", dielectric="X5R", rail_v=20.0)
        safe_50v = CatalogPart(
            lcsc_part="C440198",
            title="grm21br61h106ke43l",
            display_title="GRM21BR61H106KE43L",
            package="0805",
            jlc_part_class="Basic Part",
            value="10uF",
            voltage_rating="50V",
            dielectric="X5R",
            tolerance="±10%",
            category="capacitor",
            stock=80000,
        )
        res = check_electrical_compatibility(orig, safe_50v)
        self.assertTrue(res.passed, res.hard_failures)

    def test_block_dielectric_and_package_mismatch(self) -> None:
        orig = _make_cap(value="100nF", package="0402", voltage="16V", dielectric="X7R", rail_v=3.3)
        x5r_cand = CatalogPart(
            lcsc_part="C1525",
            title="c",
            display_title="C",
            package="0402",
            jlc_part_class="Basic Part",
            value="100nF",
            voltage_rating="50V",
            dielectric="X5R",
            tolerance="±10%",
            category="capacitor",
            stock=100000,
        )
        res = check_electrical_compatibility(orig, x5r_cand)
        self.assertFalse(res.passed)
        self.assertTrue(any("R07" in f for f in res.hard_failures))

        wrong_pkg = CatalogPart(
            lcsc_part="C14663",
            title="c",
            display_title="C",
            package="0603",
            jlc_part_class="Basic Part",
            value="100nF",
            voltage_rating="50V",
            dielectric="X7R",
            tolerance="±10%",
            category="capacitor",
            stock=100000,
        )
        res_pkg = check_electrical_compatibility(orig, wrong_pkg)
        self.assertFalse(res_pkg.passed)
        self.assertTrue(any("R02" in f for f in res_pkg.hard_failures))


if __name__ == "__main__":
    unittest.main()
