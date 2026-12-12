from codecs import BOM_UTF8
import hashlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import desktop
import folder
import publisher
from publisher import send_to_steam

ROOT = Path(__file__).resolve().parents[1]


class FolderCLI(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="workshop-folder-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.uploads = self.root / "uploads"
        uploads = patch.object(folder, "UPLOAD_ROOT", self.uploads)
        uploads.start()
        self.addCleanup(uploads.stop)
        self.workshop = self.root / "Example"
        self.content = self.workshop / "Contents"
        self.content.mkdir(parents=True)
        (self.workshop / "workshop.txt").write_text("id=1234\ntitle=Example\nvisibility=public\n")
        (self.content / "example.lua").write_bytes(b"return 42\n")

    def run_cli(self, *arguments, success=True):
        result = subprocess.run([sys.executable, str(ROOT / "folder.py"), *map(str, arguments)],
                                env={**os.environ, "HOME": str(self.root), "USERPROFILE": str(self.root)},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_native_workshop_folder_autodetects_existing_item_without_authentication(self):
        output = self.run_cli(self.workshop)
        self.assertIn("Validated 1 files for Steam app 108600, existing Workshop item 1234", output)
        self.assertNotIn("Published", output)
        self.assertEqual((self.content / "example.lua").read_bytes(), b"return 42\n")
        self.assertEqual(sorted(p.name for p in self.workshop.iterdir()), ["Contents", "workshop.txt"])

    def test_bom_prefixed_item_id_is_detected_without_hiding_duplicates(self):
        metadata, _ = self.prepare_new_item()
        existing = BOM_UTF8 + b"id=1234\r\ntitle=Example\r\nvisibility=public\r\ndescription=Fixture\r\n"
        cases = (
            ("update", existing, (), True, "Validated 1 files for Steam app 108600, existing Workshop item 1234"),
            ("create", existing, ("--create",), False, "already names item 1234"),
            ("ambiguous", existing + b"id=5678\r\n", (), False, "needs one existing id="),
        )
        for mode, before, flags, success, message in cases:
            with self.subTest(mode=mode):
                metadata.write_bytes(before)
                output = self.run_cli(self.workshop, "--dry-run", "--backend", "desktop", "--offline",
                                      *flags, success=success)
                self.assertIn(message, output)
                self.assertEqual(metadata.read_bytes(), before)

    def test_plain_content_supports_another_game_without_a_registry_or_manifest(self):
        output = self.run_cli(self.content, "--app-id", "440", "--item-id", "5678", "--dry-run")
        self.assertIn("Steam app 440, existing Workshop item 5678", output)
        self.assertNotIn("Published", output)
        self.run_cli(self.content, success=False)
        self.run_cli(self.content, "--app-id", "0", "--item-id", "5678", success=False)
        self.run_cli(self.content, "--app-id", "440", "--item-id", "0", success=False)

    def test_plain_content_with_workshop_lookalike_names_includes_the_supplied_root(self):
        metadata = self.workshop / "workshop.txt"
        metadata.write_text("An ordinary note about this map pack.\n", encoding="utf-8")
        manifest = self.workshop / "map-manifest.json"
        manifest.write_bytes(b'{"layout":"root manifest"}\n')
        paths = (self.content / "example.lua", manifest, metadata)
        before = {path: path.read_bytes() for path in paths}
        fingerprint = hashlib.sha256()
        for path in paths:
            name = path.relative_to(self.workshop).as_posix().encode("utf-8")
            fingerprint.update(name + b"\0" + hashlib.sha256(before[path]).digest())

        output = self.run_cli(self.workshop, "--app-id", "440", "--item-id", "5678",
                              "--dry-run", "--backend", "desktop", "--offline")
        self.assertIn("Validated 3 files for Steam app 440, existing Workshop item 5678", output)
        self.assertIn(f"Content SHA256: {fingerprint.hexdigest()}", output)
        self.assertNotIn("Published", output)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_snapshot_copies_and_fingerprints_exact_limit_content_in_bounded_reads(self):
        chunk = publisher.MEMBER_CHUNK_BYTES
        files = {"example.lua": b"return 42\n", "maps/region.bin": b"a" * chunk + b"b" * chunk + b"c",
                 "z-empty.txt": b""}
        for name, data in files.items():
            path = self.content / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        limit = sum(map(len, files.values()))
        destination = self.root / "snapshot"
        requested = []
        fdopen = os.fdopen

        def observe_reads(*args, **kwargs):
            stream = fdopen(*args, **kwargs)
            real_read = stream.read

            def read(size=-1):
                requested.append(size)
                self.assertGreater(size, 0)
                self.assertLessEqual(size, chunk, "source reads must fit one chunk")
                return real_read(size)

            stream.read = read
            return stream

        with patch.object(folder, "MAX_BYTES", limit), patch.object(os, "fdopen", side_effect=observe_reads):
            count, fingerprint = folder.snapshot(self.content, destination)
        self.assertTrue(requested, "expected source reads")
        self.assertEqual(count, len(files))
        expected = hashlib.sha256()
        for name, data in sorted(files.items()):
            self.assertEqual((destination / name).read_bytes(), data)
            expected.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
        self.assertEqual(fingerprint, expected.hexdigest())

    def test_one_byte_over_combined_limit_stops_before_handoff_and_cleans_snapshot(self):
        (self.content / "extra.bin").write_bytes(b"x")
        with patch.object(folder, "MAX_BYTES", len(b"return 42\n")), patch.object(folder, "publish_content") as backend:
            with self.assertRaisesRegex(ValueError, "Content exceeds WORKSHOP_MAX_BYTES"):
                folder.publish_folder(self.workshop, None, None, self.root / "steamcmd",
                                      None, "", True, backend="desktop")
        backend.assert_not_called()
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertEqual((self.content / "extra.bin").read_bytes(), b"x")

    def test_explicit_targets_preserve_identifiable_workshop_wrappers_without_a_valid_id(self):
        metadata = self.workshop / "workshop.txt"
        sidecar = self.workshop / "not-for-upload.txt"
        sidecar.write_bytes(b"Outside the Workshop content")
        for body in (b"title=Existing draft\n", b"id=not-a-decimal-id\n", b""):
            with self.subTest(body=body):
                metadata.write_bytes(body)
                output = self.run_cli(self.workshop, "--app-id", "440", "--item-id", "5678",
                                      "--dry-run", "--backend", "desktop", "--offline")
                self.assertIn("Validated 1 files for Steam app 440, existing Workshop item 5678", output)
                self.assertNotIn("Published", output)
                self.assertEqual(metadata.read_bytes(), body)
                self.assertEqual(sidecar.read_bytes(), b"Outside the Workshop content")

    def test_explicit_blank_ids_are_invalid_not_workshop_defaults(self):
        sources = (self.workshop / "workshop.txt", self.content / "example.lua")
        before = [path.read_bytes() for path in sources]
        cases = (
            (self.workshop, ("--item-id", ""), "Workshop updates"),
            (self.workshop, ("--item-id=",), "Workshop updates"),
            (self.workshop, ("--app-id", ""), "Steam application"),
            (self.workshop, ("--app-id=", "--item-id", "5678"), "Steam application"),
            (self.workshop, ("--app-id=", "--item-id="), "Steam application"),
            (self.content, ("--app-id", "440", "--item-id", ""), "Workshop updates"),
            (self.content, ("--app-id=", "--item-id", "5678"), "Steam application"),
        )
        for path, args, field in cases:
            with self.subTest(path=path.name, args=args):
                output = self.run_cli(path, "--dry-run", *args, success=False)
                self.assertIn(f"{field} requires a positive decimal ID", output)
                self.assertNotIn("Validated", output)
                self.assertFalse(self.uploads.exists())
                self.assertEqual([path.read_bytes() for path in sources], before)

    def test_explicit_valid_targets_override_workshop_metadata(self):
        cases = (
            (("--item-id", "5678"), "108600", "5678"),
            (("--app-id", "440", "--item-id", "5678"), "440", "5678"),
        )
        for args, app_id, item_id in cases:
            with self.subTest(args=args):
                output = self.run_cli(self.workshop, "--dry-run", *args)
                self.assertIn(f"Validated 1 files for Steam app {app_id}, existing Workshop item {item_id}", output)
                self.assertNotIn("Published", output)

    def test_dry_run_validates_the_description_without_reporting_replacement(self):
        description = self.root / "description.txt"
        description.write_bytes("Fixture café\r\n".encode("utf-8"))
        sources = (description, self.workshop / "workshop.txt", self.content / "example.lua")
        before = [path.read_bytes() for path in sources]
        size = len("Fixture café\n".encode("utf-8"))
        output = self.run_cli(self.workshop, "--dry-run", "--backend", "desktop", "--offline",
                              "--description-file", description)
        self.assertIn(f"Description: replacement validated ({size} bytes; not uploaded)", output)
        self.assertNotIn("Description: replaced", output)
        self.assertNotIn("Published", output)
        self.assertFalse(self.uploads.exists())
        self.assertEqual([path.read_bytes() for path in sources], before)
        self.assertEqual(sorted(p.name for p in self.workshop.iterdir()), ["Contents", "workshop.txt"])

    def test_description_replacement_is_reported_only_after_backend_success(self):
        description = "Fixture café"
        confirmation = f"Description: replaced ({len(description.encode('utf-8'))} bytes)"
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                output, diagnostics = io.StringIO(), io.StringIO()
                before_backend = []

                def publish(*_, **options):
                    before_backend.append(output.getvalue())
                    self.assertEqual(options["description"], description)
                    if not confirmed:
                        raise RuntimeError("Fixture backend did not confirm the update")

                with patch.object(folder, "publish_content", side_effect=publish) as backend, \
                     redirect_stdout(output), redirect_stderr(diagnostics):
                    if confirmed:
                        folder.publish_folder(self.workshop, None, None, self.root / "steamcmd",
                                              None, "", True, description=description)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                            folder.publish_folder(self.workshop, None, None, self.root / "steamcmd",
                                                  None, "", True, description=description)

                backend.assert_called_once()
                self.assertNotIn("Description: replaced", before_backend[0])
                self.assertEqual(confirmation in output.getvalue(), confirmed)
                self.assertEqual("Published content to" in output.getvalue(), confirmed)
                if confirmed:
                    self.assertTrue(output.getvalue().endswith("Published content to existing Workshop item 1234\n"))

    def test_rejects_missing_item_symlinks_special_files_and_repository_metadata(self):
        (self.workshop / "workshop.txt").write_text("id=0\n")
        self.run_cli(self.workshop, success=False)
        (self.workshop / "workshop.txt").write_text("id=1234\n")
        linked = self.content / "link"
        linked.symlink_to(self.workshop / "workshop.txt")
        self.run_cli(self.workshop, success=False)
        linked.unlink()
        pipe = self.content / "pipe"
        os.mkfifo(pipe)
        self.run_cli(self.workshop, success=False)
        pipe.unlink()
        (self.content / ".git").mkdir()
        self.run_cli(self.workshop, success=False)

    def test_publish_uploads_a_snapshot_to_the_existing_item_and_preserves_listing_fields(self):
        steam = self.root / "steamcmd"
        steam.mkdir()
        (steam / "username").write_text("test_account\n")
        observed = self.root / "observed.json"
        launcher = steam / "steamcmd.sh"
        launcher.write_text(f'''#!/usr/bin/env python3
import json, pathlib, re, sys
vdf = pathlib.Path(sys.argv[sys.argv.index('+workshop_build_item') + 1]).read_text()
content = pathlib.Path(re.search(r'"contentfolder" "([^"]+)"', vdf).group(1))
pathlib.Path({str(observed)!r}).write_text(json.dumps({{"vdf": vdf, "content": (content / "example.lua").read_text()}}))
print('Success. Published item 1234.')
''')
        launcher.chmod(0o700)
        output = self.run_cli(self.workshop, "--publish", "--backend", "steamcmd", "--steamcmd-dir", steam)
        self.assertIn("Published content to existing Workshop item 1234", output)
        result = json.loads(observed.read_text())
        self.assertEqual(result["content"], "return 42\n")
        self.assertIn('"appid" "108600"', result["vdf"])
        self.assertIn('"publishedfileid" "1234"', result["vdf"])
        for field in ("title", "description", "visibility", "tags", "previewfile"):
            self.assertNotIn('"' + field + '"', result["vdf"])
        self.assertEqual((self.content / "example.lua").read_bytes(), b"return 42\n")

    def test_success_and_dry_run_remove_the_checked_snapshot(self):
        created = []
        make_directory = tempfile.mkdtemp
        def staging_directory(*args, **kwargs):
            kwargs["dir"] = self.root
            result = make_directory(*args, **kwargs)
            created.append(Path(result))
            return result
        with patch.object(folder.tempfile, "mkdtemp", side_effect=staging_directory), patch.object(desktop, "run") as run:
            folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "", False)
        run.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())
        self.assertFalse(self.uploads.exists())
        observed = []
        def confirmed(_app_id, **kwargs):
            observed.append(kwargs["content"])
            self.assertEqual((kwargs["content"] / "example.lua").read_bytes(), b"return 42\n")
            self.assertNotEqual(kwargs["content"], self.content)
        with patch.object(desktop, "run", side_effect=confirmed):
            folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "", True, backend="desktop")
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].parent.exists())
        self.assertEqual(list(self.uploads.iterdir()), [])

    def prepare_new_item(self):
        # Independent subtests are distinct initial uploads, not retries of an unresolved one.
        self.workshop = Path(tempfile.mkdtemp(dir=self.root))
        self.content = self.workshop / "Contents"
        self.content.mkdir()
        (self.content / "example.lua").write_bytes(b"return 42\n")
        metadata = self.workshop / "workshop.txt"
        metadata.write_bytes(b"version=1\ntitle=Example\ndescription=Fixture\nvisibility=private\n")
        preview = self.workshop / "preview.png"
        preview.write_bytes(b"\x89PNG original preview")
        return metadata, preview

    def test_confirmed_update_and_create_stay_successful_when_snapshot_cleanup_fails(self):
        for create, item_id in ((False, "1234"), (True, "4242424242424")):
            with self.subTest(create=create):
                if create:
                    self.prepare_new_item()
                metadata = self.workshop / "workshop.txt"
                output, diagnostics = io.StringIO(), io.StringIO()
                args = ["folder.py", str(self.workshop), "--publish", "--backend", "desktop", "--offline"]
                if create:
                    args.append("--create")
                original_rmtree = shutil.rmtree

                def partial_cleanup(path, *args, **kwargs):
                    # Only the submitted stage fails; everything else cleans up normally.
                    if backend.called and Path(path) == backend.call_args.kwargs["content"].parent:
                        (Path(path) / "Contents" / "example.lua").unlink()
                        raise PermissionError("fixture snapshot entry is locked")
                    return original_rmtree(path, *args, **kwargs)

                with patch.object(desktop, "run", return_value={"ok": True, "uploaded": True, "item_id": item_id}) as backend, \
                     patch.object(shutil, "rmtree", side_effect=partial_cleanup), patch.object(sys, "argv", args), \
                     redirect_stdout(output), redirect_stderr(diagnostics):
                    folder.main()  # A confirmed operation must not tell a caller to try publishing again.

                backend.assert_called_once()
                content = backend.call_args.kwargs["content"]
                self.assertTrue(content.parent.is_dir())
                self.assertFalse((content / "example.lua").exists())
                self.assertEqual((self.content / "example.lua").read_bytes(), b"return 42\n")
                self.assertEqual([line for line in metadata.read_text().splitlines() if line.startswith("id=")],
                                 [f"id={item_id}"])
                confirmation = (f"Created Workshop item {item_id} and published its content" if create else
                                f"Published content to existing Workshop item {item_id}")
                self.assertIn(confirmation, output.getvalue())
                warning = diagnostics.getvalue()
                self.assertIn("warning", warning.lower())
                self.assertIn(str(content.parent), warning)
                self.assertIn("fixture snapshot entry is locked", warning)
                self.assertNotIn("may still be reading", warning)
                self.assertNotIn("check the workshop item and upload status", warning.lower())

    def create_with_editor_save(self, item_id, edited):
        metadata, _ = self.prepare_new_item()
        original = metadata.read_bytes()
        saved = []
        output, diagnostics = io.StringIO(), io.StringIO()

        def confirm(app_id, *, create, **_):
            self.assertEqual(app_id, "108600")
            self.assertTrue(create)
            self.assertEqual(metadata.read_bytes(), original)
            # Editors can save by replacing the original while the desktop upload is in flight.
            replacement = metadata.with_name("editor-save.tmp")
            replacement.write_bytes(edited)
            replacement.replace(metadata)
            stamp = 1_000_000_000_000_000_000
            os.utime(metadata, ns=(stamp, stamp))
            saved.append(metadata.stat())
            return {"ok": True, "uploaded": True, "item_id": item_id}

        args = ["folder.py", str(self.workshop), "--create", "--publish", "--backend", "desktop",
                "--offline", "--runtime-dir", str(self.root / "unused-runtime")]
        with patch.object(desktop, "run", side_effect=confirm) as backend, patch.object(sys, "argv", args), \
             redirect_stdout(output), redirect_stderr(diagnostics):
            try:
                folder.main()
            except SystemExit as stopped:
                status = stopped.code
            else:
                status = 0
        backend.assert_called_once()
        self.assertEqual(list(self.uploads.iterdir()), [], "Steam confirmed the upload; this is only a local receipt")
        self.assertEqual(sorted(p.name for p in self.workshop.iterdir()), ["Contents", "preview.png", "workshop.txt"])
        before, = saved
        after = metadata.stat()
        actual = status, metadata.read_bytes(), (after.st_ino, after.st_mtime_ns, after.st_mode)
        saved_identity = before.st_ino, before.st_mtime_ns, before.st_mode
        return actual, saved_identity, output.getvalue(), diagnostics.getvalue()

    def test_create_does_not_rewrite_a_matching_receipt_saved_during_upload(self):
        item_id = "4242424242424"
        body = (f"id={item_id}\r\nversion=1\r\ntitle=Édité during upload\r\nvisibility=private\r\n"
                "description=Leave these lines and the missing final newline alone").encode("utf-8")
        for prefix in (b"", BOM_UTF8):
            with self.subTest(bom=bool(prefix)):
                edited = prefix + body
                actual, saved, output, diagnostics = self.create_with_editor_save(item_id, edited)
                self.assertEqual(actual, (0, edited, saved), output + diagnostics)
                self.assertIn(f"Created Workshop item {item_id} and published its content", output)
                self.assertIn(f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}", output)
                self.assertNotIn(f"Wrote id={item_id}", output)

    def test_create_preserves_different_or_ambiguous_receipts_saved_during_upload(self):
        item_id, other = "4242424242424", "9000000000001"
        cases = (
            ((other,), "different Workshop item"),
            ((item_id, item_id), "multiple id="),
            ((other, item_id), "multiple id="),
            (("not-a-valid-id",), "invalid id="),
        )
        for ids, reason in cases:
            with self.subTest(ids=ids):
                id_lines = "".join(f"id={value}\r\n" for value in ids)
                edited = ("version=1\r\ntitle=Édité during upload\r\nvisibility=private\r\n" +
                          id_lines + "description=Keep the editor’s current bytes").encode("utf-8")
                actual, saved, output, diagnostics = self.create_with_editor_save(item_id, edited)
                self.assertEqual(actual, (1, edited, saved), output + diagnostics)
                self.assertIn(f"Created Workshop item {item_id} and published its content", diagnostics)
                self.assertIn(f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}", diagnostics)
                self.assertIn("workshop.txt", diagnostics)
                self.assertIn(reason, diagnostics)
                if ids == (other,):
                    self.assertIn(other, diagnostics)
                self.assertIn("Do not run --create again", diagnostics)
                self.assertNotIn(f"Add id={item_id} to", diagnostics)
                self.assertNotIn(f"Wrote id={item_id}", output + diagnostics)

    def test_create_dry_run_and_input_failure_do_not_retain_a_stage(self):
        metadata, preview = self.prepare_new_item()
        before = metadata.read_bytes(), preview.read_bytes()
        made = []
        make_directory = tempfile.mkdtemp

        def stage_directory(*args, **kwargs):
            kwargs.setdefault("dir", self.root)
            directory = make_directory(*args, **kwargs)
            made.append(Path(directory))
            return directory

        output, diagnostics = io.StringIO(), io.StringIO()
        with patch.object(folder.tempfile, "mkdtemp", side_effect=stage_directory), \
             patch.object(desktop, "run") as backend, redirect_stdout(output), redirect_stderr(diagnostics):
            self.assertIsNone(folder.create_folder(self.workshop, "", False))
            self.assertFalse(self.uploads.exists())
            (self.content / ".env").write_bytes(b"fixture-only")
            with self.assertRaisesRegex(ValueError, "packaged content"):
                folder.create_folder(self.workshop, "", True)
        backend.assert_not_called()
        self.assertEqual(len(made), 2)
        self.assertFalse(any(directory.exists() for directory in made))
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertNotIn("Upload snapshot", output.getvalue() + diagnostics.getvalue())
        self.assertEqual((metadata.read_bytes(), preview.read_bytes()), before)

    @unittest.skipUnless(os.name == "posix", "directory alias fixture uses a POSIX symlink")
    def test_create_reports_the_canonical_snapshot_passed_to_the_backend(self):
        self.prepare_new_item()
        real = self.root / "real"
        real.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(real, target_is_directory=True)
        output, diagnostics = io.StringIO(), io.StringIO()
        submitted = []

        def pending(_app_id, *, content, **_):
            submitted.append(content.resolve(strict=True).parent)
            raise RuntimeError("Fixture upload is unconfirmed")

        with patch.object(folder, "UPLOAD_ROOT", alias / "uploads"), \
             patch.object(desktop, "run", side_effect=pending), \
             redirect_stdout(output), redirect_stderr(diagnostics):
            with self.assertRaisesRegex(RuntimeError, "Fixture upload is unconfirmed"):
                folder.create_folder(self.workshop, "", True, backend="desktop")
        stage, = submitted
        self.assertEqual(stage.parent, (real / "uploads").resolve(strict=True))
        self.assertIn(f"Upload snapshot: {stage}\n", output.getvalue())
        self.assertIn(f"Upload snapshot retained at {stage}.", diagnostics.getvalue())
        self.assertEqual((stage / "Contents" / "example.lua").read_bytes(), b"return 42\n")

    def test_create_uncertain_handoff_retains_frozen_content_and_preview(self):
        for failure, status in ((RuntimeError("No confirmation"), 1), (SystemExit(143), 143)):
            with self.subTest(status=status):
                metadata, preview = self.prepare_new_item()
                example = self.content / "example.lua"
                before = metadata.read_bytes()
                output, diagnostics = io.StringIO(), io.StringIO()

                def fail(_app_id, **kwargs):
                    self.assertTrue(kwargs["create"])
                    example.write_bytes(b"return 43\n")
                    preview.write_bytes(b"\x89PNG later preview")
                    raise failure

                args = ["folder.py", str(self.workshop), "--create", "--publish", "--backend", "desktop", "--offline"]
                with patch.object(desktop, "run", side_effect=fail) as backend, patch.object(sys, "argv", args), \
                     redirect_stdout(output), redirect_stderr(diagnostics), self.assertRaises(SystemExit) as stopped:
                    folder.main()
                self.assertEqual(stopped.exception.code, status)
                backend.assert_called_once()
                selected = backend.call_args.kwargs
                checked = selected["content"].parent
                self.assertEqual(checked.parent, self.uploads)
                if os.name == "posix":
                    self.assertEqual(checked.stat().st_mode & 0o777, 0o700)
                self.assertEqual((selected["content"] / "example.lua").read_bytes(), b"return 42\n")
                self.assertEqual(selected["preview"], checked / "preview.png")
                self.assertEqual(selected["preview"].read_bytes(), b"\x89PNG original preview")
                self.assertEqual(example.read_bytes(), b"return 43\n")
                self.assertEqual(preview.read_bytes(), b"\x89PNG later preview")
                self.assertEqual(metadata.read_bytes(), before)
                self.assertIn(f"Upload snapshot: {checked}", output.getvalue())
                self.assertIn(f"Upload snapshot retained at {checked}", diagnostics.getvalue())
                self.assertIn("If Steam received the request", diagnostics.getvalue())
                self.assertIn("instead of running --create again", diagnostics.getvalue())
                self.assertNotIn("Created Workshop item", output.getvalue())

    def test_pre_handoff_validation_failures_remove_partial_snapshots(self):
        with patch.object(desktop, "run") as run:
            (self.content / ".env").write_text("fixture-only")
            with self.assertRaisesRegex(ValueError, "packaged content"):
                folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "", True, backend="desktop")
            (self.content / ".env").unlink()
            with self.assertRaisesRegex(ValueError, "control characters"):
                folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "bad\x00notes", True, backend="desktop")
        run.assert_not_called()
        self.assertEqual(list(self.uploads.iterdir()), [])

    def test_invalid_notes_fail_before_staging_snapshot_or_backend(self):
        invalid = ("x" * 65537, "é" * 32768 + "x", "x" * 65535 + "\r\n",
                   "bad\0notes", "bad\x1fnotes", "bad\x7fnotes", "\ud800")
        for backend in ("desktop", "steamcmd"):
            for publish in (False, True):
                for notes in invalid:
                    with self.subTest(backend=backend, publish=publish, prefix=repr(notes[:8])):
                        with patch.object(folder.tempfile, "mkdtemp") as stage, \
                             patch.object(folder, "snapshot") as snapshot, \
                             patch.object(folder, "publish_content") as backend_call:
                            with self.assertRaises(ValueError):
                                folder.publish_folder(self.workshop, None, None, self.root / "steamcmd",
                                                      None, notes, publish, backend=backend)
                        stage.assert_not_called()
                        snapshot.assert_not_called()
                        backend_call.assert_not_called()
                        self.assertFalse(self.uploads.exists())

    def test_valid_note_boundaries_are_normalized_for_vdf_and_backend(self):
        for notes in ("", "x" * 65536, "é" * 32768, "x" * 65534 + "\r\n",
                      'quoted "note"\\path\r\nnext\rline\tend'):
            normalized = notes.replace("\r\n", "\n").replace("\r", "\n")
            for backend in ("desktop", "steamcmd"):
                with self.subTest(size=len(notes.encode("utf-8")), backend=backend):
                    def publish(content, app_id, item_id, passed_notes, upload, **kwargs):
                        self.assertEqual(passed_notes, normalized)
                        self.assertIn(publisher.vdf_string(normalized), upload.read_text())
                    with patch.object(folder, "publish_content", side_effect=publish) as backend_call:
                        folder.publish_folder(self.workshop, None, None, self.root / "steamcmd",
                                              None, notes, True, backend=backend)
                    backend_call.assert_called_once()
                    self.assertEqual(list(self.uploads.iterdir()), [])

    def test_cli_counts_raw_utf8_file_bytes_before_newline_normalization(self):
        notes_file = self.root / "notes.txt"
        for data in (b"x" * 65537, "é".encode("utf-8") * 32768 + b"x",
                     b"x" * 65535 + b"\r\n", b"invalid\xff"):
            notes_file.write_bytes(data)
            for mode in ("--dry-run", "--publish"):
                output = self.run_cli(self.workshop, mode, "--notes-file", notes_file, success=False)
                self.assertIn("Publisher stopped", output)
                self.assertNotIn("Validated", output)
                self.assertNotIn("Upload snapshot", output)
        for data in (b"x" * 65536, "é".encode("utf-8") * 32768, b"x" * 65534 + b"\r\n"):
            notes_file.write_bytes(data)
            self.assertIn("Validated 1 files", self.run_cli(self.workshop, "--dry-run", "--notes-file", notes_file))

    def test_all_post_handoff_failures_retain_and_report_the_private_snapshot(self):
        for error in (RuntimeError("Upload timed out"), ValueError("Malformed callback"), SystemExit(130), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                output, diagnostics = io.StringIO(), io.StringIO()
                with patch.object(desktop, "run", side_effect=error) as run, redirect_stdout(output), redirect_stderr(diagnostics):
                    with self.assertRaises(type(error)) as raised:
                        folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "", True, backend="desktop")
                self.assertIs(raised.exception, error)
                content = run.call_args.kwargs["content"]
                self.assertEqual((content / "example.lua").read_bytes(), b"return 42\n")
                self.assertEqual(content.parent.parent, self.uploads)
                if os.name == "posix":
                    self.assertEqual(content.parent.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(self.uploads.stat().st_mode & 0o777, 0o700)
                self.assertIn(str(content.parent), output.getvalue())
                self.assertIn(str(content.parent), diagnostics.getvalue())
                self.assertNotIn("Published content", output.getvalue())

    def test_positive_finite_timeout_is_forwarded_to_each_backend_with_the_existing_default(self):
        for backend in ("desktop", "steamcmd"):
            for configured, expected in ((None, 180), (600.25, 600.25)):
                with self.subTest(backend=backend, timeout=configured):
                    with patch.object(desktop, "run") as desktop_run, patch.object(publisher, "send_to_steam") as steamcmd_run, patch.object(publisher.sys, "platform", "linux"):
                        options = {} if configured is None else {"timeout": configured}
                        folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", "fixture", "", True,
                                              backend=backend, **options)
                    selected, unused = (desktop_run, steamcmd_run) if backend == "desktop" else (steamcmd_run, desktop_run)
                    self.assertEqual(selected.call_count, 1)
                    self.assertEqual(selected.call_args.kwargs["timeout"], expected)
                    unused.assert_not_called()
                    self.assertEqual(list(self.uploads.iterdir()), [])

    def test_cli_rejects_nonpositive_and_nonfinite_timeouts_before_publishing(self):
        for value in ("0", "-1", "nan", "inf", "-inf"):
            with self.subTest(timeout=value):
                output = self.run_cli(self.workshop, "--publish", "--backend", "desktop", "--timeout=" + value, success=False)
                self.assertIn("positive finite", output)
                self.assertNotIn("Upload snapshot", output)
        output = self.run_cli(self.workshop, "--dry-run", "--timeout", "600")
        self.assertIn("Validated 1 files", output)
        self.assertNotIn("Upload snapshot", output)

    @unittest.skipUnless(os.name == "posix", "Descriptor handshake uses POSIX inherited descriptors")
    def test_external_reader_can_read_after_the_publishing_caller_returns(self):
        read_fd, write_fd = os.pipe()
        process = None
        reader = """import json,os,pathlib,sys
os.read(int(sys.argv[2]),1)
content=pathlib.Path(sys.argv[1])
print(json.dumps({'content':(content/'example.lua').read_text(),'exists':content.exists()}))
"""
        def remote_reader(_app_id, **kwargs):
            nonlocal process
            process = subprocess.Popen([sys.executable, "-c", reader, str(kwargs["content"]), str(read_fd)],
                                       pass_fds=(read_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            raise RuntimeError("The foreground upload wait timed out")
        try:
            with patch.object(desktop, "run", side_effect=remote_reader):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    folder.publish_folder(self.workshop, None, None, self.root / "steamcmd", None, "", True, backend="desktop")
            self.assertIsNone(process.poll())
            (self.content / "example.lua").write_bytes(b"source changed after handoff")
            os.write(write_fd, b"read")
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr.decode())
            self.assertEqual(json.loads(stdout), {"content": "return 42\n", "exists": True})
        finally:
            os.close(read_fd)
            os.close(write_fd)
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def test_timeout_kills_the_actual_steam_child_before_returning(self):
        steam = self.root / "steamcmd"
        steam.mkdir()
        marker = self.root / "continued-upload"
        launcher = steam / "steamcmd.sh"
        child = f"import pathlib,time; time.sleep(0.8); pathlib.Path({str(marker)!r}).write_text('continued')"
        launcher.write_text(f"#!/usr/bin/env python3\nimport subprocess,sys,time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(10)\n")
        launcher.chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            send_to_steam(self.root / "upload.vdf", "1234", steam, "test_account", timeout=0.25)
        time.sleep(0.9)
        self.assertFalse(marker.exists(), "SteamCMD's child continued uploading after the publisher returned")


if __name__ == "__main__":
    unittest.main()
