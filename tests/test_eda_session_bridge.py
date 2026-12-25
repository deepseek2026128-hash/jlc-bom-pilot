"""Tests for EasyEDA Pro live session discovery and two-stage replacement bridge."""

import unittest
from unittest.mock import patch

from jlc_bom_pilot.eda.client import EasyEdaCliClient


class TestEdaSessionBridge(unittest.TestCase):
    def test_find_alive_user_session_prefers_user_origin(self) -> None:
        client = EasyEdaCliClient(executable="lceda-pro")
        fake_sessions = {
            "ok": True,
            "value": [
                {"sessionId": "cli-dead", "status": "closed", "origin": "cli"},
                {"sessionId": "cli-alive", "status": "alive", "origin": "cli"},
                {"sessionId": "user-alive", "status": "alive", "origin": "user"},
            ],
        }
        with patch.object(client, "list_sessions", return_value=fake_sessions):
            self.assertEqual(client.find_alive_user_session(), "user-alive")

    def test_apply_replacements_in_session_passes_args_and_handles_two_stage_script(self) -> None:
        client = EasyEdaCliClient(executable="lceda-pro")
        captured = {}

        def fake_invoke(session_id, js_code, args_obj=None, timeout_ms=45000):
            captured["session_id"] = session_id
            captured["js_code"] = js_code
            captured["args_obj"] = args_obj
            return {
                "ok": True,
                "value": {
                    "appliedCount": 1,
                    "totalRequested": 1,
                    "results": [
                        {
                            "designator": "R1",
                            "ok": True,
                            "method": "update_after_replace_rejected",
                            "uniqueIdConserved": True,
                            "beforeLcsc": "C6961669",
                            "afterLcsc": "C25744",
                            "afterClass": "Basic Part",
                        }
                    ],
                    "drc": {"totalViolations": 0, "errorCount": 0, "warningCount": 0},
                },
            }

        with patch.object(client, "invoke_js", side_effect=fake_invoke):
            res = client.apply_replacements_in_session(
                session_id="sid-1",
                project_id="proj-1",
                schematic_name="Schematic1",
                page_name="P1",
                replacements=[{"designator": "R1", "targetName": "0402WGF1002TCE", "updatedProperties": {"Supplier Part": "C25744"}}],
                run_drc=True,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["value"]["appliedCount"], 1)
        self.assertIn("REPLACE_REJECTED", captured["js_code"])
        self.assertIn("sch_SourcePrimitiveComponent.update", captured["js_code"])
        self.assertIn("sch_Drc.check", captured["js_code"])
        self.assertEqual(captured["args_obj"]["projectId"], "proj-1")


if __name__ == "__main__":
    unittest.main()
