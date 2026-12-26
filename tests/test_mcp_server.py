"""Tests for zero-dependency MCP JSON-RPC 2.0 server."""

import json
import unittest
from pathlib import Path

from jlc_bom_pilot.mcp.server import handle_jsonrpc_request

ROOT = Path(__file__).resolve().parent.parent
CASE1 = str(ROOT / "examples" / "case1_esp32_iot_node")


class TestMcpServer(unittest.TestCase):
    def test_initialize_and_list_tools(self) -> None:
        init_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIsNotNone(init_resp)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "jlc-bom-pilot")

        list_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertEqual(
            tool_names,
            {
                "jlc_bom_inspect",
                "jlc_bom_audit",
                "jlc_bom_optimize",
                "jlc_bom_verify",
                "jlc_catalog_search",
                "jlc_bom_export_csv",
                "jlc_bom_rollback",
                "jlc_bom_cross_check",
                "jlc_bom_export_cpl",
            },
        )

    def test_mcp_tool_audit_and_dry_run_optimize(self) -> None:
        audit_resp = handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "jlc_bom_audit", "arguments": {"project_dir": CASE1, "board_qty": 5}},
            }
        )
        self.assertFalse(audit_resp["result"]["isError"])
        payload = json.loads(audit_resp["result"]["content"][0]["text"])
        self.assertEqual(payload["cost"]["total_bom_components"], 10)

        opt_resp = handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "jlc_bom_optimize", "arguments": {"project_dir": CASE1, "apply": False}},
            }
        )
        self.assertFalse(opt_resp["result"]["isError"])
        opt_data = json.loads(opt_resp["result"]["content"][0]["text"])
        self.assertGreater(opt_data["savings_cny"], 140.0)


if __name__ == "__main__":
    unittest.main()
