"""Portable CLI, backend, filesystem and native ABI checks. Never upload to real Steam."""

from codecs import BOM_UTF8
from contextlib import contextmanager
import contextlib
import ctypes as C
import io
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import content_files
import desktop
import folder
import package
import publisher
import steam_runtime

ROOT = Path(__file__).resolve().parents[1]


class PortableCommands(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="desktop-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        uploads = patch.object(folder, "UPLOAD_ROOT", self.root / "uploads")
        uploads.start()
        self.addCleanup(uploads.stop)
        self.content = self.root / "content"
        self.content.mkdir()
        (self.content / "example.txt").write_text("portable content", encoding="utf-8")

    def cli(self, *args, cwd=ROOT):
        return subprocess.run([sys.executable, *map(str, args)], cwd=cwd,
                              env={**os.environ, "HOME": str(self.root), "USERPROFILE": str(self.root)},
                              capture_output=True, text=True, timeout=15)

    def assert_output_rejected(self, *arguments):
        result = self.cli(ROOT / "package.py", ".", "ExampleMod", "1.2.3", *arguments, cwd=self.content)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("outside the content directory", result.stderr)
        self.assertIn("--out", result.stderr)
        self.assertEqual(list(self.content.iterdir()), [self.content / "example.txt"])

    def test_record_item_id_separates_unterminated_final_version(self):
        metadata = self.root / "workshop.txt"
        before = "title=Example ü\r\nvisibility=private\r\nversion=1".encode("utf-8")
        metadata.write_bytes(before)
        if os.name == "posix":
            metadata.chmod(0o640)
        folder.record_item_id(metadata, "4242424242424")
        self.assertEqual(metadata.read_bytes(), before + b"\r\nid=4242424242424")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(metadata.stat().st_mode), 0o640)

    def test_package_rejects_default_nested_and_equal_outputs_without_writing(self):
        for arguments in ((), ("--out", "."), ("--out", "new/output/release")):
            with self.subTest(arguments=arguments):
                self.assert_output_rejected(*arguments)

    def test_package_rejects_output_through_an_external_alias_to_content(self):
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.content, target_is_directory=True)
        except (NotImplementedError, OSError) as error:
            self.skipTest(f"directory symlinks not available: {error}")
        self.assert_output_rejected("--out", alias / "new" / "release")

    def test_package_rejects_case_alias_on_case_insensitive_volumes(self):
        alias = self.content.with_name(self.content.name.upper())
        if not alias.exists() or not alias.samefile(self.content):
            self.skipTest("temporary directory is case-sensitive")
        self.assert_output_rejected("--out", alias / "new" / "release")

    def test_package_successive_releases_outside_content_only_include_mod_files(self):
        asset = self.content / "build" / "manifest.json"
        asset.parent.mkdir()
        asset.write_bytes(b"game resource")
        expected = {"Contents/example.txt", "Contents/build/manifest.json"}
        for version, options, cwd in (("1.2.3", (), self.root),
                                      ("1.2.4", ("--out", "../.local/packages/ExampleMod-1.2.4"), self.content)):
            result = self.cli(ROOT / "package.py", self.content, "ExampleMod", version, *options, cwd=cwd)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = self.root / ".local" / "packages" / ("ExampleMod-" + version)
            with zipfile.ZipFile(output / f"ExampleMod-{version}.zip") as archive:
                self.assertEqual(set(archive.namelist()), expected)
                self.assertEqual(archive.read("Contents/build/manifest.json"), b"game resource")
            self.assertEqual(set(json.loads((output / "manifest.json").read_text())["files"]), expected)

    def release_boundary(self, member="Contents/example.txt", *additional_members):
        assets = self.root / "assets"
        assets.mkdir(exist_ok=True)
        archive = assets / "ExampleMod-1.2.3.zip"
        payloads = {member: b"verified release content"}
        payloads.update({name: name.encode("utf-8") for name in additional_members})
        with zipfile.ZipFile(archive, "w") as package:
            for name, payload in payloads.items():
                package.writestr(name, payload)
        (assets / "manifest.json").write_text(json.dumps({"id": "ExampleMod", "version": "1.2.3",
            "archiveSha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "files": {name: hashlib.sha256(payload).hexdigest() for name, payload in payloads.items()}}), encoding="utf-8")
        (assets / "release-notes.txt").write_bytes(b"Fixture change\r\nSecond line\r\n")
        def github(*arguments):
            if arguments[0] == "api":
                value = ({"mod_id": "ExampleMod", "item_id": "1234", "app_id": "440", "archive": "ExampleMod-{version}.zip"}
                         if "/contents/" in arguments[1]
                         else {"tag_name": "v1.2.3", "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z"})
                return json.dumps(value).encode()
            self.assertEqual(arguments[:2], ("release", "download"))
            destination = Path(arguments[arguments.index("--dir") + 1])
            for asset in assets.iterdir():
                shutil.copyfile(asset, destination / asset.name)
            return b""
        return github

    def test_release_preparation_and_default_upload_reach_desktop_with_verified_content(self):
        stage = self.root / "stage"
        def observed(app, **kwargs):
            self.assertEqual(app, "440")
            self.assertEqual(kwargs["item_id"], "1234")
            self.assertEqual(kwargs["notes"], "Fixture change\nSecond line\n")
            self.assertEqual((kwargs["content"] / "example.txt").read_bytes(), b"verified release content")
        with patch.object(publisher, "gh", side_effect=self.release_boundary()), patch.object(desktop, "run", side_effect=observed) as run, patch.object(publisher, "send_to_steam") as steamcmd, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORKSHOP_BACKEND", None)
            publisher.prepare("owner/example-mod", "v1.2.3", None, None, stage)
            publisher.upload(stage)
            run.assert_called_once()
            steamcmd.assert_not_called()

    def test_release_rejects_windows_device_names_before_extraction(self):
        for index, name in enumerate(("CONIN$", "CONOUT$", "COM¹", "LPT²", "CON .txt", "nested/LPT³.txt")):
            stage = self.root / f"stage-{index}"
            with self.subTest(name=name), patch.object(publisher, "gh", side_effect=self.release_boundary("Contents/" + name)):
                with self.assertRaisesRegex(ValueError, "reserved Windows names"):
                    publisher.prepare("owner/example-mod", "v1.2.3", None, None, stage)
            self.assertFalse(stage.exists(), "Invalid names must be rejected before the stage is committed")

    def test_release_rejects_unicode_path_aliases_before_extraction(self):
        pairs = (
            ("Caf\u00e9.txt", "Cafe\u0301.txt"),
            ("CAF\u00c9/menu.txt", "cafe\u0301/help.txt"),
            ("Caf\u00e9", "Cafe\u0301/help.txt"),
            ("\u03b1\u0345\u0301.txt", "\u03b1\u0301\u0345.txt"),
        )
        for index, names in enumerate(pairs):
            stage = self.root / f"stage-{index}"
            members = tuple("Contents/" + name for name in names)
            with self.subTest(names=names), patch.object(publisher, "gh", side_effect=self.release_boundary(*members)):
                with self.assertRaisesRegex(ValueError, "collide"):
                    publisher.prepare("owner/example-mod", "v1.2.3", None, None, stage)
                self.assertFalse(stage.exists(), "Colliding names must be rejected before the stage is committed")

    def test_folder_and_package_commands_work_without_authentication(self):
        result = self.cli("folder.py", self.content, "--app-id", "440", "--item-id", "1234")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Validated 1 files", result.stdout)
        self.assertNotIn("Steam session", result.stdout)
        output = self.root / "package"
        result = self.cli("package.py", self.content, "ExampleMod", "1.2.3", "--out", output)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(manifest["files"]["Contents/example.txt"], hashlib.sha256(b"portable content").hexdigest())

    def test_local_release_rejection_preserves_child_diagnostic_without_traceback(self):
        temporary = self.root / "scratch"
        temporary.mkdir()
        with patch.dict(os.environ, dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary))):
            result = self.cli("local.py", "exampleowner/examplemod", "v1.2.3-rc.1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Publisher stopped: Tags must use stable vMAJOR.MINOR.PATCH\n")
        self.assertEqual(list(temporary.iterdir()), [])

    def test_package_notes_file_preserves_bytes_at_limit(self):
        notes = self.root / "notes.txt"
        data = ("é" * 32766).encode("utf-8") + b"\r!\r\n"
        notes.write_bytes(data)
        output = self.root / "package"
        result = self.cli("package.py", self.content, "ExampleMod", "1.2.3", "--notes-file", notes, "--out", output)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((output / "release-notes.txt").read_bytes(), data)

    def test_package_notes_file_rejects_oversize_crlf_before_output(self):
        notes = self.root / "notes.txt"
        notes.write_bytes(b"x" * 65535 + b"\r\n")
        output = self.root / "new" / "package"
        result = self.cli("package.py", self.content, "ExampleMod", "1.2.3", "--notes-file", notes, "--out", output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Release change notes exceed the supported size", result.stderr)
        self.assertFalse(output.parent.exists())

    def test_default_auto_fails_without_a_runtime_and_never_uses_cached_steamcmd(self):
        steam = self.root / "steamcmd"
        steam.mkdir()
        (steam / "username").write_text("fixture_account")
        result = self.cli("folder.py", self.content, "--app-id", "440", "--item-id", "1234", "--publish",
                          "--steamcmd-dir", steam, "--offline", "--runtime-dir", self.root / "empty-runtime", "--backend", "auto")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Steamworks runtime is not cached", result.stderr)
        self.assertIn("no separate login or SteamCMD fallback", result.stdout)
        self.assertNotIn("Published", result.stdout)

    def test_desktop_help_lists_public_commands_only(self):
        result = self.cli("desktop.py", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for command in ("probe", "install-runtime", "listing"):
            self.assertRegex(result.stdout, rf"(?m)^[ \t]+{command}(?:[ \t]|$)")
        self.assertNotIn("_worker", result.stdout)
        self.assertNotIn("==SUPPRESS==", result.stdout)

    def test_listing_cli_rejects_oversized_raw_description_before_runtime(self):
        description = self.root / "description.txt"
        cache = self.root / "offline-runtime"
        for cause, data in (("CRLF fits only after normalization", b"x" * 7999 + b"\r\n"),
                            ("invalid UTF-8 beyond limit", b"x" * 8001 + b"\xff")):
            with self.subTest(cause=cause):
                description.write_bytes(data)
                result = self.cli("desktop.py", "listing", "--app-id", "440", "--item-id", "1234",
                                  "--description-file", description, "--offline", "--runtime-dir", cache)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("Workshop description exceeds Steam's 8000-byte limit", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(cache.exists(), "An invalid description must not open the runtime")

    def test_listing_cli_rejects_empty_preview_before_runtime_setup(self):
        preview = self.root / "empty preview.png"
        preview.write_bytes(b"")
        cache = self.root / "offline-runtime"
        result = self.cli(ROOT / "desktop.py", "listing", "--app-id", "440", "--item-id", "1234",
                          "--preview", preview, "--offline", "--runtime-dir", cache, cwd=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("preview image file is empty", result.stderr.lower())
        self.assertFalse(cache.exists(), "An empty preview must not initialize the runtime")

    def test_probe_offline_never_fetches_runtime_or_uploads(self):
        result = self.cli("desktop.py", "probe", "--app-id", "440", "--offline", "--runtime-dir", self.root / "empty")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime is not cached", result.stderr)
        self.assertNotIn("Installing", result.stdout)

    def test_auto_and_desktop_routes_use_current_session_and_preserve_snapshot(self):
        for backend in (None, "auto", "desktop"):
            with self.subTest(backend=backend), patch.dict(os.environ, {}, clear=False), patch.object(desktop, "run") as run, patch.object(publisher, "send_to_steam") as steamcmd:
                os.environ.pop("WORKSHOP_BACKEND", None)
                def observed(app, **kwargs):
                    self.assertEqual(app, "440")
                    self.assertEqual(kwargs["item_id"], "1234")
                    self.assertEqual((kwargs["content"] / "example.txt").read_text(), "portable content")
                    self.assertNotEqual(kwargs["content"], self.content)
                run.side_effect = observed
                folder.publish_folder(self.content, "440", "1234", self.root / "steamcmd", None,
                                      "Fixture notes", True, backend=backend)
                self.assertEqual(run.call_count, 1)
                steamcmd.assert_not_called()

    def test_backend_flag_overrides_environment_and_missing_desktop_never_falls_back(self):
        with patch.dict(os.environ, {"WORKSHOP_BACKEND": "steamcmd"}), patch.object(desktop, "run", side_effect=RuntimeError("No desktop")), patch.object(publisher, "send_to_steam") as steamcmd:
            with self.assertRaisesRegex(RuntimeError, "No desktop"):
                folder.publish_folder(self.content, "440", "1234", self.root / "steamcmd", "fixture",
                                      "", True, backend="desktop")
            steamcmd.assert_not_called()
        with patch.dict(os.environ, {"WORKSHOP_BACKEND": "invalid"}):
            with self.assertRaisesRegex(ValueError, "WORKSHOP_BACKEND"):
                folder.publish_folder(self.content, "440", "1234", self.root / "steamcmd", None, "", True)

    def test_steamcmd_environment_selection_is_explicit_and_platform_gated(self):
        with patch.dict(os.environ, {"WORKSHOP_BACKEND": "steamcmd"}), patch.object(publisher.sys, "platform", "linux"), patch.object(publisher, "send_to_steam") as steamcmd:
            folder.publish_folder(self.content, "440", "1234", self.root / "steamcmd", "fixture", "", True)
            steamcmd.assert_called_once()
        with patch.object(publisher.sys, "platform", "win32"), patch.object(publisher, "send_to_steam") as steamcmd:
            with self.assertRaisesRegex(ValueError, "Linux-only"):
                folder.publish_folder(self.content, "440", "1234", self.root / "steamcmd", "fixture", "", True, backend="steamcmd")
            steamcmd.assert_not_called()

    def test_portable_paths_reject_drives_streams_reserved_names_and_collisions(self):
        for name in ("D:/escape", "file:stream", "dir/CON.txt", "file.", "file ", "../file", "dir\\file", "dir/a?b",
                     "CONIN$", "CONOUT$", "COM¹", "LPT²", "CON .txt", "dir/lpt³.log"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                publisher.package_path("Contents/" + name, publisher.Mod("owner/mod", "Example", "1234", "Example-{version}.zip"))
        for name in ("console.txt", "com10.txt", "lpt-notes.txt"):
            self.assertEqual(str(content_files.content_name(name)), name)
        for names in (("Contents/A/x", "Contents/a/y"), ("Contents/a", "Contents/a/x"), ("Contents/a/x", "Contents/a")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                content_files.check_names(names)

    def test_reads_do_not_require_posix_no_follow_and_reject_reparse_points(self):
        with patch.object(content_files.os, "O_NOFOLLOW", 0, create=True):
            self.assertEqual(content_files.read_regular(self.content / "example.txt", 100), b"portable content")
        class Reparse:
            st_mode = 0o040755
            st_file_attributes = 0x400
        with patch.object(Path, "lstat", return_value=Reparse()):
            with self.assertRaisesRegex(ValueError, "reparse"):
                content_files.regular_stat(self.content)

    @unittest.skipUnless(os.name == "nt", "Native Windows junction check")
    def test_windows_junction_is_rejected_before_content_traversal(self):
        outside = self.root / "outside"
        outside.mkdir()
        junction = self.content / "junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
        try:
            result = self.cli("folder.py", self.content, "--app-id", "440", "--item-id", "1234")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("reparse", result.stderr)
        finally:
            junction.rmdir()


class NativeABI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cmake = shutil.which("cmake")
        cc = shutil.which("cc") if sys.platform.startswith("linux") else None
        if not (cmake or cc):
            raise unittest.SkipTest("CMake or a Linux C compiler is needed for the Steam ABI fixture")
        cls.temporary = tempfile.TemporaryDirectory(prefix="steam-abi-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        root = Path(cls.temporary.name)
        source = ROOT / "tests/fixtures/steam_stub.c"
        if cmake:
            (root / "CMakeLists.txt").write_text('cmake_minimum_required(VERSION 3.16)\nproject(SteamABIFixture C)\nadd_library(steam_stub SHARED "' + source.as_posix() + '")\n')
            subprocess.run([cmake, "-S", str(root), "-B", str(root / "build")], check=True, capture_output=True)
            subprocess.run([cmake, "--build", str(root / "build"), "--config", "Release"], check=True, capture_output=True)
            candidates = [p for p in (root / "build").rglob("*steam_stub*") if p.suffix in {".so", ".dll", ".dylib"}]
        else:
            library = root / "libsteam_stub.so"
            subprocess.run([cc, "-shared", "-fPIC", "-o", str(library), str(source)], check=True, capture_output=True)
            candidates = [library]
        assert len(candidates) == 1, candidates
        cls.library = candidates[0]
        cls.api = C.CDLL(str(cls.library))
        if os.name == "nt":
            import _ctypes
            cls.addClassCleanup(_ctypes.FreeLibrary, cls.api._handle)
        for name, result in (("test_reset", None), ("test_shutdowns", C.c_int), ("test_submits", C.c_int), ("test_app", C.c_uint32), ("test_item", C.c_uint64), ("test_content", C.c_char_p), ("test_notes", C.c_char_p), ("test_description", C.c_char_p), ("test_described", C.c_int), ("test_title", C.c_char_p), ("test_titled", C.c_int), ("test_contented", C.c_int), ("test_added", C.c_int), ("test_removed", C.c_int), ("test_removed_child", C.c_uint64), ("test_added_child", C.c_uint64), ("test_dependency_parent", C.c_uint64), ("test_created", C.c_int), ("test_created_type", C.c_int), ("test_tags", C.c_char_p), ("test_tag_count", C.c_int), ("test_visibility", C.c_int), ("test_preview", C.c_char_p), ("test_previewed", C.c_int)):
            function = getattr(cls.api, name)
            function.restype = result
            function.argtypes = [C.c_int] if name == "test_reset" else []

    def setUp(self):
        self.api.test_reset(0)
        loader = patch.object(desktop.C, "CDLL", return_value=self.api)
        loader.start()
        self.addCleanup(loader.stop)

    def test_listing_cli_reports_partial_confirmation_and_unattempted_changes(self):
        # Run the real CLI and isolated worker; only the cached Steam ABI library is fake.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for filename in ("desktop.py", "publisher.py", "content_files.py"):
                shutil.copyfile(ROOT / filename, root / filename)
            platform = steam_runtime.runtime_platform()
            member, pinned_digest = steam_runtime.RUNTIMES[platform]
            cache = root / "cache"
            library = cache / steam_runtime.VERSION / member
            library.parent.mkdir(parents=True)
            shutil.copyfile(self.library, library)
            runtime_source = (ROOT / "steam_runtime.py").read_text(encoding="utf-8")
            (root / "steam_runtime.py").write_text(
                runtime_source.replace(pinned_digest, hashlib.sha256(library.read_bytes()).hexdigest()), encoding="utf-8")
            description = root / "description.txt"
            description.write_text("private description canary", encoding="utf-8")
            args = [sys.executable, str(root / "desktop.py"), "listing", "--app-id", "440",
                    "--item-id", "1234", "--offline", "--runtime-dir", str(cache), "--title", "private title canary",
                    "--description-file", str(description), "--unrequire", "9", "--require", "11",
                    "--require", "22", "--require", "33"]
            for mode, reason in (("reject", "lacks permission"), ("wrong-id", "different required-item change")):
                with self.subTest(mode=mode):
                    result = subprocess.run(args, cwd=root, env={**os.environ, "WORKSHOP_TEST_DEPENDENCY_FAILURE": mode},
                                            capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("Workshop item 1234", result.stderr)
                    self.assertIn("Confirmed: title and description, remove required item 9, add required item 11", result.stderr)
                    self.assertIn("Not confirmed: add required item 22", result.stderr)
                    self.assertIn(reason, result.stderr)
                    self.assertIn("Not attempted: add required item 33", result.stderr)
                    self.assertNotIn("private title canary", result.stderr)
                    self.assertNotIn("private description canary", result.stderr)
                    self.assertNotIn("Updated Workshop", result.stderr)

    def isolated_cli(self, root: Path) -> Path:
        """Copy the real CLI into root with only the cached Steam library replaced by the stub."""
        for filename in ("desktop.py", "folder.py", "publisher.py", "content_files.py", "session.py"):
            shutil.copyfile(ROOT / filename, root / filename)
        platform = steam_runtime.runtime_platform()
        member, pinned_digest = steam_runtime.RUNTIMES[platform]
        cache = root / "cache"
        library = cache / steam_runtime.VERSION / member
        library.parent.mkdir(parents=True)
        shutil.copyfile(self.library, library)
        runtime_source = (ROOT / "steam_runtime.py").read_text(encoding="utf-8")
        (root / "steam_runtime.py").write_text(
            runtime_source.replace(pinned_digest, hashlib.sha256(library.read_bytes()).hexdigest()), encoding="utf-8")
        return cache

    def zomboid_folder(self, root: Path, extra: str = "") -> Path:
        workshop = root / "Workshop" / "Example Mod"
        (workshop / "Contents/mods/Example/42").mkdir(parents=True)
        (workshop / "Contents/mods/Example/42/mod.info").write_text("name=Example\n", encoding="utf-8")
        (workshop / "preview.png").write_bytes(b"\x89PNG fixture")
        (workshop / "workshop.txt").write_text(
            "version=1\n" + extra + "title=Example ü\ndescription=[h1]Example[/h1]\ndescription=Second line\n"
            "tags=Build 42;Multiplayer; QoL ;Build 42\nvisibility=friendsOnly\n", encoding="utf-8")
        return workshop

    def test_folder_create_makes_one_item_with_its_listing_and_records_the_id(self):
        # Hand-worked expectations: CreateItem once with app 108600 and file type 0 (community); one update
        # carrying the content, title, both description lines, three distinct trimmed tags, visibility 1
        # (friendsOnly) and the preview; then id= written right after version=.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            workshop = self.zomboid_folder(root)
            metadata = workshop / "workshop.txt"
            before = metadata.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8")
            metadata.write_bytes(before)
            record = root / "record.txt"
            args = [sys.executable, str(root / "folder.py"), str(workshop), "--create", "--publish", "--backend", "desktop",
                    "--offline", "--runtime-dir", str(cache), "--timeout", "5"]
            env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                   "WORKSHOP_TEST_APP_ID": "108600", "WORKSHOP_TEST_RECORD": str(record)}
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            submitted = dict(line.split("=", 1) for line in record.read_text(encoding="utf-8").splitlines() if "=" in line)
            self.assertEqual(submitted["created"], "1")
            self.assertEqual(submitted["type"], "0")
            self.assertEqual(submitted["app"], "108600")
            self.assertEqual(submitted["item"], "4242424242424")
            self.assertEqual(submitted["title"], "Example ü")
            self.assertEqual(submitted["tags"], "Build 42;Multiplayer;QoL")
            self.assertEqual(submitted["visibility"], "1")
            content = Path(submitted["content"])
            self.assertEqual(content.name, "Contents")
            self.assertEqual(Path(submitted["preview"]), content.parent / "preview.png")
            self.assertEqual(content.parent.parent, (root / ".local/share/steam-workshop-publisher/uploads").resolve())
            self.assertIn(f"Upload snapshot: {content.parent}", result.stdout)
            self.assertFalse(content.parent.exists())
            self.assertEqual((workshop / "preview.png").read_bytes(), b"\x89PNG fixture")
            self.assertIn("Created Workshop item 4242424242424", result.stdout)
            self.assertEqual(metadata.read_bytes(), before.replace(
                b"version=1\r\n", b"version=1\r\nid=4242424242424\r\n", 1))
            # A second create refuses before Steam: the folder now names its item.
            again = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(again.returncode, 1)
            self.assertIn("already names item 4242424242424", again.stderr)

    def test_folder_create_preserves_bom_and_crlf_when_recording_item_id(self):
        title = "title=Example ü\r\n".encode("utf-8")
        listing = title + b"visibility=private\r\ndescription=An unterminated final line"
        for version in (b"version=1\r\n", b""):
            with self.subTest(version_first=bool(version)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                cache = self.isolated_cli(root)
                workshop = self.zomboid_folder(root)
                metadata = workshop / "workshop.txt"
                metadata.write_bytes(BOM_UTF8 + version + listing)
                expected = BOM_UTF8 + version + b"id=4242424242424\r\n" + listing
                record = root / "record.txt"
                args = [sys.executable, str(root / "folder.py"), str(workshop), "--create", "--publish",
                        "--backend", "desktop", "--offline", "--runtime-dir", str(cache), "--timeout", "5"]
                env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root), "PYTHONIOENCODING": "utf-8",
                       "WORKSHOP_TEST_APP_ID": "108600", "WORKSHOP_TEST_RECORD": str(record), "WORKSHOP_TEST_MODE": "0"}
                result = subprocess.run(args, cwd=root, capture_output=True, encoding="utf-8", timeout=30, env=env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Created Workshop item 4242424242424", result.stdout)
                self.assertIn("title=Example ü", record.read_text(encoding="utf-8").splitlines())
                self.assertEqual(metadata.read_bytes(), expected)

                # A second create must refuse before the native fixture is reached.
                record.unlink()
                result = subprocess.run(args, cwd=root, capture_output=True, encoding="utf-8", timeout=30, env=env)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("already names item 4242424242424", result.stderr)
                self.assertFalse(record.exists())
                self.assertEqual(metadata.read_bytes(), expected)

    def test_folder_create_reports_confirmed_item_when_workshop_txt_replace_fails(self):
        # Run the real CLI plus native stub; inject only the final metadata replacement failure.
        driver = """
import os, runpy, sys
from pathlib import Path
program, workshop, *arguments = sys.argv[1:]
metadata = (Path(workshop) / "workshop.txt").resolve()
native_replace = os.replace
def replace(source, target, *args, **kwargs):
    if Path(target) == metadata:
        raise PermissionError("fixture blocked the metadata replacement")
    return native_replace(source, target, *args, **kwargs)
os.replace = replace
sys.argv = [program, workshop, *arguments]
runpy.run_path(program, run_name="__main__")
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            workshop = self.zomboid_folder(root)
            metadata = workshop / "workshop.txt"
            before = metadata.read_bytes()
            old_temp = metadata.with_name("workshop.txt.tmp")
            old_temp.write_bytes(b"keep this unrelated file")
            before_entries = set(workshop.iterdir())
            record = root / "record.txt"
            base = [sys.executable, str(root / "folder.py"), str(workshop)]
            args = [*base, "--create", "--publish", "--backend", "desktop",
                    "--offline", "--runtime-dir", str(cache), "--timeout", "5"]
            env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                   "WORKSHOP_TEST_APP_ID": "108600", "WORKSHOP_TEST_RECORD": str(record),
                   "WORKSHOP_TEST_MODE": "0"}
            result = subprocess.run([sys.executable, "-c", driver, *args[1:]], cwd=root, capture_output=True,
                                    encoding="utf-8", timeout=30, env={**env, "PYTHONIOENCODING": "utf-8"})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            item = "4242424242424"
            submitted = record.read_text(encoding="utf-8")
            self.assertIn("created=1\n", submitted)
            self.assertIn(f"item={item}\n", submitted)
            self.assertIn(f"Created Workshop item {item} and published its content", result.stderr)
            self.assertIn(f"https://steamcommunity.com/sharedfiles/filedetails/?id={item}", result.stderr)
            self.assertIn(f"Could not record id={item} in {metadata.resolve()}", result.stderr)
            self.assertIn("fixture blocked the metadata replacement", result.stderr)
            self.assertIn(f"Add id={item} to {metadata.resolve()}", result.stderr)
            self.assertIn("Do not run --create again", result.stderr)
            self.assertNotIn("Wrote id=", result.stdout + result.stderr)
            self.assertNotIn("Upload snapshot retained", result.stderr)
            self.assertEqual(list((root / ".local/share/steam-workshop-publisher/uploads").iterdir()), [])
            self.assertEqual(metadata.read_bytes(), before)
            self.assertEqual(set(workshop.iterdir()), before_entries)
            self.assertEqual(old_temp.read_bytes(), b"keep this unrelated file")

            # Apply the reported recovery, and demonstrate that the folder now targets the existing item.
            metadata.write_text(f"id={item}\n" + metadata.read_text(encoding="utf-8"), encoding="utf-8")
            record.unlink()
            existing = subprocess.run([*base, "--dry-run"], cwd=root, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(existing.returncode, 0, existing.stdout + existing.stderr)
            self.assertIn(f"existing Workshop item {item}", existing.stdout)
            duplicate = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(duplicate.returncode, 1, duplicate.stdout + duplicate.stderr)
            self.assertIn(f"already names item {item}", duplicate.stderr)
            self.assertFalse(record.exists())

    def test_folder_create_names_the_created_item_when_its_first_update_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            workshop = self.zomboid_folder(root)
            before = (workshop / "workshop.txt").read_bytes()
            record = root / "record.txt"
            args = [sys.executable, str(root / "folder.py"), str(workshop), "--create", "--publish", "--backend", "desktop",
                    "--offline", "--runtime-dir", str(cache), "--timeout", "5"]
            env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root), "WORKSHOP_TEST_APP_ID": "108600",
                   "WORKSHOP_TEST_RECORD": str(record), "WORKSHOP_TEST_MODE": "7"}
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Workshop item 4242424242424 was created", result.stderr)
            self.assertIn("instead of creating another", result.stderr)
            self.assertEqual((workshop / "workshop.txt").read_bytes(), before)
            submitted = dict(line.split("=", 1) for line in record.read_text(encoding="utf-8").splitlines() if "=" in line)
            self.assertEqual(submitted["created"], "1")
            self.assertEqual(submitted["item"], "4242424242424")
            content = Path(submitted["content"])
            preview = Path(submitted["preview"])
            source = workshop / "Contents/mods/Example/42/mod.info"
            original_content = source.read_bytes()
            source.write_bytes(b"name=Changed")
            (workshop / "preview.png").write_bytes(b"\x89PNG later")
            self.assertEqual((content / "mods/Example/42/mod.info").read_bytes(), original_content)
            self.assertEqual(preview, content.parent / "preview.png")
            self.assertEqual(preview.read_bytes(), b"\x89PNG fixture")
            self.assertIn(f"Upload snapshot retained at {content.parent}", result.stderr)

    def test_folder_create_checks_the_listing_before_steam(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for extra, edit, message in (("id=55\n", None, "already names item 55"),
                                         ("", "preview", "preview.png"),
                                         ("", "visibility", "visibility=")):
                with self.subTest(message=message):
                    workshop = self.zomboid_folder(root / message.replace("=", "").replace(" ", "_"), extra)
                    if edit == "preview":
                        (workshop / "preview.png").unlink()
                    if edit == "visibility":
                        text = (workshop / "workshop.txt").read_text(encoding="utf-8").replace("friendsOnly", "everyone")
                        (workshop / "workshop.txt").write_text(text, encoding="utf-8")
                    with patch("desktop.run", side_effect=AssertionError("Steam must not be reached")):
                        with self.assertRaisesRegex(ValueError, message):
                            folder.create_folder(workshop, "", True, backend="desktop")
            with self.assertRaisesRegex(ValueError, "desktop Steam session"):
                folder.create_folder(self.zomboid_folder(root / "steamcmd"), "", True, backend="steamcmd")

    def test_listing_cli_replaces_only_the_preview(self):
        # Hand-worked expectation: one update to item 1234 that sets the preview path and nothing else.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            preview = root / "new preview.png"
            preview.write_bytes(b"\x89PNG fixture")
            record = root / "record.txt"
            args = [sys.executable, str(root / "desktop.py"), "listing", "--app-id", "440", "--item-id", "1234",
                    "--offline", "--runtime-dir", str(cache), "--preview", str(preview)]
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30,
                                    env={**os.environ, "WORKSHOP_TEST_RECORD": str(record)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Updated Workshop item 1234: preview. No content was uploaded", result.stdout)
            submitted = dict(line.split("=", 1) for line in record.read_text(encoding="utf-8").splitlines() if "=" in line)
            self.assertEqual(submitted["item"], "1234")
            self.assertEqual(Path(submitted["preview"]), preview.resolve())
            self.assertEqual((submitted["created"], submitted["title"], submitted["description"], submitted["content"],
                              submitted["tags"], submitted["visibility"]), ("0", "", "", "", "", "-1"))
            big = root / "big.png"
            big.write_bytes(b"0" * (1024 * 1024 + 1))
            refused = subprocess.run(args[:-1] + [str(big)], cwd=root, capture_output=True, text=True, timeout=30)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("at most 1 MB", refused.stderr)

    @staticmethod
    def interrupt_after_wait():
        """Signal only the isolated CLI after its real helper exits and its receipt is visible."""
        return """
import runpy, signal, subprocess, sys
from pathlib import Path
receipt, stream, program, *args = sys.argv[1:]
receipt = Path(receipt)
original_stderr = sys.stderr

class WriteOnlyStderr:
    def write(self, message):
        return original_stderr.write(message)

class InterruptAfterWait(subprocess.Popen):
    spawned = False

    def __init__(self, command, *args, **kwargs):
        assert "_worker" in command and not type(self).spawned
        type(self).spawned = True
        self.log = kwargs["stdout"]
        super().__init__(command, *args, **kwargs)

    def wait(self, *args, **kwargs):
        status = super().wait(*args, **kwargs)
        if not receipt.exists():
            position = self.log.tell()
            self.log.seek(0)
            receipt.write_bytes(self.log.read())
            self.log.seek(position)
            if stream == "write-only":
                sys.stderr = WriteOnlyStderr()
            if stream == "signal-on-read":
                read = self.log.read
                def interrupt_read(*args):
                    signal.raise_signal(signal.SIGINT)
                    return read(*args)
                self.log.read = interrupt_read
            else:
                signal.raise_signal(signal.SIGINT)
        return status

subprocess.Popen = InterruptAfterWait
sys.argv = [program, *args]
try:
    runpy.run_path(program, run_name="__main__")
finally:
    sys.stderr = original_stderr
"""

    def interrupted_cli(self, root, env, receipt, stream, args):
        stderr = subprocess.PIPE
        if stream == "closed":
            # A broken descriptor also exercises CPython's final stream flush.
            read_end, stderr = os.pipe()
            os.close(read_end)
        try:
            return subprocess.run([sys.executable, "-c", self.interrupt_after_wait(), str(receipt), stream, *args],
                                  cwd=root, env=env, stdout=subprocess.PIPE, stderr=stderr, text=True, timeout=15)
        finally:
            if stream == "closed":
                os.close(stderr)

    @unittest.skipUnless(os.name == "posix", "POSIX signal delivery")
    def test_folder_create_signal_during_first_update_keeps_id_and_snapshot_not_metadata(self):
        item = "4242424242424"
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                cache = self.isolated_cli(root)
                workshop = self.zomboid_folder(root)
                before = (workshop / "workshop.txt").read_bytes()
                record = root / "submitted"
                env = {**os.environ, "HOME": str(root), "TMPDIR": str(root),
                       "WORKSHOP_TEST_APP_ID": "108600", "WORKSHOP_TEST_MODE": "20",
                       "WORKSHOP_TEST_RECORD": str(record)}
                args = [sys.executable, str(root / "folder.py"), str(workshop), "--create", "--publish",
                        "--backend", "desktop", "--offline", "--runtime-dir", str(cache), "--timeout", "15"]
                with subprocess.Popen(args, cwd=root, env=env, text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        deadline = time.monotonic() + 8
                        while child.poll() is None and time.monotonic() < deadline:
                            if record.exists() and b"\ndescription=" in record.read_bytes():
                                break
                            time.sleep(.01)
                        submitted = dict(line.split("=", 1) for line in record.read_text(encoding="utf-8").splitlines()
                                         if "=" in line)
                        self.assertEqual((submitted["created"], submitted["submits"], submitted["item"]), ("1", "1", item))
                        child.send_signal(sig)
                        out, err = child.communicate(timeout=8)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.communicate()
                self.assertEqual(child.returncode, 128 + sig, out + err)
                self.assertIn(f"Workshop item {item} was created", err)
                self.assertIn("first update was not confirmed", err)
                self.assertIn(f"id={item}", err)
                self.assertIn("without --create", err)
                self.assertNotIn("published its content", out + err)
                self.assertEqual((workshop / "workshop.txt").read_bytes(), before)
                self.assertFalse(list(root.glob("workshop-desktop-*")))
                stage = Path(submitted["content"]).parent
                self.assertIn(f"Upload snapshot retained at {stage}", err)
                self.assertEqual((stage / "preview.png").read_bytes(), b"\x89PNG fixture")
                self.assertEqual((stage / "Contents/mods/Example/42/mod.info").read_bytes(), b"name=Example\n")
                self.assertEqual(json.loads((stage / "created-item.json").read_bytes()),
                                 {"app_id": "108600", "item_id": item})

    def test_folder_create_interrupted_after_wait_distinguishes_creation_from_publication(self):
        cases = (("0", "normal"), ("7", "write-only"), ("19", "normal"), ("0", "closed"), ("0", "signal-on-read"))
        for mode, stream in cases:
            with self.subTest(mode=mode, stream=stream), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                cache = self.isolated_cli(root)
                workshop = self.zomboid_folder(root)
                before = (workshop / "workshop.txt").read_bytes()
                env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                       "WORKSHOP_TEST_APP_ID": "108600", "WORKSHOP_TEST_MODE": mode}
                args = [str(root / "folder.py"), str(workshop), "--create", "--publish",
                        "--backend", "desktop", "--offline", "--runtime-dir", str(cache)]
                result = self.interrupted_cli(root, env, root / "receipt", stream, args)
                self.assertEqual(result.returncode, 130, result)
                self.assertEqual((workshop / "workshop.txt").read_bytes(), before)
                self.assertNotIn("published its content", result.stdout)
                self.assertNotIn("Wrote id=", result.stdout)
                stage, = (root / ".local/share/steam-workshop-publisher/uploads").glob("workshop-create-*")
                self.assertEqual((stage / "created-item.json").exists(), mode != "19")
                if stream == "closed":
                    continue
                self.assertNotIn("private-native-error-canary", result.stderr)
                if mode == "19":
                    self.assertIn("No new Workshop item ID was confirmed", result.stderr)
                    self.assertIn("Steam may still have created an item", result.stderr)
                    self.assertNotIn("4242424242424", result.stderr)
                else:
                    self.assertIn("Workshop item 4242424242424 was created", result.stderr)
                    self.assertIn("without --create", result.stderr)
                self.assertEqual("Steam confirmed its first update" in result.stderr, mode == "0")
                self.assertEqual("first update was not confirmed" in result.stderr, mode == "7")

    def test_listing_cli_interrupt_after_helper_wait_names_item_before_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            args = [str(root / "desktop.py"), "listing", "--app-id", "440", "--item-id", "1234",
                    "--offline", "--runtime-dir", str(cache), "--title", "synthetic title canary",
                    "--require", "11"]
            cases = (("0", True, "normal"), ("15", False, "normal"),
                     ("0", True, "closed"), ("0", True, "write-only"))
            for mode, confirmed, stream in cases:
                with self.subTest(confirmed=confirmed, stderr=stream):
                    closed_stderr = stream == "closed"
                    suffix = f"{mode}-{stream}"
                    receipt, record = root / f"receipt-{suffix}", root / f"submit-{suffix}"
                    env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                           "WORKSHOP_TEST_MODE": mode, "WORKSHOP_TEST_APP_ID": "440",
                           "WORKSHOP_TEST_RECORD": str(record)}
                    result = self.interrupted_cli(root, env, receipt, stream, args)
                    messages = [line.removeprefix(desktop.RESULT_PREFIX)
                                for line in receipt.read_text(encoding="utf-8").splitlines()
                                if line.startswith(desktop.RESULT_PREFIX)]
                    self.assertEqual(len(messages), 1, messages)
                    reported = json.loads(messages[0])
                    self.assertIs(reported["ok"], confirmed)
                    if confirmed:
                        self.assertEqual(reported["require"], ["11"])
                    else:
                        self.assertEqual(reported["confirmed_changes"], 1)
                    submitted = dict(
                        line.split("=", 1) for line in record.read_text(encoding="utf-8").splitlines()
                    )
                    self.assertEqual((submitted["item"], submitted["submits"]), ("1234", "1"))
                    self.assertEqual(result.returncode, 130, result.stdout + (result.stderr or ""))
                    self.assertEqual(result.stdout, "")
                    if closed_stderr:
                        continue
                    self.assertIn("Workshop item 1234", result.stderr)
                    self.assertIn("Check the item in Steam before retrying.", result.stderr)
                    complete = "Steam confirmed all requested listing changes."
                    if confirmed:
                        self.assertIn(complete, result.stderr)
                    else:
                        self.assertIn("Steam may have applied some or all of the listing changes.", result.stderr)
                        self.assertNotIn(complete, result.stderr)
                    self.assertNotIn("synthetic title canary", result.stdout + result.stderr)

    def test_listing_cli_reads_complete_large_dependency_receipt(self):
        # Full-width valid IDs cross the old 16 KiB receipt boundary while the
        # complete CLI invocation stays comfortably within Windows' argv limit.
        ids = [str(10**19 + index) for index in range(680)]
        item_id = "1234"
        cases = (("regular", ["11"], ["19"]), ("large", ids[340:], ids[:340]),
                 ("interrupted", ids[340:], ids[:340]))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            for label, required, unrequired in cases:
                with self.subTest(mode=label):
                    record = root / f"dependencies-{label}"
                    upload = root / f"upload-{label}"
                    env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                           "WORKSHOP_TEST_MODE": "0", "WORKSHOP_TEST_APP_ID": "440",
                           "WORKSHOP_TEST_DEPENDENCY_RECORD": str(record), "WORKSHOP_TEST_RECORD": str(upload)}
                    args = [str(root / "desktop.py"), "listing", "--app-id", "440", "--item-id", item_id,
                            "--offline", "--runtime-dir", str(cache)]
                    for flag, children in (("--require", required), ("--unrequire", unrequired)):
                        args.extend(token for child in children for token in (flag, child))
                    receipt = root / f"receipt-{label}"
                    driver = ["-c", self.interrupt_after_wait(), str(receipt), "normal"]
                    interrupted = label == "interrupted"
                    result = subprocess.run(
                        [sys.executable, *(driver if interrupted else []), *args],
                        cwd=root, env=env, capture_output=True, text=True, timeout=15,
                    )
                    calls = ([f"remove {item_id} {child}" for child in unrequired]
                             + [f"add {item_id} {child}" for child in required])
                    self.assertEqual(record.read_text(encoding="utf-8").splitlines(), calls)
                    self.assertFalse(upload.exists())
                    if interrupted:
                        raw = receipt.read_bytes()
                        self.assertGreater(len(raw), 16_384)
                        line, = raw.decode("utf-8").splitlines()
                        self.assertTrue(line.startswith(desktop.RESULT_PREFIX))
                        value = json.loads(line.removeprefix(desktop.RESULT_PREFIX))
                        self.assertTrue(value["ok"])
                        self.assertEqual((value["require"], value["unrequire"]), (required, unrequired))
                        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertIn("Steam confirmed all requested listing changes.", result.stderr)
                        self.assertIn("Check the item in Steam before retrying.", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stderr, "")
                        changes = [f"required +{child}" for child in required]
                        changes += [f"required -{child}" for child in unrequired]
                        self.assertEqual(
                            result.stdout, f"Updated Workshop item {item_id}: {', '.join(changes)}. "
                            "No content was uploaded\n",
                        )

    def test_listing_cli_rejects_empty_preview_without_submission(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            preview = root / "empty preview.png"
            preview.write_bytes(b"")
            args = [sys.executable, str(root / "desktop.py"), "listing", "--app-id", "440", "--item-id", "1234",
                    "--offline", "--runtime-dir", str(cache), "--preview", str(preview)]
            for label, flags in (("preview only", []), ("with title", ["--title", "Fixture title"])):
                with self.subTest(label=label):
                    record = root / f"{label} receipt.txt"
                    env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root),
                           "WORKSHOP_TEST_RECORD": str(record), "WORKSHOP_TEST_MODE": "0",
                           "WORKSHOP_TEST_APP_ID": "440"}
                    result = subprocess.run([*args, *flags], cwd=root, capture_output=True, text=True,
                                            timeout=30, env=env)
                    self.assertFalse(record.exists(), f"Native stub submitted an empty preview: {result.stdout}")
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("preview image file is empty", result.stderr.lower())
                    self.assertEqual(preview.read_bytes(), b"")

    def test_listing_cli_submits_normalized_description_at_raw_byte_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = self.isolated_cli(root)
            record = root / "record.txt"
            description = root / "description.txt"
            prefix = ("é" * 3998).encode("utf-8")
            description.write_bytes(prefix + b"\r\nx\r")  # 8000 input bytes
            args = [sys.executable, str(root / "desktop.py"), "listing", "--app-id", "440", "--item-id", "1234",
                    "--description-file", str(description), "--offline", "--runtime-dir", str(cache)]
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=30,
                                    env={**os.environ, "WORKSHOP_TEST_RECORD": str(record)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Updated Workshop item 1234: description. No content was uploaded", result.stdout)
            # The C stub records the submitted UTF-8 in text mode, including its own final newline.
            newline = os.linesep.encode("ascii")
            self.assertEqual(record.read_bytes().partition(b"description=")[2],
                             prefix + newline + b"x" + newline + newline)

    def test_native_create_returns_the_new_item_and_first_update_sets_the_listing(self):
        steam = desktop.Steam(self.library, 440)
        try:
            item = steam.create(440, 1)
            steam.upload(440, item, Path.cwd() / "content", "First", 1, "Line one\nLine two", "Title ü",
                         ["Build 42", "QoL"], "friends", Path.cwd() / "preview.png")
        finally:
            steam.close()
        self.assertEqual(item, 4242424242424)
        self.assertEqual(self.api.test_created(), 1)
        self.assertEqual(self.api.test_created_type(), 0)
        self.assertEqual(self.api.test_item(), 4242424242424)
        self.assertEqual(self.api.test_title().decode("utf-8"), "Title ü")
        self.assertEqual(self.api.test_description().decode("utf-8"), "Line one\nLine two")
        self.assertEqual(self.api.test_tags().decode("utf-8"), "Build 42;QoL")
        self.assertEqual(self.api.test_tag_count(), 2)
        self.assertEqual(self.api.test_visibility(), 1)
        self.assertEqual(self.api.test_preview().decode("utf-8"), str(Path.cwd() / "preview.png"))
        self.assertEqual(self.api.test_submits(), 1)

    def test_native_create_refusals_and_missing_ids_never_report_an_item(self):
        for mode, message in ((18, "refused to create"), (19, "no new item ID")):
            with self.subTest(mode=mode):
                self.api.test_reset(mode)
                steam = desktop.Steam(self.library, 440)
                try:
                    with self.assertRaisesRegex(RuntimeError, message):
                        steam.create(440, 1)
                finally:
                    steam.close()
                self.assertEqual(self.api.test_submits(), 0)

    def test_native_ffi_preserves_app_item_unicode_and_content_only_update(self):
        steam = desktop.Steam(self.library, 440)
        try:
            steam.upload(440, 12345678901234, Path.cwd() / "fixture ü", "Changes\nПривет", 1)
        finally:
            steam.close()
        self.assertEqual(self.api.test_app(), 440)
        self.assertEqual(self.api.test_item(), 12345678901234)
        self.assertEqual(self.api.test_notes().decode("utf-8"), "Changes\nПривет")
        self.assertEqual(self.api.test_content().decode("utf-8"), str(Path.cwd() / "fixture ü"))
        self.assertEqual(self.api.test_submits(), 1)
        self.assertEqual(self.api.test_shutdowns(), 1)
        self.assertEqual(self.api.test_described(), 0, "The listing is kept unless a description is given")

    def test_native_description_replaces_listing_text_or_stops_before_submit(self):
        steam = desktop.Steam(self.library, 440)
        try:
            steam.upload(440, 1234, Path.cwd(), "notes", 1, "[h2]Über[/h2]\nLine")
        finally:
            steam.close()
        self.assertEqual(self.api.test_description().decode("utf-8"), "[h2]Über[/h2]\nLine")
        self.assertEqual((self.api.test_described(), self.api.test_submits()), (1, 1))
        self.api.test_reset(13)
        steam = desktop.Steam(self.library, 440)
        try:
            with self.assertRaisesRegex(RuntimeError, "description"):
                steam.upload(440, 1234, Path.cwd(), "notes", 1, "text")
        finally:
            steam.close()
        self.assertEqual(self.api.test_submits(), 0)

    def test_native_listing_update_changes_title_without_content(self):
        steam = desktop.Steam(self.library, 440)
        try:
            steam.upload(440, 1234, None, "", 1, None, "Second Ünder - Title")
        finally:
            steam.close()
        self.assertEqual(self.api.test_title().decode("utf-8"), "Second Ünder - Title")
        self.assertEqual((self.api.test_titled(), self.api.test_contented(), self.api.test_described(), self.api.test_submits()), (1, 0, 0, 1),
                         "A listing edit sends no content and keeps the description")
        self.api.test_reset(14)
        steam = desktop.Steam(self.library, 440)
        try:
            with self.assertRaisesRegex(RuntimeError, "title"):
                steam.upload(440, 1234, None, "", 1, None, "Title")
        finally:
            steam.close()
        self.assertEqual(self.api.test_submits(), 0, "A refused title stops before anything is submitted")

    def test_native_required_items_are_added_and_removed_exactly(self):
        steam = desktop.Steam(self.library, 440)
        try:
            steam.dependency(12345678901234, 3403870858, False, 1)
            steam.dependency(12345678901234, 777, True, 1)
        finally:
            steam.close()
        self.assertEqual((self.api.test_removed(), self.api.test_removed_child()), (1, 3403870858))
        self.assertEqual((self.api.test_added(), self.api.test_added_child()), (1, 777))
        self.assertEqual(self.api.test_dependency_parent(), 12345678901234)
        self.assertEqual(self.api.test_submits(), 0, "Required items change without an item update")
        for mode, message in ((15, "refused"), (16, "permission"), (17, "different required-item"), (10, "timed out")):
            self.api.test_reset(mode)
            steam = desktop.Steam(self.library, 440)
            try:
                with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, message):
                    steam.dependency(1234, 99, False, 0.01)
            finally:
                steam.close()

    def test_native_detection_refuses_unavailable_logins_without_submitting(self):
        for mode, message, shutdowns in ((1, "not running", 0), (2, "not online", 1), (3, "initialization failed", 0), (4, "different application", 1)):
            self.api.test_reset(mode)
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, message) as caught:
                desktop.Steam(self.library, 440)
            self.assertNotIn("private-native-error-canary", str(caught.exception))
            self.assertEqual(self.api.test_shutdowns(), shutdowns)
            self.assertEqual(self.api.test_submits(), 0)

    def test_native_results_timeouts_and_disconnects_cannot_report_success(self):
        for mode, message in ((5, "refused"), (6, "valid Workshop"), (7, "permission"), (8, "different item"), (9, "agreement"), (10, "timed out"), (11, "offline"), (12, "content folder")):
            self.api.test_reset(mode)
            steam = desktop.Steam(self.library, 440)
            try:
                with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, message):
                    steam.upload(440, 1234, Path.cwd(), "fixture", 0.01)
            finally:
                steam.close()
            self.assertEqual(self.api.test_shutdowns(), 1)


class ProcessAndRuntime(unittest.TestCase):
    def test_helper_uses_same_interpreter_isolated_app_and_withholds_native_output(self):
        class Finished:
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        def launch(arguments, **kwargs):
            self.assertEqual(arguments[0], sys.executable)
            self.assertEqual((Path(kwargs["cwd"]) / "steam_appid.txt").read_text(), "440")
            self.assertEqual(kwargs["env"]["SteamAppId"], "440")
            for name in ("GH_TOKEN", "STEAM_SESSION_KEY", "SOURCE_RELEASES_TOKEN", "STEAM_USERNAME"):
                self.assertNotIn(name, kwargs["env"])
            kwargs["stdout"].write(b"private-native-canary\n" + desktop.RESULT_PREFIX.encode() + b'{"ok":true,"backend":"desktop","uploaded":false}\n')
            return Finished()
        with patch.object(desktop, "install"), patch.object(desktop.subprocess, "Popen", side_effect=launch), patch.dict(os.environ, {"GH_TOKEN": "private", "STEAM_USERNAME": "private"}):
            self.assertTrue(desktop.run("440")["ok"])

    def test_parent_timeout_kills_and_reaps_only_its_helper(self):
        children, directories = [], []
        real_popen = subprocess.Popen
        def launch(*args, **kwargs):
            directories.append(Path(kwargs["cwd"]))
            child = real_popen([sys.executable, "-c", "import time;time.sleep(60)"], cwd=kwargs["cwd"], stdin=subprocess.DEVNULL)
            children.append(child)
            return child
        with patch.object(desktop, "install"), patch.object(desktop.subprocess, "Popen", side_effect=launch), patch.object(desktop.time, "monotonic", side_effect=[0, 1000]):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                desktop.run("440")
        self.assertIsNotNone(children[0].returncode)
        self.assertFalse(directories[0].exists(), "Helper must exit before Windows can remove its working directory")

    def test_runtime_platform_selection_and_cached_hashes(self):
        for system, machine, python_platform, expected in (("linux", "x86_64", "linux-x86_64", "linux64"), ("linux", "aarch64", "linux-aarch64", "linuxarm64"), ("win32", "AMD64", "win-amd64", "win64"), ("darwin", "arm64", "macosx-11.0-arm64", "osx"), ("darwin", "x86_64", "macosx-10.9-x86_64", "osx")):
            with self.subTest(system=system, machine=machine), patch.object(steam_runtime.sys, "platform", system), patch.object(steam_runtime.platform, "machine", return_value=machine), patch.object(steam_runtime.sysconfig, "get_platform", return_value=python_platform):
                self.assertEqual(steam_runtime.runtime_platform(), expected)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            member, _ = steam_runtime.RUNTIMES[steam_runtime.runtime_platform()]
            lib = root / steam_runtime.VERSION / member
            lib.parent.mkdir(parents=True)
            lib.write_bytes(b"untrusted")
            with patch.object(steam_runtime.urllib.request, "urlopen") as download:
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    steam_runtime.install(root)
                download.assert_not_called()


class PackageMemberStreaming(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.content = self.root / "content"
        self.content.mkdir()
        self.asset = self.content / "sample.bin"
        self.asset.write_bytes(b"fixture data")

    def build(self, label):
        out = self.root / label
        package.build(self.content, "Example", "1.2.3", out, "fixture café")
        return out

    def artifacts(self, folder):
        return {path.name: path.read_bytes() for path in folder.iterdir()}

    def legacy_artifacts(self):
        # Independent buffered reference for these small fixtures, never a second
        # call into the implementation being tested.
        raw = io.BytesIO()
        files = {}
        with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(self.content.rglob("*")):
                if not path.is_file():
                    continue
                name = "Contents/" + path.relative_to(self.content).as_posix()
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                data = path.read_bytes()
                archive.writestr(info, data)
                files[name] = hashlib.sha256(data).hexdigest()
        archive_bytes = raw.getvalue()
        notes = "fixture café".encode("utf-8")
        manifest = {"id": "Example", "version": "1.2.3", "archiveSha256": hashlib.sha256(archive_bytes).hexdigest(),
                    "notesSha256": hashlib.sha256(notes).hexdigest(), "files": files}
        manifest_bytes = (json.dumps(manifest, indent=2) + "\n").replace("\n", os.linesep).encode("ascii")
        return {"Example-1.2.3.zip": archive_bytes, "manifest.json": manifest_bytes, "release-notes.txt": notes}

    def test_stock_and_higher_caps_read_one_verified_source_in_bounded_chunks(self):
        self.asset.write_bytes(b"r" * 640_001)
        identity = self.asset.stat()
        original = os.fdopen
        opened = []
        requests = []

        class GuardedRead:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def fileno(self):
                return self.stream.fileno()

            def read(self, size=-1):
                if not 0 < size <= 256 * 1024:
                    raise AssertionError(f"source read({size}) exceeds the 256 KiB chunk limit")
                requests.append(size)
                return self.stream.read(size)

        def open_fd(fd, *args, **kwargs):
            stream = original(fd, *args, **kwargs)
            if os.path.samestat(os.fstat(fd), identity):
                opened.append(fd)
                return GuardedRead(stream)
            return stream

        for cap in (1 << 30, (1 << 30) + 1):
            with self.subTest(cap=cap), patch.object(package, "MAX_BYTES", cap), patch.object(os, "fdopen", open_fd):
                opened.clear()
                requests.clear()
                with patch.object(tempfile, "TemporaryFile", wraps=tempfile.TemporaryFile) as spool:
                    out = self.build(f"bounded-{cap}")
                if cap == 1 << 30:
                    spool.assert_not_called()
                self.assertEqual(len(opened), 1)
                self.assertGreaterEqual(len(requests), 4)
                with zipfile.ZipFile(out / "Example-1.2.3.zip") as archive:
                    self.assertEqual(archive.read("Contents/sample.bin"), self.asset.read_bytes())

    def test_split_writes_match_the_legacy_zip_manifest_and_notes(self):
        fixtures = {"empty.txt": b"", "compressible.bin": b"fit" * 170_000,
                    "nested/café.bin": random.Random(991).randbytes(640_001)}
        for name, data in fixtures.items():
            path = self.content / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)

        expected = self.legacy_artifacts()
        for cap in (2 * 1024 * 1024, 2 << 30):
            with self.subTest(cap=cap), patch.object(package, "MAX_BYTES", cap):
                bounded = self.build(f"split-{cap}")
                self.assertEqual(self.artifacts(bounded), expected)
        manifest = json.loads((bounded / "manifest.json").read_text(encoding="utf-8"))
        with zipfile.ZipFile(bounded / "Example-1.2.3.zip") as archive:
            for name, data in fixtures.items():
                path = "Contents/" + name
                self.assertEqual(archive.read(path), data)
                self.assertEqual(archive.getinfo(path).date_time, (2026, 1, 1, 0, 0, 0))
                self.assertEqual(manifest["files"][path], hashlib.sha256(data).hexdigest())

    def test_lowered_zip64_threshold_keeps_legacy_actual_length_and_headers(self):
        threshold = 4096
        verified_open = package.open_regular
        for size, version in ((3900, 20), (3901, 45), (4097, 45)):
            with self.subTest(size=size):
                data = b"r" * size
                # Model a file growing/shrinking during the read. Discovery and
                # fstat see the other side of the local ZIP64 header boundary.
                self.asset.write_bytes(b"r" * (3901 if size == 3900 else 3900))

                @contextmanager
                def changing_source(path):
                    with verified_open(path) as stream, io.BytesIO(data) as live:
                        with patch.object(stream, "read", live.read):
                            yield stream

                with patch.object(zipfile, "ZIP64_LIMIT", threshold), patch.object(package, "MAX_BYTES", 8192):
                    with patch.object(package, "open_regular", changing_source):
                        actual = self.build(f"near-{size}")
                    self.asset.write_bytes(data)
                    self.assertEqual(self.artifacts(actual), self.legacy_artifacts())
                with zipfile.ZipFile(actual / "Example-1.2.3.zip") as archive:
                    info = archive.getinfo("Contents/sample.bin")
                    self.assertEqual(info.extract_version, version)
                    self.assertEqual(info.file_size, size)
                    self.assertEqual(archive.read(info), b"r" * size)

    def test_late_growth_obeys_remaining_cap_before_reserving_output(self):
        source_open = package.open_regular
        remaining = 2048

        @contextmanager
        def changed_at_open(path):
            path.write_bytes(b"r" * (remaining + 1))
            with source_open(path) as stream:
                yield stream

        for threshold in (zipfile.ZIP64_LIMIT, 1024):
            with self.subTest(threshold=threshold), patch.object(zipfile, "ZIP64_LIMIT", threshold), patch.object(package, "MAX_BYTES", remaining):
                self.asset.write_bytes(b"small")
                with patch.object(package, "open_regular", changed_at_open):
                    with self.assertRaisesRegex(ValueError, "Content grew beyond the package size limit"):
                        self.build("overflow")
                self.assertFalse((self.root / "overflow").exists())
                self.assertEqual(list(self.root.glob(".package-*")), [])
                self.asset.write_bytes(b"r" * remaining)
                self.build(f"retry-exact-{threshold}")

    def test_identity_mismatch_is_refused_before_destination(self):
        source_identity = self.asset.stat()
        original = content_files.os.fstat

        def changed_identity(fd):
            s = original(fd)
            if stat.S_ISREG(s.st_mode) and os.path.samestat(s, source_identity):
                return SimpleNamespace(st_mode=s.st_mode, st_ino=s.st_ino + 1, st_dev=s.st_dev)
            return s

        with patch.object(content_files.os, "fstat", changed_identity):
            with self.assertRaisesRegex(ValueError, "Content changed while opening the file"):
                self.build("identity")
        self.assertFalse((self.root / "identity").exists())
        self.assertEqual(list(self.root.glob(".package-*")), [])
        self.build("identity")


if __name__ == "__main__":
    unittest.main()


class ListingEdits(unittest.TestCase):
    def test_titles_and_required_items_are_checked_before_steam(self):
        import publisher
        self.assertEqual(publisher.listing_title("  Second Nature - Autopilot [B42] "), "Second Nature - Autopilot [B42]")
        for bad in ("", "   ", "a\nb", "x" * 129, "é" * 65):
            with self.subTest(title=bad), self.assertRaises(ValueError):
                publisher.listing_title(bad)
        with patch.object(desktop, "install") as install, self.assertRaisesRegex(ValueError, "both added and removed"):
            desktop.run("108600", item_id="1", require=("5",), unrequire=("5",))
        install.assert_not_called()
        with patch.object(desktop, "install") as install, self.assertRaises(ValueError):
            desktop.run("108600", title="Title")
        install.assert_not_called()

    def test_worker_sends_listing_changes_without_content(self):
        calls = []
        class FakeSteam:
            def __init__(self, library, app_id): calls.append(("init", app_id))
            def upload(self, *args, preview=None): calls.append(("upload",) + args + (preview,))
            def dependency(self, *args): calls.append(("dependency",) + args)
            def close(self): calls.append(("close",))
        with tempfile.TemporaryDirectory() as temporary:
            request = Path(temporary) / "request.json"
            request.write_text(json.dumps({"app_id": "108600", "item_id": "3837554362", "content": None, "notes": "",
                "timeout": 5, "description": None, "title": "Second Nature", "require": ["11"], "unrequire": ["3403870858"]}))
            out = io.StringIO()
            with patch.object(desktop, "Steam", FakeSteam), patch.object(desktop, "install"), contextlib.redirect_stdout(out):
                self.assertEqual(desktop.worker(request, Path(temporary)), 0)
        self.assertEqual(calls[1], ("upload", 108600, 3837554362, None, "", 5, None, "Second Nature", None))
        self.assertEqual(calls[2:4], [("dependency", 3837554362, 3403870858, False, 5), ("dependency", 3837554362, 11, True, 5)],
                         "Removals first, then additions")
        result = json.loads(out.getvalue().strip().removeprefix(desktop.RESULT_PREFIX))
        self.assertEqual((result["ok"], result["uploaded"], result["listing"], result["unrequire"]), (True, False, True, ["3403870858"]))

    def test_listing_command_needs_something_to_change(self):
        result = subprocess.run([sys.executable, str(ROOT / "desktop.py"), "listing", "--app-id", "108600", "--item-id", "1"],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs --title", result.stderr)
