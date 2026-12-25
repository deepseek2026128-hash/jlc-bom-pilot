"""Tests for .epro2 ZIP archive roundtrip, .eprj3 manifest file paths, zip-slip protection, demo, and init-policy."""

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from jlc_bom_pilot.cli import main as cli_main
from jlc_bom_pilot.eprj3.archive import extract_epro2_safely, open_project_workspace, pack_epro2
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project

ROOT = Path(__file__).resolve().parent.parent
CASE1 = ROOT / "examples" / "case1_esp32_iot_node"


class TestUxAndEpro2(unittest.TestCase):
    def test_verify_accepts_eprj3_manifest_file_path(self) -> None:
        manifest = CASE1 / "case1_esp32_iot_node.eprj3"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["verify", str(manifest), "--no-eda-verify"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["passed"])

    def test_epro2_archive_optimize_repack_and_reparse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            in_epro2 = Path(td) / "esp32_node.epro2"
            out_epro2 = Path(td) / "esp32_node_opt.epro2"
            pack_epro2(CASE1, in_epro2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "optimize",
                        str(in_epro2),
                        "--apply",
                        "--no-eda-verify",
                        "--output-epro2",
                        str(out_epro2),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(out_epro2.exists())
            payload = json.loads(buf.getvalue())
            self.assertEqual(Path(payload["output_epro2"]).resolve(), out_epro2.resolve())

            # Re-open optimized .epro2 and verify upgrades persisted cleanly without backup junk
            with zipfile.ZipFile(out_epro2, "r") as zf:
                self.assertFalse(any(".jlc_bom_pilot_backup" in n for n in zf.namelist()))
            with open_project_workspace(out_epro2) as (work_dir, is_epro2, _):
                self.assertTrue(is_epro2)
                parsed = parse_eprj3_project(work_dir)
                by_des = {c.designator: c for c in parsed.components}
                self.assertEqual(by_des["R1"].lcsc_part, "C25744")
                self.assertEqual(by_des["U2"].lcsc_part, "C6186")

    def test_epro2_zip_slip_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_zip = Path(td) / "evil.epro2"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                extract_epro2_safely(bad_zip, Path(td) / "out")

    def test_demo_and_init_policy_commands(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo", "--examples-dir", str(ROOT / "examples"), "--no-eda-verify", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(len(data["cases"]), 4)
        self.assertTrue(all(c["verified"] for c in data["cases"]))
        self.assertGreater(data["total_saved_cny"], 500.0)

        with tempfile.TemporaryDirectory() as td:
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["init-policy", td])
            self.assertEqual(rc2, 0)
            self.assertTrue((Path(td) / ".jlc-bom-pilot.json").exists())


if __name__ == "__main__":
    unittest.main()
