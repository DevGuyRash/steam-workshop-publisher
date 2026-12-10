"""Local CLI outcomes when SteamCMD confirms, fails or stops before its scratch can be removed."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith("linux"), "SteamCMD is a Linux-only backend")
class SteamCMDScratchCleanup(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="workshop-scratch-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.addCleanup(self.tmp.chmod, 0o700)
        self.content = self.root / "content"
        self.content.mkdir()
        (self.content / "fixture.txt").write_text("unchanged fixture")
        self.steam = self.root / "fake-steamcmd"
        self.steam.mkdir()

    def publish(self, outcome, deny_cleanup):
        if deny_cleanup:
            self.tmp.chmod(0o500)
            bypasses_permissions = os.access(self.tmp, os.W_OK)
            self.tmp.chmod(0o700)
            if bypasses_permissions:
                self.skipTest("requires an unprivileged filesystem permission boundary")

        launcher = self.steam / "steamcmd.sh"
        launcher.write_text(f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
scratch = Path(os.environ["TMPDIR"])
assert scratch.parent == Path({str(self.tmp)!r}) and (scratch / "upload.vdf").is_file()
if {deny_cleanup!r}:
    scratch.parent.chmod(0o500)
print("fixture-private-output", flush=True)
if {outcome!r} == "cancel":
    os.kill(os.getppid(), signal.SIGTERM)
    time.sleep(20)
elif {outcome!r} == "fail":
    print("ERROR! fixture-private-output")
    raise SystemExit(1)
else:
    print("Success. Published item 1234.")
""")
        launcher.chmod(0o700)
        env = {"HOME": str(self.root), "TMPDIR": str(self.tmp), "PATH": os.defpath,
               "LC_ALL": "C", "PYTHONWARNINGS": "always", "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, str(ROOT / "folder.py"), str(self.content),
                                 "--publish", "--backend", "steamcmd", "--steamcmd-dir", str(self.steam),
                                 "--username", "fixture_hidden_account", "--app-id", "440", "--item-id", "1234"],
                                env=env, capture_output=True, text=True, timeout=10)
        self.tmp.chmod(0o700)
        output = result.stdout + result.stderr
        for private in ("fixture-private-output", "fixture_hidden_account", "Traceback", "ResourceWarning",
                        "Exception ignored in"):
            self.assertNotIn(private, output)
        self.assertEqual((self.content / "fixture.txt").read_text(), "unchanged fixture")
        uploads = self.root / ".local/share/steam-workshop-publisher/uploads"
        if outcome == "confirm":
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("Published content to existing Workshop item 1234", result.stdout)
            self.assertNotIn("snapshot retained", output)
            self.assertEqual(list(uploads.iterdir()), [])
        else:
            self.assertEqual(result.returncode, 128 + signal.SIGTERM if outcome == "cancel" else 1, output)
            self.assertNotIn("Published", result.stdout)
            if outcome == "fail":
                self.assertIn("SteamCMD upload failed", result.stderr)
            stage, = uploads.iterdir()
            self.assertIn(f"snapshot retained at {stage}", result.stderr)
            self.assertEqual((stage / "Contents/fixture.txt").read_text(), "unchanged fixture")

        if deny_cleanup:
            leftover, = self.tmp.iterdir()
            warnings = [line for line in result.stderr.splitlines() if line.lower().startswith("warning:")]
            self.assertEqual(len(warnings), 1, result.stderr)
            self.assertIn(str(leftover), warnings[0])
        else:
            self.assertEqual(list(self.tmp.iterdir()), [])
            self.assertEqual(result.stderr, "")

    def test_confirmed_with_normal_cleanup(self):
        self.publish("confirm", False)

    def test_confirmed_with_cleanup_denied(self):
        self.publish("confirm", True)

    def test_failed_with_cleanup_denied(self):
        self.publish("fail", True)

    def test_cancelled_with_cleanup_denied(self):
        self.publish("cancel", True)
