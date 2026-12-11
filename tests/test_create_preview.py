"""First-publication preview preflight through the local CLI, without Steam."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import folder


ROOT = Path(__file__).resolve().parents[1]

# A genuine 1x1 RGB PNG, including image data and chunk CRCs (69 bytes).
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
)


class CreatePreviewCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workshop-preview-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workshop = self.root / "Workshop fixture"
        (self.workshop / "Contents").mkdir(parents=True)
        (self.workshop / "Contents" / "fixture.txt").write_bytes(b"Fixture content\n")
        self.metadata = self.workshop / "workshop.txt"
        self.write_visibility("private")
        self.preview = self.workshop / "preview.png"
        self.home, self.scratch = self.root / "home", self.root / "scratch"
        self.home.mkdir()
        self.scratch.mkdir()

    def write_visibility(self, *declared):
        body = "version=1\ntitle=Fixture\ndescription=Fixture listing\n"
        self.metadata.write_bytes((body + "".join(f"visibility={value}\n" for value in declared)).encode("utf-8"))

    def sources(self):
        return {path.relative_to(self.workshop): path.read_bytes() if path.is_file() else None
                for path in self.workshop.rglob("*")}

    def run_cli(self, *arguments):
        before = self.sources()
        env = {"PATH": os.defpath, "HOME": str(self.home), "USERPROFILE": str(self.home),
               "TMPDIR": str(self.scratch), "TMP": str(self.scratch), "TEMP": str(self.scratch),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
        if "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]
        result = subprocess.run(
            [sys.executable, str(ROOT / "folder.py"), str(self.workshop), "--dry-run", "--backend", "desktop",
             "--offline", *arguments],
            cwd=self.root, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(before, self.sources())
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(list(self.home.iterdir()), [])
        return result

    def test_valid_png_is_accepted_without_mutating_the_source(self):
        self.preview.write_bytes(PNG)
        run = self.run_cli("--create")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('Validated 1 files for Steam app 108600, new Workshop item "Fixture"', run.stdout)
        self.assertIn("preview: preview.png", run.stdout)
        self.assertEqual(run.stderr, "")

    def test_redirected_listing_output_does_not_change_unicode_content_or_receipts(self):
        self.preview.write_bytes(PNG)
        title, tag = "Mod café (雪)", "氷"
        self.metadata.write_text(
            f"title={title}\ntags={tag}\ndescription=Listing\nvisibility=private\n", encoding="utf-8")
        package = self.root / "Workshop 雪"
        self.workshop.rename(package)
        output = io.BytesIO()
        backend = Mock(return_value={"item_id": "1234"})
        with io.TextIOWrapper(output, encoding="cp1252", errors="strict") as stream, \
                patch.object(folder, "UPLOAD_ROOT", self.scratch / "obs 雪"), \
                patch.dict(sys.modules, {"desktop": SimpleNamespace(run=backend)}), redirect_stdout(stream):
            self.assertEqual(folder.create_folder(package, "", True, backend="desktop", offline=True), "1234")
            stream.flush()
            shown = output.getvalue().decode("cp1252")
        backend.assert_called_once()
        self.assertEqual(backend.call_args.kwargs["title"], title)
        self.assertEqual(backend.call_args.kwargs["tags"], [tag])
        self.assertIn(r"Mod café (\u96ea)", shown)
        self.assertIn(r"Tags: \u6c37;", shown)
        self.assertIn("Upload snapshot:", shown)
        self.assertIn("Wrote id=1234", shown)
        metadata = (package / "workshop.txt").read_text(encoding="utf-8")
        self.assertEqual(metadata, f"id=1234\ntitle={title}\ntags={tag}\ndescription=Listing\nvisibility=private\n")

    def test_conflicting_or_invalid_visibility_declarations_are_not_previewed(self):
        self.preview.write_bytes(PNG)
        for declared in (("public", "private"), ("private", "public"),
                         ("private", "everyone"), ("public", " \t")):
            with self.subTest(declared=declared):
                self.write_visibility(*declared)
                run = self.run_cli("--create")
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertIn("visibility", run.stderr.lower())

    def test_supported_single_or_equivalent_visibility_declarations_are_still_previewed(self):
        self.preview.write_bytes(PNG)
        cases = (
            (("public",), "public"),
            ((" \tPRIVATE ",), "private"),
            (("friendsOnly",), "friends"),
            (("unlisted",), "unlisted"),
            ((" FrIeNdSOnLy\t", " friends "), "friends"),
            (("friends", "FRIENDSONLY"), "friends"),
            (("public", " PUBLIC\t"), "public"),
        )
        for declared, expected in cases:
            with self.subTest(declared=declared):
                self.write_visibility(*declared)
                run = self.run_cli("--create")
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn(f"visibility: {expected};", run.stdout)
                self.assertEqual(run.stderr, "")

    def test_create_rejects_conflicting_visibility_before_staging_or_backend(self):
        self.preview.write_bytes(PNG)
        self.write_visibility("public", "private")
        before = self.sources()
        backend = Mock(side_effect=AssertionError("must stop before the mocked desktop backend"))
        with patch.object(folder, "_FolderStage", side_effect=AssertionError("must stop before staging")) as stage, \
                patch.dict(sys.modules, {"desktop": SimpleNamespace(run=backend)}):
            with self.assertRaisesRegex(ValueError, "visibility"):
                folder.create_folder(self.workshop, "", True, backend="desktop", offline=True)
        stage.assert_not_called()
        backend.assert_not_called()
        self.assertEqual(before, self.sources())

    def test_empty_preview_is_rejected_before_reporting_validation(self):
        self.preview.write_bytes(b"")
        run = self.run_cli("--create")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, "")
        self.assertIn("nonempty preview.png", run.stderr)

    def test_empty_frozen_preview_never_reaches_the_create_backend(self):
        self.preview.write_bytes(PNG)
        before = self.sources()
        actual_read = folder.read_regular
        backend = Mock(side_effect=AssertionError("must stop before the mocked desktop backend"))
        output = io.StringIO()

        def frozen_read(path, limit):
            if path == self.preview:
                # The source appears valid during initial metadata validation,
                # but the checked bytes read for upload are empty.
                return b""
            return actual_read(path, limit)

        with patch.object(folder, "UPLOAD_ROOT", self.scratch), \
                patch.object(folder, "read_regular", side_effect=frozen_read), \
                patch.dict(sys.modules, {"desktop": SimpleNamespace(run=backend)}), redirect_stdout(output):
            with self.assertRaisesRegex(ValueError, "nonempty preview.png"):
                folder.create_folder(self.workshop, "", True, backend="desktop", offline=True)

        backend.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(before, self.sources())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_missing_preview_is_still_rejected(self):
        run = self.run_cli("--create")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, "")
        self.assertIn("needs a preview.png", run.stderr)

    def test_existing_item_still_uses_explicit_target_without_checking_preview(self):
        self.preview.write_bytes(b"")
        self.metadata.write_bytes(self.metadata.read_bytes() + b"id=1234\n")
        run = self.run_cli("--app-id", "440", "--item-id", "5678")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("existing Workshop item 5678", run.stdout)
        self.assertIn("Steam app 440", run.stdout)
        self.assertEqual(run.stderr, "")
