"""Checked release journeys with fixture GitHub data and no real Steam upload."""

from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import desktop
import local as release
import publisher
import test_publisher


class LocalRelease(unittest.TestCase):
    def setUp(self):
        self.fixture = test_publisher.PublisherCLI()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.uploads = self.root / "uploads"
        environment = {**self.fixture.env, "HOME": str(self.root), "USERPROFILE": str(self.root)}
        for substitute in (patch.dict(os.environ, environment), patch.object(release, "UPLOAD_ROOT", self.uploads)):
            substitute.start()
            self.addCleanup(substitute.stop)

    def invoke(self, publish=False):
        arguments = ["local.py", "exampleowner/examplemod", "v0.1.1"]
        if publish:
            arguments += ["--publish", "--backend", "desktop"]
        with patch.object(sys, "argv", arguments):
            release.main()

    def test_local_release_validation_reports_the_configured_target(self):
        temporary = self.root / "validation-tmp"
        temporary.mkdir()
        env = {**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary),
               "WORKSHOP_BACKEND": "steamcmd"}
        for app_id, expected in ((None, "108600"), ("440", "440"), ("0", None)):
            with self.subTest(app_id=app_id):
                self.fixture.configuration()
                config_path = self.root / "configuration.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                if app_id is None:
                    del config["app_id"]
                else:
                    config["app_id"] = app_id
                config_path.write_text(json.dumps(config), encoding="utf-8")

                result = subprocess.run(
                    [sys.executable, release.__file__, "exampleowner/examplemod", "v0.1.1"],
                    env=env, capture_output=True, text=True, timeout=15,
                )
                if expected is None:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("Steam application requires a positive decimal ID", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout.splitlines(), [
                        "Prepared exampleowner/examplemod v0.1.1 for existing Workshop item 1234567890 "
                        f"(configured Steam app {expected})",
                    ])
                self.assertEqual(list(temporary.iterdir()), [])
                self.assertFalse(self.uploads.exists())

    def test_non_object_release_manifest_reports_the_file_and_cleans_dry_run(self):
        temporary = self.root / "validation-tmp"
        temporary.mkdir()
        env = {**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
        manifest = self.fixture.assets / "manifest.json"
        for raw in (b"[]", b"null", b'"metadata"', b"7", b"true"):
            with self.subTest(raw=raw):
                manifest.write_bytes(raw)
                result = subprocess.run(
                    [sys.executable, release.__file__, "exampleowner/examplemod", "v0.1.1"],
                    env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(result.stdout)
                self.assertIn("manifest.json must contain a JSON object", result.stderr)
                self.assertIn("id, version, archiveSha256, and files", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(temporary.iterdir()), [])
                self.assertFalse(self.uploads.exists())
                self.assertEqual(manifest.read_bytes(), raw)

    def test_dry_run_and_confirmed_success_remove_their_release_stages(self):
        created = []
        native_directory = tempfile.mkdtemp
        def directory(*args, **kwargs):
            kwargs.setdefault("dir", self.root)
            result = native_directory(*args, **kwargs)
            created.append(Path(result))
            return result
        with patch.object(release.tempfile, "mkdtemp", side_effect=directory), patch.object(desktop, "run") as backend:
            self.invoke()
        backend.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())
        self.assertFalse(self.uploads.exists())
        observed = []
        def confirmed(app_id, **kwargs):
            observed.append(kwargs["content"].parent)
            self.assertEqual(app_id, "108600")
            self.assertEqual((kwargs["content"] / "mods/ExampleMod/42/mod.info").read_bytes(), b"id=ExampleMod\nmodversion=0.1.1\n")
        with patch.object(desktop, "run", side_effect=confirmed):
            self.invoke(publish=True)
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].parent.exists())
        self.assertEqual(list(self.uploads.iterdir()), [])

    def deny_snapshot_removal(self):
        original = os.rmdir
        def rmdir(path, *args, **kwargs):
            if Path(path).parent == self.uploads:
                raise PermissionError(errno.EACCES, "fixture cleanup denied", path)
            return original(path, *args, **kwargs)
        return patch.object(os, "rmdir", side_effect=rmdir)

    def assert_cleanup_warning(self, diagnostics, work):
        self.assertIn("warning", diagnostics.lower())
        self.assertIn(str(work), diagnostics)
        self.assertIn("fixture cleanup denied", diagnostics)
        self.assertNotIn("Steam may still be reading", diagnostics)

    def test_cleanup_denial_after_confirmed_release_is_only_a_warning(self):
        # Run the fixture gh via Python rather than relying on a POSIX shebang.
        # Run prepare in-process so the same fixture serves both release checks.
        native_run = subprocess.run
        def fixture_run(command, **kwargs):
            if command[0] == "gh":
                return native_run([sys.executable, self.fixture.bin / "gh", *command[1:]], **kwargs)
            self.assertEqual(command[2], "prepare")
            with patch.object(sys, "argv", command[1:]):
                publisher.main()
            return subprocess.CompletedProcess(command, 0)

        output, diagnostics = io.StringIO(), io.StringIO()
        with self.deny_snapshot_removal(), patch.object(subprocess, "run", side_effect=fixture_run), \
             patch.object(desktop, "run") as backend, redirect_stdout(output), redirect_stderr(diagnostics):
            self.invoke(publish=True)
        backend.assert_called_once()
        work = backend.call_args.kwargs["content"].parent.parent
        self.assertEqual(list(self.uploads.iterdir()), [work])
        self.assertIn("Published v0.1.1 to existing Workshop item 1234567890", output.getvalue())
        self.assert_cleanup_warning(diagnostics.getvalue(), work)

    def test_cleanup_denial_does_not_replace_prepare_signal_or_its_diagnostic(self):
        error = subprocess.CalledProcessError(-signal.SIGTERM, ["publisher.py", "prepare"])
        diagnostics = io.StringIO()
        with self.deny_snapshot_removal(), patch.object(subprocess, "run", side_effect=error), \
             patch.object(release, "upload") as backend, redirect_stderr(diagnostics), \
             self.assertRaises(SystemExit) as stopped:
            self.invoke(publish=True)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        backend.assert_not_called()
        self.assertIn(f"release preparation was terminated by signal {signal.SIGTERM}", diagnostics.getvalue())
        work, = self.uploads.iterdir()
        self.assert_cleanup_warning(diagnostics.getvalue(), work)

    def assert_release_staging_failed(self, *, publish):
        output, diagnostics = io.StringIO(), io.StringIO()
        with patch.object(release.subprocess, "run") as prepare, patch.object(release, "upload") as backend, \
             redirect_stdout(output), redirect_stderr(diagnostics), self.assertRaises(SystemExit) as stopped:
            self.invoke(publish=publish)
        self.assertEqual(stopped.exception.code, 1)
        prepare.assert_not_called()
        backend.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        error = diagnostics.getvalue()
        self.assertIn("could not create the release staging directory", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn("Steam may still be reading", error)
        return error

    def test_existing_file_blocks_release_staging_without_touching_the_file(self):
        sentinel = b"do not replace this file"
        self.uploads.write_bytes(sentinel)
        error = self.assert_release_staging_failed(publish=True)
        self.assertIn(str(self.uploads), error)
        self.assertEqual(self.uploads.read_bytes(), sentinel)

    def test_temporary_release_staging_failure_has_no_prepare_or_backend(self):
        for publish in (False, True):
            with self.subTest(publish=publish), \
                 patch.object(release.tempfile, "mkdtemp", side_effect=PermissionError("fixture staging denied")):
                error = self.assert_release_staging_failed(publish=publish)
                self.assertIn("fixture staging denied", error)
                if publish:
                    self.assertIn(str(self.uploads), error)
                    self.assertEqual(list(self.uploads.iterdir()), [])
                else:
                    self.assertFalse(self.uploads.exists())

    def test_preparation_failure_cleans_its_snapshot_without_starting_a_backend(self):
        self.fixture.latest(prerelease=True)
        with patch.object(desktop, "run") as backend:
            with self.assertRaises(SystemExit) as stopped:
                self.invoke(publish=True)
        self.assertEqual(stopped.exception.code, 1)
        backend.assert_not_called()
        self.assertEqual(list(self.uploads.iterdir()), [])

    def test_prepare_preserves_positive_and_signal_exit_status(self):
        for returncode, status, diagnostic in (
            (2, 2, ""),
            (-signal.SIGTERM, 128 + signal.SIGTERM,
             f"Publisher stopped: release preparation was terminated by signal {signal.SIGTERM}\n"),
        ):
            with self.subTest(returncode=returncode):
                diagnostics = io.StringIO()
                error = subprocess.CalledProcessError(returncode, ["publisher.py", "prepare"])
                with patch.object(release.subprocess, "run", side_effect=error), \
                     patch.object(release, "upload") as backend, redirect_stderr(diagnostics):
                    with self.assertRaises(SystemExit) as stopped:
                        self.invoke(publish=True)
                self.assertEqual(stopped.exception.code, status)
                self.assertEqual(diagnostics.getvalue(), diagnostic)
                backend.assert_not_called()
                self.assertEqual(list(self.uploads.iterdir()), [])

    def test_unexpected_prepare_launch_error_propagates_after_cleanup(self):
        error = OSError("launcher sentinel")
        with patch.object(release.subprocess, "run", side_effect=error), patch.object(release, "upload") as backend:
            with self.assertRaises(OSError) as stopped:
                self.invoke(publish=True)
        self.assertIs(stopped.exception, error)
        backend.assert_not_called()
        self.assertEqual(list(self.uploads.iterdir()), [])

    def test_upload_errors_and_interruptions_retain_and_report_the_checked_stage(self):
        for error in (RuntimeError("Upload timed out"), ValueError("Malformed callback"), SystemExit(130), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                output, diagnostics = io.StringIO(), io.StringIO()
                expected = type(error) if isinstance(error, (SystemExit, KeyboardInterrupt)) else SystemExit
                with patch.object(desktop, "run", side_effect=error) as backend, redirect_stdout(output), redirect_stderr(diagnostics):
                    with self.assertRaises(expected):
                        self.invoke(publish=True)
                stage = backend.call_args.kwargs["content"].parent
                self.assertEqual((stage / "Contents/mods/ExampleMod/42/mod.info").read_bytes(), b"id=ExampleMod\nmodversion=0.1.1\n")
                self.assertTrue((stage / "stage.json").is_file())
                self.assertTrue((stage / "upload.vdf").is_file())
                self.assertEqual(stage.parent.parent, self.uploads)
                if os.name == "posix":
                    self.assertEqual(stage.parent.stat().st_mode & 0o777, 0o700)
                self.assertIn(str(stage), diagnostics.getvalue())
                self.assertIn(str(stage.parent), output.getvalue())
                self.assertNotIn("Published", output.getvalue())

    @unittest.skipUnless(os.name == "posix", "Descriptor handshake uses POSIX inherited descriptors")
    def test_external_reader_consumes_the_release_after_the_cli_owner_returns(self):
        read_fd, write_fd = os.pipe()
        process = None
        reader = """import os,pathlib,sys
os.read(int(sys.argv[2]),1)
print((pathlib.Path(sys.argv[1])/'mods/ExampleMod/42/mod.info').read_text(),end='')
"""
        def remote_reader(_app_id, **kwargs):
            nonlocal process
            process = subprocess.Popen([sys.executable, "-c", reader, str(kwargs["content"]), str(read_fd)],
                                       pass_fds=(read_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            raise RuntimeError("The release upload wait timed out")
        try:
            with patch.object(desktop, "run", side_effect=remote_reader):
                with self.assertRaises(SystemExit) as stopped:
                    self.invoke(publish=True)
            self.assertEqual(stopped.exception.code, 1)
            self.assertIsNone(process.poll())
            os.write(write_fd, b"read")
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr.decode())
            self.assertEqual(stdout, b"id=ExampleMod\nmodversion=0.1.1\n")
        finally:
            os.close(read_fd)
            os.close(write_fd)
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
