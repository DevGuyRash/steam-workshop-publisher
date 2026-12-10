import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest


class CloudPublishSummary(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "the cloud publisher runs on Ubuntu with Bash")
    def test_run_summary_distinguishes_upload_from_session_and_cleanup(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml").read_text()
        # Run the reporting step's own script, not a copy of its status logic.
        steps = workflow.split("\n      - ")
        reports = [s for s in steps if "$GITHUB_STEP_SUMMARY" in s]
        self.assertEqual(len(reports), 1, "expected one Workshop job summary")
        report = reports[0]
        self.assertIn("if: always() && inputs.publish\n", report)  # skip validation-only runs
        for env, step in (("UPLOAD", "upload"), ("SAVE", "save"), ("CLEAN", "clean")):
            self.assertIn(env + "_OUTCOME: ${{ steps." + step + ".outcome }}", report)
        script = textwrap.dedent(report.split("        run: |\n", 1)[1])
        cases = (
            ("success", "success", "success", "Do not retry the upload"),
            ("success", "failure", "success", "Do not retry the upload"),
            ("success", "success", "failure", "Do not retry the upload"),
            ("success", "failure", "failure", "Do not retry the upload"),
            ("failure", "success", "success", "Check the existing Workshop item before retrying"),
            ("cancelled", "cancelled", "cancelled", "Check the existing Workshop item before retrying"),
            ("skipped", "skipped", "success", "No update was submitted"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "step summary.md"
            for upload, save, clean, notice in cases:
                with self.subTest(upload=upload, save=save, clean=clean):
                    receipt.write_text("")
                    env = {"PATH": os.defpath, "GITHUB_STEP_SUMMARY": str(receipt),
                           "UPLOAD_OUTCOME": upload, "SAVE_OUTCOME": save, "CLEAN_OUTCOME": clean}
                    subprocess.run([shutil.which("bash"), "-euo", "pipefail", "-c", script],
                                   env=env, check=True, capture_output=True, timeout=5)
                    result = receipt.read_text()
                    self.assertIn(notice, result)
                    self.assertEqual("SteamCMD confirmed" in result, upload == "success")
                    self.assertEqual("session-preservation step" in result, save in ("failure", "cancelled"))
                    self.assertEqual("Check the cleanup step" in result, clean in ("failure", "cancelled"))
