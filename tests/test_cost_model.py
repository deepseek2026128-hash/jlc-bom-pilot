"""Unit tests for JLCPCB SMT cost accounting & consolidation detection."""

import unittest

from jlc_bom_pilot.models import BomComponent
from jlc_bom_pilot.supply_chain.catalog import PartCatalog
from jlc_bom_pilot.supply_chain.cost_model import compute_cost_breakdown, find_consolidation_groups


def _comp(designator: str, lcsc: str, val: str, pkg: str, jlc_cls: str, cat: str = "resistor") -> BomComponent:
    return BomComponent(
        primitive_id=f"p_{designator}",
        unique_id=f"gge_{designator}",
        designator=designator,
        sheet_path="s.esch2",
        doc_uuid="d1",
        name=val,
        value=val,
        package=pkg,
        footprint_name=pkg,
        lcsc_part=lcsc,
        manufacturer="M",
        manufacturer_part="MPN",
        jlc_part_class=jlc_cls,
        component_category=cat,
    )


class TestCostModel(unittest.TestCase):
    def test_smt_feeder_fee_and_consolidation(self) -> None:
        catalog = PartCatalog(use_live=False)
        comps = [
            _comp("R1", "C6961669", "10kΩ", "0402", "Extended Part"),
            _comp("R2", "C380740", "10kΩ", "0402", "Extended Part"),
            _comp("R3", "C25744", "10kΩ", "0402", "Basic Part"),
        ]
        cost = compute_cost_breakdown(comps, catalog.parts_by_lcsc, board_qty=5, feeder_fee_per_extended_cny=20.0)
        self.assertEqual(cost.unique_extended_count, 2)
        self.assertEqual(cost.unique_basic_count, 1)
        self.assertEqual(cost.smt_feeder_fee_cny, 40.0)
        self.assertAlmostEqual(cost.basic_coverage_pct, 33.33, places=1)

        groups = find_consolidation_groups(comps)
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0]["designators"]), {"R1", "R2", "R3"})


if __name__ == "__main__":
    unittest.main()
