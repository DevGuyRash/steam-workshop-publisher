"""Exercise packaging through its CLI without contacting GitHub or Steam."""

from codecs import BOM_UTF8
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import test_publisher
from package import build as build_package

ROOT = Path(__file__).resolve().parents[1]


class PackageMetadata(unittest.TestCase):
    def run_package(self, content, output, *, env=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "package.py"), str(content), "ExampleMod", "0.1.1",
             "--out", str(output)], capture_output=True, text=True, timeout=10, env=env)

    def test_unicode_output_path_reports_committed_package_on_redirected_stdout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            content = root / "source"
            content.mkdir()
            (content / "fixture.txt").write_bytes(b"payload")
            for encoding in ("cp1252", "utf-8"):
                with self.subTest(encoding=encoding):
                    output = root / f"Mod café (雪) {encoding}"
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "package.py"), str(content), "ExampleMod", "0.1.1",
                         "--out", str(output)], capture_output=True, encoding=encoding, timeout=10,
                        env={**os.environ, "PYTHONIOENCODING": f"{encoding}:strict"})
                    archive = output / "ExampleMod-0.1.1.zip"
                    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["archiveSha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
                    self.assertEqual((output / "release-notes.txt").read_bytes(), b"Release v0.1.1\n")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    shown = str(archive).encode(encoding, "backslashreplace").decode(encoding)
                    self.assertIn(f"Packaged 1 files in {shown}.", result.stdout)

    def test_workshop_root_requires_explicit_contents_without_staging_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            content = root / "Workshop" / "Contents"
            payload = content / "mods/ExampleMod/42/mod.info"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"id=ExampleMod\n")
            metadata = content.parent / "workshop.txt"
            metadata.write_bytes(b"version=1\nid=1234567890\ntitle=Example Mod\n")
            preview = content.parent / "preview.png"
            preview.write_bytes(b"synthetic preview")
            sources = {p: p.read_bytes() for p in (payload, metadata, preview)}

            output = root / "new-parent" / "release"
            result = self.run_package(content.parent, output)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertFalse(result.stdout)
            self.assertIn("Workshop root", result.stderr)
            self.assertIn("Contents subdirectory", result.stderr)
            self.assertFalse(output.parent.exists())
            self.assertEqual({p: p.read_bytes() for p in sources}, sources)

            result = self.run_package(content, output)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with zipfile.ZipFile(output / "ExampleMod-0.1.1.zip") as archive:
                member = "Contents/mods/ExampleMod/42/mod.info"
                self.assertEqual(archive.namelist(), [member])
                self.assertEqual(archive.read(member), sources[payload])

    def test_package_rejects_workshop_wrapper_recognized_by_offline_preview(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wrapper = root / "Workshop" / "ExampleMod"
            content = wrapper / "Contents"
            member = "mods/ExampleMod/42/mod.info"
            payload = content / member
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"id=ExampleMod\n")
            metadata = wrapper / "workshop.txt"
            metadata.write_bytes(b"version=1\n id = 1234567890\ntitle=Example Mod\nvisibility=public\n")
            sources = {p: p.read_bytes() for p in (payload, metadata)}

            preview = subprocess.run(
                [sys.executable, str(ROOT / "folder.py"), str(wrapper), "--dry-run", "--offline"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
            self.assertIn("existing Workshop item 1234567890", preview.stdout)

            release = root / "release"
            result = self.run_package(content, release)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with zipfile.ZipFile(release / "ExampleMod-0.1.1.zip") as archive:
                self.assertEqual(archive.namelist(), ["Contents/" + member])
                self.assertEqual(archive.read("Contents/" + member), sources[payload])

            rejected = root / "unused-parent" / "release"
            result = self.run_package(wrapper, rejected)
            self.assertEqual({p: p.read_bytes() for p in sources}, sources)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Contents subdirectory", result.stderr)
            self.assertFalse(rejected.parent.exists())

    def test_new_workshop_wrapper_is_not_packaged_as_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wrapper = root / "Workshop"
            content = wrapper / "Contents"
            relative = "mods/ExampleMod/42/mod.info"
            payload = content / relative
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"id=ExampleMod\n")
            metadata = wrapper / "workshop.txt"
            metadata.write_text("version=1\ntitle=Example Mod\ndescription=A sample mod\nvisibility=private\n",
                                encoding="utf-8")
            preview = wrapper / "preview.png"
            preview.write_bytes(bytes.fromhex(
                "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
                "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
            ))
            originals = {path: path.read_bytes() for path in (payload, metadata, preview)}

            preview_result = subprocess.run(
                [sys.executable, str(ROOT / "folder.py"), str(wrapper), "--create", "--dry-run", "--offline", "--backend", "desktop"],
                env={**os.environ, "TMPDIR": str(root), "TEMP": str(root), "TMP": str(root)},
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(preview_result.returncode, 0, preview_result.stdout + preview_result.stderr)
            self.assertIn('new Workshop item "Example Mod"', preview_result.stdout)

            output = root / "unused-parent" / "release"
            refused = self.run_package(wrapper, output)
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertEqual(refused.stdout, "")
            self.assertIn("Contents subdirectory", refused.stderr)
            self.assertFalse(output.parent.exists())
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

            correct = self.run_package(content, output)
            self.assertEqual(correct.returncode, 0, correct.stdout + correct.stderr)
            with zipfile.ZipFile(output / "ExampleMod-0.1.1.zip") as archive:
                self.assertEqual(archive.namelist(), ["Contents/" + relative])
                self.assertEqual(archive.read("Contents/" + relative), originals[payload])

            # A same-named ordinary note and a real preview are not a listing.
            metadata.write_text("Notes about the workshop.", encoding="utf-8")
            generic = root / "generic"
            lookalike = self.run_package(wrapper, generic)
            self.assertEqual(lookalike.returncode, 0, lookalike.stdout + lookalike.stderr)

    def test_workshop_root_with_bom_prefixed_id_is_not_packaged_as_plain_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wrapper = root / "Workshop"
            content = wrapper / "Contents"
            content.mkdir(parents=True)
            (content / "fixture.txt").write_bytes(b"Fixture payload")
            metadata = wrapper / "workshop.txt"
            before = BOM_UTF8 + b"id=1234567890\r\nversion=1\r\ntitle=Example Mod\r\n"
            metadata.write_bytes(before)

            output = root / "unused-parent" / "release"
            result = self.run_package(wrapper, output)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Contents subdirectory", result.stderr)
            self.assertFalse(output.parent.exists())
            self.assertEqual(metadata.read_bytes(), before)

            result = self.run_package(content, output)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with zipfile.ZipFile(output / "ExampleMod-0.1.1.zip") as archive:
                self.assertEqual(archive.namelist(), ["Contents/fixture.txt"])
                self.assertEqual(archive.read("Contents/fixture.txt"), b"Fixture payload")

    def test_workshop_lookalikes_keep_their_generic_payload(self):
        valid = b"version=1\nid=1234567890\n"
        cases = (
            ("Contents/data.txt", None, b""),
            ("data.txt", "workshop.txt", valid),
            ("Contents", "workshop.txt", valid),
            ("Contents/data.txt", "workshop.txt", b"An ordinary note about the workshop."),
            ("Contents/data.txt", "workshop.txt", b"version=1\nid=0\n"),
            ("Contents/data.txt", "workshop.txt", b"id=1\nid=2\n"),
            ("Contents/data.txt", "workshop.txt", BOM_UTF8 + b"id=1\nid=2\n"),
            ("Contents/data.txt", "workshop.txt", b"id=1\n\tid = 2\n"),
            ("Contents/data.txt", "workshop.txt", valid + b"\xff"),
            ("Contents/data.txt", "workshop.txt", valid + b"x" * 65_536),
            ("contents/data.txt", "workshop.txt", valid),
            ("Contents/data.txt", "Workshop.txt", valid),
            ("nested/Contents/data.txt", "nested/workshop.txt", valid),
        )
        for relative, metadata, body in cases:
            with self.subTest(relative=relative, metadata=metadata, size=len(body)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                content = root / "content"
                payloads = {relative: b"original generic payload"}
                if metadata:
                    payloads[metadata] = body
                for name, data in payloads.items():
                    path = content / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                output = root / "release"
                result = self.run_package(content, output)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                with zipfile.ZipFile(output / "ExampleMod-0.1.1.zip") as archive:
                    self.assertEqual({name: archive.read(name) for name in archive.namelist()},
                                     {"Contents/" + name: data for name, data in payloads.items()})

    def test_wrapper_does_not_displace_existing_content_or_output_rejections(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wrapper = root / "Workshop"
            content = wrapper / "Contents"
            content.mkdir(parents=True)
            (content / "mod.txt").write_bytes(b"original")
            (wrapper / "workshop.txt").write_bytes(b"id=1234567890\n")
            inside = wrapper / "release"
            result = self.run_package(wrapper, inside)
            self.assertEqual(result.returncode, 1)
            self.assertIn("outside the content directory", result.stderr)
            self.assertFalse(inside.exists())

            outside = root / "old-release"
            outside.mkdir()
            prior = outside / "existing.bin"
            prior.write_bytes(b"leave me alone")
            result = self.run_package(wrapper, outside)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Output already exists", result.stderr)
            self.assertEqual(list(outside.iterdir()), [prior])
            self.assertEqual(prior.read_bytes(), b"leave me alone")

            invalid = content / ".env"
            invalid.write_bytes(b"not a release input")
            refused = root / "refused"
            result = self.run_package(wrapper, refused)
            self.assertEqual(result.returncode, 1)
            self.assertIn("version-control metadata and environment files", result.stderr)
            self.assertFalse(refused.exists())

    def test_rejects_vcs_metadata_at_every_depth_before_creating_output(self):
        for metadata in (".git", ".hg", ".svn"):
            for prefix in (Path(), Path("mods/example")):
                for kind in ("directory", "empty-directory", "file"):
                    with self.subTest(metadata=metadata, prefix=prefix, kind=kind), tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        content = root / "content"
                        metadata_path = content / prefix / metadata
                        metadata_path.parent.mkdir(parents=True)
                        (content / "ordinary.txt").write_text("valid mod content")
                        if kind != "file":
                            metadata_path.mkdir()
                            if kind == "directory":
                                (metadata_path / "history").write_text("private fixture, not for release")
                        else:
                            metadata_path.write_text("private metadata pointer fixture")
                        output = root / "release"
                        result = self.run_package(content, output)
                        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn("Select the content folder", result.stderr)
                        self.assertFalse(output.exists(), "rejected content produced release assets")
                        self.assertEqual((content / "ordinary.txt").read_text(), "valid mod content")
                        if kind == "file":
                            self.assertEqual(metadata_path.read_text(), "private metadata pointer fixture")
                        elif kind == "directory":
                            self.assertEqual((metadata_path / "history").read_text(), "private fixture, not for release")
                        else:
                            self.assertEqual(list(metadata_path.iterdir()), [])

    def test_pack_rejects_unicode_path_aliases(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        pairs = (
            ("Caf\u00e9.txt", "Cafe\u0301.txt"),
            ("Caf\u00e9/menu.txt", "Cafe\u0301/help.txt"),
            ("\u03b1\u0345\u0301.txt", "\u03b1\u0301\u0345.txt"),
        )
        for index, names in enumerate(pairs):
            with self.subTest(names=names):
                content = root / f"source-{index}"
                for name in names:
                    path = content / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(name.encode("utf-8"))
                files = {p.relative_to(content).as_posix() for p in content.rglob("*") if p.is_file()}
                if not set(names) <= files:
                    self.skipTest("source filesystem cannot represent both original spellings")
                output = root / f"release-{index}"
                with self.assertRaisesRegex(ValueError, "collide"):
                    build_package(content, "ExampleMod", "0.1.1", output, "Test update")
                self.assertFalse(output.exists())

    def test_normal_package_and_similar_names_pass_release_validation(self):
        fixture = test_publisher.PublisherCLI()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        content = fixture.root / "content"
        payloads = {
            "mods/ExampleMod/42/mod.info": b"id=ExampleMod\nmodversion=0.1.1\n",
            "locale/Cafe\u0301/1.txt": b"one",
            "locale/Cafe\u0301/\u2460.txt": b"circled one",
            ".gitignore": b"temporary files\n",
            ".hgignore": b"syntax: glob\n",
            "nested/.svn-notes.txt": b"ordinary documentation\n",
        }
        for name, data in payloads.items():
            path = content / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        output = fixture.root / "release"
        result = self.run_package(content, output)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        archive = output / "ExampleMod-0.1.1.zip"
        manifest = json.loads((output / "manifest.json").read_text())
        expected = {"Contents/" + name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
        self.assertEqual(manifest["files"], expected)
        self.assertEqual(manifest["archiveSha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
        with zipfile.ZipFile(archive) as package:
            self.assertEqual(set(package.namelist()), set(expected))
            for name, data in payloads.items():
                self.assertEqual(package.read("Contents/" + name), data)
        for asset in output.iterdir():
            shutil.copyfile(asset, fixture.assets / asset.name)
        fixture.prepare()
        for name, data in payloads.items():
            self.assertEqual((fixture.stage / "Contents" / name).read_bytes(), data)

    def test_package_and_prepare_agree_on_zip_and_raw_size_boundaries(self):
        fixture = test_publisher.PublisherCLI()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        content = fixture.root / "content"
        content.mkdir()
        asset = content / "texture.bin"
        raw_limit = 8192
        incompressible = random.Random(7942).randbytes(raw_limit)
        asset.write_bytes(incompressible)
        existing = fixture.root / "existing-release"
        fixture.env["WORKSHOP_MAX_BYTES"] = str(raw_limit * 2)
        result = self.run_package(content, existing, env=fixture.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        existing_files = {path.name: path.read_bytes() for path in existing.iterdir()}
        archive_name = "ExampleMod-0.1.1.zip"
        archive_size = len(existing_files[archive_name])
        self.assertGreater(archive_size, raw_limit, "the ZIP overhead must cross the configured cap")

        fixture.env["WORKSHOP_MAX_BYTES"] = str(raw_limit)
        rejected = fixture.root / "rejected"
        result = self.run_package(content, rejected, env=fixture.env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"Generated ZIP is {archive_size} bytes, above WORKSHOP_MAX_BYTES={raw_limit}", result.stderr)
        self.assertIn("both packaging and release validation", result.stderr)
        self.assertFalse(rejected.exists())
        self.assertEqual(list(fixture.root.glob(".package-*")), [])
        result = self.run_package(content, existing, env=fixture.env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Output already exists", result.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in existing.iterdir()}, existing_files)

        for path in existing.iterdir():
            shutil.copyfile(path, fixture.assets / path.name)
        self.assertIn("Release assets exceed the supported size", fixture.prepare(success=False))
        self.assertFalse(fixture.stage.exists())

        for label, payload, limit in (("archive-exact", incompressible, archive_size),
                                       ("raw-exact", b"c" * raw_limit, raw_limit)):
            with self.subTest(label=label):
                asset.write_bytes(payload)
                fixture.env["WORKSHOP_MAX_BYTES"] = str(limit)
                output = fixture.root / f"release-{label}"
                result = self.run_package(content, output, env=fixture.env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if label == "archive-exact":
                    self.assertEqual((output / archive_name).read_bytes(), existing_files[archive_name])
                for item in output.iterdir():
                    shutil.copyfile(item, fixture.assets / item.name)
                fixture.stage = fixture.root / f"stage-{label}"
                fixture.prepare()
                self.assertEqual((fixture.stage / "Contents" / asset.name).read_bytes(), payload)

        asset.write_bytes(b"c" * (raw_limit + 1))
        fixture.env["WORKSHOP_MAX_BYTES"] = str(raw_limit)
        result = self.run_package(content, rejected, env=fixture.env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Content is empty or exceeds the package size limit", result.stderr)
        self.assertFalse(rejected.exists())

    def test_package_checks_the_actual_manifest_byte_limit_before_reserving_output(self):
        fixture = test_publisher.PublisherCLI()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.env["WORKSHOP_MAX_BYTES"] = str(16 * 1024 * 1024)
        content = fixture.root / "content"
        folder = Path("mods/ExampleMod/42/media/textures/furniture")
        stems = [f"painted_panel_slot_{i:05d}_weathered_trimming_normal" for i in range(8_000)]
        limit = 2 * 1024 * 1024
        digest = "0" * 64
        ids = {"id": "ExampleMod", "version": "0.1.1", "archiveSha256": digest, "notesSha256": digest}
        minimum = {**ids, "files": dict.fromkeys(
            [f"Contents/{folder.as_posix()}/panels/{stem}.png" for stem in stems], digest)}
        size = len((json.dumps(minimum, indent=2) + "\n").replace("\n", os.linesep))
        common, extra = divmod(limit - size, len(stems))
        parent = content / folder / ("panels" + "x" * common)
        parent.mkdir(parents=True)
        for i, stem in enumerate(stems):
            suffix = "x" if i < extra else ""
            (parent / f"{stem}{suffix}.png").write_bytes(b"texture fixture")

        exact = fixture.root / "exact"
        result = self.run_package(content, exact, env=fixture.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((exact / "manifest.json").stat().st_size, limit)
        exact_assets = {asset.name: asset.read_bytes() for asset in exact.iterdir()}
        self.assertLess(len(exact_assets["ExampleMod-0.1.1.zip"]), int(fixture.env["WORKSHOP_MAX_BYTES"]))
        for name, data in exact_assets.items():
            (fixture.assets / name).write_bytes(data)
        fixture.prepare()
        self.assertEqual((fixture.stage / "manifest.json").read_bytes(), exact_assets["manifest.json"])

        path = parent / (stems[-1] + ".png")
        longer = path.with_name(path.stem + "x.png")
        path.rename(longer)
        rejected = fixture.root / "new-parent" / "rejected"
        result = self.run_package(content, rejected, env=fixture.env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(result.stdout)
        self.assertIn(f"Generated manifest.json is {limit + 1} bytes", result.stderr)
        self.assertIn(f"{limit}-byte release validation limit", result.stderr)
        self.assertIn("fewer files or shorter relative paths", result.stderr)
        self.assertFalse(rejected.exists())
        self.assertEqual(list(rejected.parent.glob(".package-*")), [])
        self.assertEqual(longer.read_bytes(), b"texture fixture")

        result = self.run_package(content, exact, env=fixture.env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Output already exists", result.stderr)
        self.assertEqual({asset.name: asset.read_bytes() for asset in exact.iterdir()}, exact_assets)

        (fixture.assets / "manifest.json").write_bytes(exact_assets["manifest.json"] + b" ")
        fixture.stage = fixture.root / "stage-over-manifest-limit"
        self.assertIn("Release assets exceed the supported size", fixture.prepare(success=False))
        self.assertFalse(fixture.stage.exists())


if __name__ == "__main__":
    unittest.main()
