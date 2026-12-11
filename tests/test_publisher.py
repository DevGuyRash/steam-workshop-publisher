import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from publisher import checked_stage, prepare as prepare_release

ROOT = Path(__file__).resolve().parents[1]
MEMBER = "Contents/mods/ExampleMod/42/mod.info"


class PublisherCLI(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="publisher-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
root = pathlib.Path(os.environ["FIXTURES"])
if sys.argv[1] == "api" and '/contents/workshop-publisher.json' in sys.argv[2]:
    print((root / "configuration.json").read_text())
elif os.environ.get("EXPECT_CONFIG_ONLY"):
    (root / "unexpected-release-lookup").touch()
    sys.exit(1)
elif sys.argv[1] == "api":
    print((root / "latest.json").read_text())
else:
    out = pathlib.Path(sys.argv[sys.argv.index("--dir")+1])
    for source in root.glob("assets/*"):
        shutil.copyfile(source, out / source.name)
''')
        gh.chmod(0o700)
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                    "FIXTURES": str(self.root)}
        self.configuration()
        self.latest()
        self.package()
        self.stage = self.root / "stage"

    def configuration(self, **overrides):
        values = {"mod_id": "ExampleMod", "item_id": "1234567890",
                  "archive": "ExampleMod-{version}.zip", "app_id": "108600"}
        values.update(overrides)
        (self.root / "configuration.json").write_text(json.dumps(values))

    def latest(self, tag="v0.1.1", prerelease=False):
        (self.root / "latest.json").write_text(json.dumps({"tag_name": tag, "draft": False,
            "prerelease": prerelease, "published_at": "2026-11-10T12:00:00Z"}))

    def package(self, entries=None, files=None, *, compression=None):
        entries = entries or [(MEMBER, b"id=ExampleMod\nmodversion=0.1.1\n", stat.S_IFREG | 0o644)]
        archive = self.assets / "ExampleMod-0.1.1.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for name, data, mode in entries:
                entry = zipfile.ZipInfo(name)
                entry.external_attr = mode << 16
                output.writestr(entry, data, compress_type=compression)
        files = files if files is not None else {name: hashlib.sha256(data).hexdigest() for name, data, _ in entries}
        (self.assets / "manifest.json").write_text(json.dumps({"id": "ExampleMod", "version": "0.1.1",
            "archiveSha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "files": files}))
        (self.assets / "release-notes.txt").write_text('Read "books".\nPath C:\\books\n')

    def run_cli(self, *args, success=True, cwd=None):
        result = subprocess.run([sys.executable, str(ROOT / "publisher.py"), *args],
            cwd=cwd, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def prepare(self, *extra, success=True):
        return self.run_cli("prepare", "--source", "exampleowner/examplemod", "--tag", "v0.1.1", "--out", str(self.stage),
                            *extra, success=success)

    def steam(self, message="Success. Published item 1234567890.", exit_code=0, *, rewrite_vdf=False):
        steam = self.root / "steamcmd"
        steam.mkdir(exist_ok=True)
        launcher = steam / "steamcmd.sh"
        launcher.write_text(f'''#!/usr/bin/env python3
import json, os, pathlib, sys
vdf = pathlib.Path(sys.argv[sys.argv.index("+workshop_build_item") + 1])
build = vdf.read_bytes()
pathlib.Path(os.environ["FIXTURES"], "steam-call.json").write_text(json.dumps({{
    "args": sys.argv[1:], "stdin_eof": sys.stdin.read() == "", "home": os.environ["HOME"],
    "secret_present": any(key in os.environ for key in ["GH_TOKEN", "SOURCE_RELEASES_TOKEN", "STEAM_SESSION_KEY"]),
    "build": build.decode("utf-8"),
    "temp_dirs": [os.environ.get(key) for key in ("TMPDIR", "TEMP", "TMP")]
}}))
if {rewrite_vdf!r}:
    vdf.write_bytes(build + b"\\n")
print({message!r})
sys.exit({exit_code})
''')
        launcher.chmod(0o700)
        return steam

    def upload(self, steam, success=True):
        return self.run_cli("upload", "--stage", str(self.stage), "--backend", "steamcmd", "--steamcmd-dir", str(steam),
                            "--username", "test_account", success=success)

    def test_prepare_stages_exact_release_content_and_content_only_vdf(self):
        self.prepare()
        self.assertEqual((self.stage / MEMBER).read_bytes(), b"id=ExampleMod\nmodversion=0.1.1\n")
        vdf = (self.stage / "upload.vdf").read_text()
        self.assertIn('"appid" "108600"', vdf)
        self.assertIn('"publishedfileid" "1234567890"', vdf)
        self.assertIn('"changenote" "Read \\"books\\".\\nPath C:\\\\books\\n"', vdf)
        for field in ["visibility", "title", "description", "tags", "previewfile"]:
            self.assertNotIn('"' + field + '"', vdf)
        self.assertEqual({p.relative_to(self.stage).as_posix() for p in self.stage.rglob('*') if p.is_file()},
            {MEMBER, "manifest.json", "stage.json", "release-notes.txt", "upload.vdf"})

    def test_partial_release_download_names_all_missing_assets_for_the_operator(self):
        self.configuration(archive="Build-{version}.zip")
        archive = "Build-0.1.1.zip"
        (self.assets / "ExampleMod-0.1.1.zip").rename(self.assets / archive)
        originals = {p.name: p.read_bytes() for p in self.assets.iterdir()}
        temporary = self.root / "validation-tmp"
        temporary.mkdir()
        env = {**self.env, "HOME": str(self.root), "USERPROFILE": str(self.root),
               "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
        for missing in (("release-notes.txt",), (archive, "manifest.json"), ()):
            with self.subTest(missing=missing):
                for name, data in originals.items():
                    if name in missing:
                        (self.assets / name).unlink(missing_ok=True)
                    else:
                        (self.assets / name).write_bytes(data)
                result = subprocess.run([sys.executable, str(ROOT / "local.py"), "exampleowner/examplemod", "v0.1.1"],
                                        env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(list(temporary.iterdir()), [])
                if missing:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertFalse(result.stdout)
                    self.assertIn(f"exampleowner/examplemod v0.1.1: {', '.join(missing)}.", result.stderr)
                    self.assertIn("Attach the listed files", result.stderr)
                    self.assertNotIn(str(temporary), result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("Prepared exampleowner/examplemod v0.1.1", result.stdout)

    def test_mixed_release_notes_cannot_stage_even_with_a_pin_for_the_swapped_asset(self):
        manifest_path = self.assets / "manifest.json"
        notes_path = self.assets / "release-notes.txt"
        manifest = json.loads(manifest_path.read_bytes())
        current, stale = b"Release v0.1.1\r\n", b"Release v0.1.0\r\n"
        current_hash, stale_hash = (hashlib.sha256(data).hexdigest() for data in (current, stale))
        manifest["notesSha256"] = current_hash
        raw_manifest = json.dumps(manifest).encode()
        manifest_path.write_bytes(raw_manifest)
        notes_path.write_bytes(stale)
        for extra in ((), ("--notes-sha256", stale_hash)):
            with self.subTest(extra=extra):
                self.assertIn("release-notes.txt does not match notesSha256", self.prepare(*extra, success=False))
                self.assertFalse(self.stage.exists())
                self.assertEqual(list(self.root.glob(".workshop-stage-*")), [])
        self.assertEqual(manifest_path.read_bytes(), raw_manifest)
        self.assertEqual(notes_path.read_bytes(), stale)
        notes_path.write_bytes(current)
        self.assertIn("differ from the passing source build", self.prepare("--notes-sha256", stale_hash, success=False))
        self.assertFalse(self.stage.exists())
        self.prepare("--notes-sha256", current_hash)
        self.assertEqual((self.stage / "release-notes.txt").read_bytes(), current)
        self.assertIn('"changenote" "Release v0.1.1\\n"', (self.stage / "upload.vdf").read_text())

        # A separately invoked upload must also recheck the binding before using the stage.
        manifest["notesSha256"] = stale_hash
        (self.stage / "manifest.json").write_text(json.dumps(manifest))
        with patch.dict(os.environ, self.env), self.assertRaisesRegex(ValueError, "does not match notesSha256"):
            checked_stage(self.stage)

    def test_only_absent_notes_binding_is_legacy(self):
        path = self.assets / "manifest.json"
        legacy = json.loads(path.read_bytes())
        self.assertNotIn("notesSha256", legacy)
        for invalid in (None, "", 0, "A" * 64):
            with self.subTest(invalid=invalid):
                path.write_text(json.dumps({**legacy, "notesSha256": invalid}))
                self.assertIn("release-notes.txt does not match notesSha256", self.prepare(success=False))
                self.assertFalse(self.stage.exists())
        path.write_text(json.dumps(legacy))
        self.prepare()
        self.assertEqual((self.stage / "release-notes.txt").read_bytes(), (self.assets / "release-notes.txt").read_bytes())

    def test_prepare_rejects_duplicate_manifest_keys_without_leaving_a_stage(self):
        path = self.assets / "manifest.json"
        original = path.read_text(encoding="utf-8")
        file_digest = json.loads(original)["files"][MEMBER]
        stale_digest = hashlib.sha256(b"an older fixture").hexdigest()
        for label, key, repeated in (
            ("archive-conflict", "archiveSha256", stale_digest),
            ("member-conflict", MEMBER, stale_digest),
            ("member-repeat", MEMBER, file_digest),
        ):
            with self.subTest(label=label):
                self.stage = self.root / label
                field = json.dumps(key) + ":"
                self.assertEqual(original.count(field), 1)
                repeated_field = f"{field} {json.dumps(repeated)}, {field}"
                ambiguous = original.replace(field, repeated_field, 1)
                path.write_text(ambiguous, encoding="utf-8")
                self.assertIn("manifest.json must not contain duplicate JSON keys", self.prepare(success=False))
                self.assertFalse(self.stage.exists())
                self.assertEqual(list(self.root.glob(".workshop-stage-*")), [])
                self.assertEqual(path.read_text(encoding="utf-8"), ambiguous)

        # The ordinary legacy manifest and its unmodified assets still work.
        self.stage = self.root / "stage"
        path.write_text(original, encoding="utf-8")
        self.prepare()
        self.assertEqual((self.stage / MEMBER).read_bytes(), b"id=ExampleMod\nmodversion=0.1.1\n")

    def test_checked_stage_rejects_duplicate_manifest_keys(self):
        self.prepare()
        path = self.stage / "manifest.json"
        original = path.read_text(encoding="utf-8")
        path.write_text('{"files": {}, ' + original[1:], encoding="utf-8")
        with patch.dict(os.environ, self.env), self.assertRaisesRegex(
                ValueError, "manifest.json must not contain duplicate JSON keys"):
            checked_stage(self.stage)
        path.write_text(original, encoding="utf-8")
        with patch.dict(os.environ, self.env):
            mod, tag = checked_stage(self.stage)
        self.assertEqual((mod.mod_id, tag), ("ExampleMod", "v0.1.1"))

    def test_prepare_does_not_read_the_downloaded_zip_all_at_once(self):
        archive = self.assets / "ExampleMod-0.1.1.zip"
        notes = self.assets / "release-notes.txt"
        expected_archive = hashlib.sha256(archive.read_bytes()).hexdigest()
        expected_notes = hashlib.sha256(notes.read_bytes()).hexdigest()
        original = Path.read_bytes

        def reject_whole_archive(path):
            if path.parent.name == "downloads" and path.name == archive.name:
                raise AssertionError("unbounded read of the downloaded ZIP")
            return original(path)

        with patch.dict(os.environ, self.env, clear=True), patch.object(Path, "read_bytes", reject_whole_archive):
            prepare_release("exampleowner/examplemod", "v0.1.1", expected_archive, expected_notes, self.stage)
        metadata = json.loads((self.stage / "stage.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["archive_sha256"], expected_archive)
        self.assertEqual(metadata["notes_sha256"], expected_notes)
        self.assertEqual((self.stage / MEMBER).read_bytes(), b"id=ExampleMod\nmodversion=0.1.1\n")

    def test_prepare_archive_open_failure_cleans_downloads_and_allows_retry(self):
        original = Path.open

        def open_file(path, mode="r", *args, **kwargs):
            if mode == "rb" and path.parent.name == "downloads" and path.name == "ExampleMod-0.1.1.zip":
                raise OSError("injected downloaded ZIP read failure")
            return original(path, mode, *args, **kwargs)

        with patch.dict(os.environ, self.env, clear=True), patch.object(Path, "open", open_file):
            with self.assertRaisesRegex(OSError, "injected downloaded ZIP read failure"):
                prepare_release("exampleowner/examplemod", "v0.1.1", None, None, self.stage)
        self.assertFalse(self.stage.exists())
        self.assertEqual(list(self.root.glob(".workshop-stage-*")), [])
        self.prepare()
        self.assertTrue((self.stage / MEMBER).is_file())

    def test_prepare_streams_compressed_members_through_eof(self):
        files = {MEMBER: b"id=ExampleMod\n",
                 "Contents/mods/ExampleMod/42/media/café.bin": b"y" * (256 * 1024 + 7),
                 "Contents/mods/ExampleMod/42/media/empty.txt": b""}
        self.package([(name, data, stat.S_IFREG | 0o644) for name, data in files.items()],
                     compression=zipfile.ZIP_DEFLATED)
        original = zipfile.ZipExtFile.read
        reads = {}

        def read(member, size=-1):
            if not 0 < size <= 256 * 1024:
                raise AssertionError("unbounded read of an expanded ZIP member")
            data = original(member, size)
            reads.setdefault(member.name, []).append(len(data))
            return data

        with patch.dict(os.environ, self.env, clear=True), patch.object(zipfile.ZipExtFile, "read", read):
            prepare_release("exampleowner/examplemod", "v0.1.1", None, None, self.stage)
        self.assertEqual(set(reads), set(files))
        for name, data in files.items():
            self.assertEqual(reads[name][-1], 0)
            self.assertEqual(sum(reads[name]), len(data))
            self.assertEqual((self.stage / name).read_bytes(), data)
        self.assertGreater(len(reads["Contents/mods/ExampleMod/42/media/café.bin"]), 2)

    def test_prepare_member_io_failure_removes_partial_stage_and_allows_retry(self):
        large = "Contents/mods/ExampleMod/42/media/texture-fixture.bin"
        payload = b"y" * (256 * 1024 + 7)
        self.package([(large, payload, stat.S_IFREG | 0o644)], compression=zipfile.ZIP_DEFLATED)
        read_member, open_path = zipfile.ZipExtFile.read, Path.open

        for failure in ("read", "write"):
            with self.subTest(failure=failure):
                self.stage = self.root / f"stage-{failure}"
                reads = 0
                writes = 0

                def read(member, size=-1):
                    nonlocal reads
                    reads += 1
                    if failure == "read" and reads == 2:
                        raise OSError("injected expanded member read failure")
                    return read_member(member, size)

                class FailingWriter:
                    def __init__(self, file):
                        self.file = file

                    def __enter__(self):
                        self.file.__enter__()
                        return self

                    def __exit__(self, *args):
                        return self.file.__exit__(*args)

                    def write(self, data):
                        nonlocal writes
                        writes += 1
                        if writes == 2:
                            raise OSError("injected expanded member write failure")
                        return self.file.write(data)

                def open_file(path, mode="r", *args, **kwargs):
                    stream = open_path(path, mode, *args, **kwargs)
                    if failure == "write" and mode == "wb" and path.name == "texture-fixture.bin":
                        return FailingWriter(stream)
                    return stream

                with patch.dict(os.environ, self.env, clear=True), patch.object(zipfile.ZipExtFile, "read", read), \
                     patch.object(Path, "open", open_file):
                    with self.assertRaisesRegex(OSError, f"injected expanded member {failure} failure"):
                        prepare_release("exampleowner/examplemod", "v0.1.1", None, None, self.stage)
                self.assertFalse(self.stage.exists())
                self.assertEqual(list(self.root.glob(".workshop-stage-*")), [])
                self.prepare()
                self.assertEqual((self.stage / large).read_bytes(), payload)

    def test_prepare_digest_mismatch_discarding_private_member_writes(self):
        payload = b"x" * (256 * 1024 + 7)
        entries = [(MEMBER, payload, stat.S_IFREG | 0o644)]
        wrong = hashlib.sha256(payload[:-1] + b"y").hexdigest()
        self.package(entries, {MEMBER: wrong}, compression=zipfile.ZIP_DEFLATED)
        self.assertIn("ZIP member differs from its manifest", self.prepare(success=False))
        self.assertFalse(self.stage.exists())
        self.assertEqual(list(self.root.glob(".workshop-stage-*")), [])
        self.package(entries, compression=zipfile.ZIP_DEFLATED)
        self.prepare()
        self.assertEqual((self.stage / MEMBER).read_bytes(), payload)

    def test_conflicting_config_target_is_rejected_before_release_lookup(self):
        config = self.root / "configuration.json"
        original = config.read_text(encoding="utf-8")
        for field, expected, other in (("item_id", "1234567890", "9876543210"),
                                       ("app_id", "108600", "440")):
            with self.subTest(field=field):
                setting = f'"{field}": "{expected}"'
                self.assertIn(setting, original)
                conflicting = original.replace(setting, f'"{field}": "{other}", ' + setting)
                config.write_text(conflicting, encoding="utf-8")
                self.env["EXPECT_CONFIG_ONLY"] = "1"
                output = self.prepare(success=False)
                self.assertIn(f"Conflicting values for {field} in workshop-publisher.json", output)
                self.assertNotIn(other, output)
                self.assertFalse((self.root / "unexpected-release-lookup").exists())
                self.assertFalse(self.stage.exists())

    def test_identical_repeats_do_not_change_the_prepared_target(self):
        config = self.root / "configuration.json"
        original = config.read_text(encoding="utf-8")
        setting = '"item_id": "1234567890", '
        self.assertIn(setting, original)
        config.write_text(original.replace(setting, setting * 2), encoding="utf-8")
        self.prepare()
        vdf = (self.stage / "upload.vdf").read_text()
        self.assertIn('"appid" "108600"', vdf)
        self.assertIn('"publishedfileid" "1234567890"', vdf)

    def test_checked_stage_does_not_read_validated_members_all_at_once(self):
        self.prepare()
        staged_member = self.stage / MEMBER
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.stage.rglob("*") if path.is_file()}
        original = Path.read_bytes

        def reject_whole_content(path):
            if path == staged_member:
                raise AssertionError("unbounded read of a checked stage member")
            return original(path)

        with patch.dict(os.environ, self.env, clear=True), patch.object(Path, "read_bytes", reject_whole_content):
            mod, tag = checked_stage(self.stage)
        self.assertEqual((mod.mod_id, mod.item_id, tag), ("ExampleMod", "1234567890", "v0.1.1"))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in self.stage.rglob("*") if path.is_file()}, before)

    def test_checked_stage_read_error_and_digest_mismatch_do_not_change_the_stage(self):
        self.prepare()
        member = self.stage / MEMBER
        notes = self.stage / "release-notes.txt"
        original = Path.open

        def snapshot():
            return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                    for path in self.stage.rglob("*") if path.is_file()}

        def open_file(path, mode="r", *args, **kwargs):
            if path == member and mode == "rb":
                raise OSError("injected checked content read failure")
            return original(path, mode, *args, **kwargs)

        before = snapshot()
        with patch.dict(os.environ, self.env, clear=True):
            with patch.object(Path, "open", open_file):
                with self.assertRaisesRegex(OSError, "injected checked content read failure"):
                    checked_stage(self.stage)
            self.assertEqual(snapshot(), before)

            member.write_bytes(b"changed member fixture")
            notes.write_bytes(b"changed release notes fixture")
            changed = snapshot()
            with self.assertRaisesRegex(ValueError, "Staging content changed"):
                checked_stage(self.stage)
            self.assertEqual(snapshot(), changed)

            member.write_bytes(before[member][0])
            with self.assertRaisesRegex(ValueError, "Staging change notes changed"):
                checked_stage(self.stage)
            notes.write_bytes(before[notes][0])
            self.assertEqual(checked_stage(self.stage)[1], "v0.1.1")

    def test_checked_stage_rejects_non_object_manifest_before_upload(self):
        self.prepare()
        manifest = self.stage / "manifest.json"
        original = manifest.read_bytes()
        with patch.dict(os.environ, self.env, clear=True):
            expected = checked_stage(self.stage)
            manifest.write_bytes(b"[]")
            with self.assertRaises(ValueError) as error:
                checked_stage(self.stage)
            self.assertIn("manifest.json must contain a JSON object", str(error.exception))
            self.assertEqual(manifest.read_bytes(), b"[]")
            manifest.write_bytes(original)
            self.assertEqual(checked_stage(self.stage), expected)

    def test_latest_stable_release_is_required_before_download_and_upload(self):
        self.latest("v0.1.2")
        self.prepare(success=False)
        self.assertFalse(self.stage.exists())
        self.latest(prerelease=True)
        self.prepare(success=False)
        self.latest()
        self.prepare()
        steam = self.steam()
        self.latest("v0.1.2")
        self.upload(steam, success=False)
        self.assertFalse((self.root / "steam-call.json").exists())

    def test_package_rejects_traversal_symlinks_duplicates_and_unlisted_members(self):
        cases = [
            [("Contents/mods/ExampleMod/../../outside", b"x", stat.S_IFREG | 0o644)],
            [(MEMBER, b"target", stat.S_IFLNK | 0o777)],
            [(MEMBER, b"one", stat.S_IFREG | 0o644), (MEMBER, b"two", stat.S_IFREG | 0o644)],
            [(MEMBER, b"id=ExampleMod\n", stat.S_IFREG | 0o644), ("outside", b"x", stat.S_IFREG | 0o644)],
        ]
        for entries in cases:
            with self.subTest(entries=entries):
                self.package(entries)
                self.prepare(success=False)
                self.assertFalse(self.stage.exists())
                self.assertFalse((self.root / "outside").exists())

    def test_supplied_build_hashes_and_manifest_member_hashes_are_enforced(self):
        self.prepare("--archive-sha256", "0" * 64, success=False)
        self.prepare("--notes-sha256", "0" * 64, success=False)
        manifest = json.loads((self.assets / "manifest.json").read_text())
        manifest["files"][MEMBER] = "0" * 64
        (self.assets / "manifest.json").write_text(json.dumps(manifest))
        self.prepare(success=False)
        self.assertFalse(self.stage.exists())

    def test_upload_uses_noninteractive_existing_item_and_hides_secrets_from_steam(self):
        self.prepare()
        staged_config = self.stage / "upload.vdf"
        original = staged_config.read_bytes()
        self.env.update(GH_TOKEN="github-secret-canary", SOURCE_RELEASES_TOKEN="reader-canary", STEAM_SESSION_KEY="age-canary")
        self.upload(self.steam(rewrite_vdf=True))
        call = json.loads((self.root / "steam-call.json").read_text())
        build = Path(call["args"][-2])
        self.assertEqual(call["args"], ["+@ShutdownOnFailedCommand", "1", "+@NoPromptForPassword", "1",
            "+login", "test_account", "+workshop_build_item", str(build), "+quit"])
        self.assertTrue(call["stdin_eof"])
        self.assertFalse(call["secret_present"])
        self.assertEqual(call["home"], str(self.root / "steamcmd"))
        self.assertEqual(call["build"].encode("utf-8"), original)
        self.assertEqual(staged_config.read_bytes(), original, "SteamCMD can rewrite its input VDF")
        self.assertTrue(build.is_absolute())
        self.assertFalse(build.is_relative_to(self.stage))
        self.assertFalse(build.parent.exists())

    def test_release_description_upload_failure_leaves_checked_stage_reusable(self):
        self.prepare()
        def staged_files():
            return {path.relative_to(self.stage): path.read_bytes() for path in self.stage.rglob("*") if path.is_file()}
        original = staged_files()
        description = self.root / "description.txt"
        description.write_bytes(b"[b]Updated[/b]\r\nSecond line")
        steam = self.steam("ERROR! simulated SteamCMD failure", 1)
        args = ("upload", "--stage", self.stage.name, "--backend", "steamcmd", "--steamcmd-dir", str(steam),
                "--username", "test_account", "--description-file", str(description))
        marker = self.root / "steam-call.json"
        failure = self.run_cli(*args, cwd=self.root, success=False)
        self.assertIn("SteamCMD upload failed", failure)
        with self.subTest("failed attempt"):
            call = json.loads(marker.read_text())
            self.assertEqual(staged_files(), original)
            self.assertFalse(Path(call["args"][-2]).parent.exists())
        marker.unlink()
        self.steam(rewrite_vdf=True)
        output = self.run_cli(*args, cwd=self.root)
        self.assertIn("Published v0.1.1 to existing Workshop item 1234567890", output)
        call = json.loads(marker.read_text())
        self.assertIn('"description" "[b]Updated[/b]\\nSecond line"', call["build"])
        self.assertIn(f'"contentfolder" "{self.stage / "Contents"}"', call["build"])
        self.assertEqual(staged_files(), original)
        self.assertFalse(Path(call["args"][-2]).parent.exists())

    def test_upload_avoids_temp_directories_in_the_checked_stage(self):
        self.prepare()
        external = self.root / "external-temp"
        external.mkdir()
        alias = self.root / "stage-alias"
        alias.symlink_to(self.stage / "Contents", target_is_directory=True)
        description = self.root / "description.txt"
        description.write_text("Replacement description", encoding="utf-8")
        steam = self.steam(rewrite_vdf=True)
        for preferred, fallback, use_description in ((self.stage / "Contents", self.stage, False), (alias, external, True)):
            with self.subTest(use_description=use_description):
                self.env.update(TMPDIR=str(preferred), TEMP=str(self.stage), TMP=str(fallback))
                extra = ("--description-file", str(description)) if use_description else ()
                self.run_cli("upload", "--stage", str(self.stage), "--backend", "steamcmd",
                             "--steamcmd-dir", str(steam), "--username", "test_account", *extra)
                call = json.loads((self.root / "steam-call.json").read_text())
                build = Path(call["args"][-2]).resolve()
                self.assertFalse(build.is_relative_to(self.stage.resolve()))
                self.assertEqual(call["temp_dirs"], [str(build.parent)] * 3)
                self.assertFalse(build.parent.exists())
                if use_description:
                    self.assertEqual(build.parent.parent, external.resolve())

    def test_failed_or_wrong_item_upload_never_prints_steam_output(self):
        self.prepare()
        for message, code in [("ERROR! password-canary", 0), ("Success. Published item 999. password-canary", 0),
                              ("Success. Published item 1234567890. password-canary", 1),
                              ("Success. Published item 1234567890. ERROR! password-canary", 0)]:
            with self.subTest(message=message, code=code):
                output = self.upload(self.steam(message, code), success=False)
                self.assertNotIn("password-canary", output)

    def test_stage_mutation_and_existing_output_fail_before_steam(self):
        self.prepare()
        self.prepare(success=False)
        steam = self.steam()
        (self.stage / MEMBER).write_text("changed")
        self.upload(steam, success=False)
        self.assertFalse((self.root / "steam-call.json").exists())

    def test_other_games_allow_their_own_content_and_configured_application_id(self):
        self.configuration(mod_id="Texture", item_id="1234", archive="Texture-{version}.zip", app_id="440")
        archive = self.assets / "Texture-0.1.1.zip"
        data = b"texture fixture"
        name = "Contents/materials/custom.vmt"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr(name, data)
        (self.assets / "manifest.json").write_text(json.dumps({"id": "Texture", "version": "0.1.1",
            "archiveSha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "files": {name: hashlib.sha256(data).hexdigest()}}))
        result = subprocess.run([sys.executable, str(ROOT / "publisher.py"), "prepare", "--source", "exampleowner/texture",
            "--tag", "v0.1.1", "--out", str(self.stage)], env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.stage / name).read_bytes(), data)
        self.assertIn('"appid" "440"', (self.stage / "upload.vdf").read_text())
        self.assertIn('"publishedfileid" "1234"', (self.stage / "upload.vdf").read_text())

    def test_source_configuration_changes_stop_a_staged_upload(self):
        self.prepare()
        steam = self.steam()
        self.configuration(item_id="9999")
        self.upload(steam, success=False)
        self.assertFalse((self.root / "steam-call.json").exists())

    def test_source_and_configuration_are_validated_before_release_download(self):
        for source in ("../outside", "owner/../outside", "owner/repo?query", "owner/repo;command"):
            with self.subTest(source=source):
                self.run_cli("prepare", "--source", source, "--tag", "v0.1.1", "--out", str(self.stage), success=False)
                self.assertFalse(self.stage.exists())
        self.configuration(source="another-owner/another-repository")
        self.prepare(success=False)
        self.assertFalse(self.stage.exists())


if __name__ == "__main__":
    unittest.main()
