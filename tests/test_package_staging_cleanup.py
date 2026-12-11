"""Exercise the local packaging CLI at the boundary between copy and cleanup."""

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = "FixtureMod-1.2.3.zip"
PAYLOAD = b"fixture payload\x00\xff\n"
NOTES = b"Packaged fixture update.\n"

# Inject only the timing, signal, or primary failure. The subprocess still
# runs the real CLI and real filesystem operations against disposable paths.
CLI_WITH_COPY_HOOK = """
import errno, os, runpy, shutil, signal, sys, tempfile
from pathlib import Path

mode, script, *args = sys.argv[1:]
mode, _, signame = mode.partition(":")
signum = getattr(signal, signame) if signame else None
if signum is not None:
    baseline_handler = signal.default_int_handler if signum == signal.SIGINT else signal.SIG_DFL
    signal.signal(signum, baseline_handler)
output = Path(args[args.index("--out") + 1])
sys.path.insert(0, str(Path(script).parent))
copy = shutil.copyfileobj
copied = set()
package_names = {"FixtureMod-1.2.3.zip", "manifest.json", "release-notes.txt"}

def interrupt():
    os.kill(os.getpid(), signum)

def copy_at_cut_point(src, dst, *args, **kwargs):
    path = Path(dst.name)
    if path.parent != output:
        return copy(src, dst, *args, **kwargs)
    if mode == "primary-failure" and len(copied) == 1:
        dst.write(b"partial")
        raise OSError(errno.ENOSPC, "fixture destination write failed")
    if mode == "during-copy" and len(copied) == 1:
        dst.write(src.read(4))
        dst.flush()
        interrupt()
    if mode == "foreign-output" and len(copied) == 1:
        output.rename(output.with_name("displaced"))
        output.mkdir()
        (output / "foreign").write_bytes(b"keep foreign contents")
        interrupt()
    copy(src, dst, *args, **kwargs)
    dst.flush()
    copied.add(path.name)
    if mode == "cleanup-denied" and copied == package_names:
        output.parent.chmod(0o500)

shutil.copyfileobj = copy_at_cut_point
if mode == "before-output":
    write_bytes = Path.write_bytes
    def after_staged_notes(path, data):
        size = write_bytes(path, data)
        if path.name == "release-notes.txt" and path.parent.name.startswith(".package-"):
            interrupt()
        return size
    Path.write_bytes = after_staged_notes
elif mode == "at-reservation":
    mkdir = Path.mkdir
    def after_output_mkdir(path, *args, **kwargs):
        result = mkdir(path, *args, **kwargs)
        if path == output:
            interrupt()
        return result
    Path.mkdir = after_output_mkdir
elif mode == "after-commit":
    cleanup = tempfile.TemporaryDirectory.cleanup
    def before_completed_cleanup(temporary):
        if Path(temporary.name).parent == output.parent and copied == package_names:
            interrupt()
        return cleanup(temporary)
    tempfile.TemporaryDirectory.cleanup = before_completed_cleanup
elif mode == "restore-handler":
    set_handler = signal.signal
    def before_restore(current, handler):
        if current == signum and handler == baseline_handler and signal.getsignal(current) != handler:
            # SIGTERM is still handled cooperatively until the original restore.
            interrupt()
        return set_handler(current, handler)
    signal.signal = before_restore

sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "qualifies native Linux filesystem outcomes")
class PackageStagingCleanup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="package-cleanup-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.payload = self.root / "content" / "mod.bin"
        self.payload.parent.mkdir()
        self.payload.write_bytes(PAYLOAD)
        self.notes = self.root / "notes.txt"
        self.notes.write_bytes(NOTES)
        self.output = self.root / "out-parent" / "release"
        self.output.parent.mkdir()

    def package(self, mode=None):
        args = [str(ROOT / "package.py"), str(self.payload.parent), "FixtureMod", "1.2.3",
                "--out", str(self.output), "--notes-file", str(self.notes)]
        if mode:
            args = ["-c", CLI_WITH_COPY_HOOK, mode, *args]
        try:
            return subprocess.run(
                [sys.executable, *args], capture_output=True, text=True, timeout=10,
                env={"HOME": str(self.root), "TMPDIR": str(self.root), "PATH": os.defpath,
                     "LC_ALL": "C", "PYTHONWARNINGS": "always", "PYTHONDONTWRITEBYTECODE": "1"})
        finally:
            self.output.parent.chmod(0o700)

    def assert_complete_artifacts(self, result):
        self.assertTrue(self.output.is_dir(), result.stdout + result.stderr)
        artifacts = {path.name: path.read_bytes() for path in self.output.iterdir()}
        self.assertEqual(set(artifacts), {ARCHIVE, "manifest.json", "release-notes.txt"})
        self.assertEqual(artifacts["release-notes.txt"], NOTES)
        with zipfile.ZipFile(self.output / ARCHIVE) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), ["Contents/mod.bin"])
            self.assertEqual(archive.read("Contents/mod.bin"), PAYLOAD)
        self.assertEqual(json.loads(artifacts["manifest.json"]), {
            "id": "FixtureMod", "version": "1.2.3",
            "archiveSha256": hashlib.sha256(artifacts[ARCHIVE]).hexdigest(),
            "notesSha256": hashlib.sha256(NOTES).hexdigest(),
            "files": {"Contents/mod.bin": hashlib.sha256(PAYLOAD).hexdigest()},
        })
        self.assertEqual(self.payload.read_bytes(), PAYLOAD)
        return artifacts

    def assert_package(self, result):
        artifacts = self.assert_complete_artifacts(result)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Packaged 1 files", result.stdout)
        self.assertIn("Attach all three files to GitHub release v1.2.3.", result.stdout)
        return artifacts

    def test_normal_package_has_no_cleanup_warning_and_cannot_be_overwritten(self):
        result = self.package()
        artifacts = self.assert_package(result)
        self.assertEqual(result.stderr, "")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        self.payload.write_bytes(b"different input on repeat")
        retry = self.package()
        self.assertEqual(retry.returncode, 1)
        self.assertEqual(retry.stdout, "")
        self.assertIn("Output already exists", retry.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in self.output.iterdir()}, artifacts)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_cleanup_denial_only_warns_after_committing_valid_package(self):
        self.output.parent.chmod(0o500)
        try:
            bypasses_permissions = os.access(self.output.parent, os.W_OK)
        finally:
            self.output.parent.chmod(0o700)
        if bypasses_permissions:
            self.skipTest("requires an unprivileged filesystem permission boundary")

        result = self.package("cleanup-denied")
        self.assert_package(result)
        stage, = self.output.parent.glob(".package-*")
        warnings = result.stderr.splitlines()
        self.assertEqual(len(warnings), 1, result.stderr)
        self.assertTrue(warnings[0].startswith("Warning: could not remove package staging directory"), result.stderr)
        self.assertIn(str(stage), warnings[0])

    def test_primary_write_failure_is_not_success_and_still_rolls_back(self):
        result = self.package("primary-failure")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.splitlines(), ["[Errno 28] fixture destination write failed"])
        self.assertEqual(list(self.output.parent.iterdir()), [])
        self.assertEqual(self.payload.read_bytes(), PAYLOAD)

    def assert_interrupted(self, phase, signum):
        result = self.package(f"{phase}:{signum.name}")
        self.assertEqual(result.returncode, 128 + signum, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(self.output.parent.glob(".package-*")), [])
        self.assertEqual(self.payload.read_bytes(), PAYLOAD)

    def assert_interruption_allows_retry(self, phase, signum):
        self.assert_interrupted(phase, signum)
        self.assertEqual(list(self.output.parent.iterdir()), [])
        self.assert_package(self.package())

    def test_sigterm_before_output_releases_staging_and_allows_retry(self):
        self.assert_interruption_allows_retry("before-output", signal.SIGTERM)

    def test_sigterm_during_final_copy_rolls_back_and_allows_retry(self):
        self.assert_interruption_allows_retry("during-copy", signal.SIGTERM)

    def test_sighup_during_final_copy_rolls_back_and_allows_retry(self):
        self.assert_interruption_allows_retry("during-copy", signal.SIGHUP)

    def test_sigint_at_output_reservation_rolls_back_and_allows_retry(self):
        self.assert_interruption_allows_retry("at-reservation", signal.SIGINT)

    def test_interrupt_preserves_replaced_output_directory(self):
        self.assert_interrupted("foreign-output", signal.SIGTERM)
        foreign = self.output / "foreign"
        self.assertEqual(list(self.output.iterdir()), [foreign])
        self.assertEqual(foreign.read_bytes(), b"keep foreign contents")
        self.assertTrue(self.output.with_name("displaced").is_dir())

    def assert_late_sigterm_preserves_package(self, phase):
        result = self.package(f"{phase}:SIGTERM")
        self.assert_complete_artifacts(result)
        message = result.stdout + result.stderr
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, message)
        self.assertRegex(result.stderr, r"(?i)\b(?:package|packaging)\b[^\n]*\bcomplet(?:e|ed)\b")
        self.assertIn(str(self.output), result.stderr)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_signal_during_staging_cleanup_preserves_committed_package(self):
        self.assert_late_sigterm_preserves_package("after-commit")

    def test_sigterm_during_handler_restoration_preserves_committed_package(self):
        self.assert_late_sigterm_preserves_package("restore-handler")
