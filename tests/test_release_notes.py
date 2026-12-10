"""Producer/consumer contract journeys; fake GitHub, no Steam uploads."""
import contextlib
import io
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import test_publisher
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import package
import desktop
from unittest.mock import patch
import publisher


class ReleaseNotesContract(unittest.TestCase):
    def test_invalid_notes_fail_before_output_or_parent_creation(self):
        for notes in ('x' * 65537, 'é' * 32769, 'x\x00y', 'x\x1fy', 'x\x7fy'):
            with self.subTest(notes=repr(notes[:8])), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                content = root / 'content'
                content.mkdir()
                (content / 'mod.info').write_text('fixture')
                output = root / 'new-parent' / 'release'
                with self.assertRaises(ValueError):
                    package.build(content, 'ExampleMod', '0.1.1', output, notes)
                self.assertFalse(output.parent.exists())
                self.assertEqual((content / 'mod.info').read_text(), 'fixture')

    def test_valid_artifacts_round_trip_through_actual_prepare_cli(self):
        for notes in ('', 'x' * 65536, 'é' * 32768, 'x' * 65534 + '\r\n',
                      'quoted "note"\\path\r\nnext\rline\tend\n'):
            with self.subTest(size=len(notes.encode('utf-8'))):
                fixture = test_publisher.PublisherCLI()
                fixture.setUp()
                try:
                    content = fixture.root / 'content'
                    content.mkdir()
                    (content / 'mod.info').write_text('fixture')
                    output = fixture.root / 'built'
                    with contextlib.redirect_stdout(io.StringIO()):
                        package.build(content, 'ExampleMod', '0.1.1', output, notes)
                    notes_bytes = notes.encode('utf-8')
                    self.assertEqual((output / 'release-notes.txt').read_bytes(), notes_bytes)
                    manifest = json.loads((output / 'manifest.json').read_text())
                    self.assertEqual(manifest['notesSha256'], hashlib.sha256(notes_bytes).hexdigest())
                    for artifact in output.iterdir():
                        shutil.copyfile(artifact, fixture.assets / artifact.name)
                    fixture.prepare()
                    self.assertEqual((fixture.stage / 'release-notes.txt').read_bytes(), notes.encode('utf-8'))
                    normalized = notes.replace('\r\n', '\n').replace('\r', '\n')
                    self.assertIn(publisher.vdf_string(normalized), (fixture.stage / 'upload.vdf').read_text())
                finally:
                    fixture.doCleanups()

    def test_raw_byte_limit_precedes_newline_normalization(self):
        with self.assertRaises(ValueError):
            publisher.release_notes(b'x' * 65535 + b'\r\n')
        self.assertEqual(publisher.release_notes(b'first\r\nsecond\rthird'), 'first\nsecond\nthird')

    def test_desktop_rejects_invalid_notes_before_runtime_or_helper(self):
        for notes in ("x" * 65537, "é" * 32768 + "x", "x" * 65535 + "\r\n",
                      "bad\0notes", "bad\x1fnotes", "bad\x7fnotes", "\ud800"):
            with self.subTest(prefix=repr(notes[:8])):
                with patch.object(desktop, "install") as install, \
                     patch.object(desktop.subprocess, "Popen") as helper:
                    with self.assertRaises(ValueError):
                        desktop.run("108600", notes=notes)
                install.assert_not_called()
                helper.assert_not_called()

    def test_desktop_accepts_exact_raw_boundary_before_runtime(self):
        for notes in ("x" * 65536, "é" * 32768, "x" * 65534 + "\r\n"):
            with self.subTest(size=len(notes.encode("utf-8"))):
                with patch.object(desktop, "install", side_effect=RuntimeError("runtime sentinel")) as install:
                    with self.assertRaisesRegex(RuntimeError, "runtime sentinel"):
                        desktop.run("108600", notes=notes)
                install.assert_called_once()

    def test_desktop_helper_receives_normalized_notes(self):
        notes = 'quoted "note"\\path\r\nnext\rline\tend'
        def inspect_request(command, **kwargs):
            request = Path(command[command.index("--request") + 1])
            self.assertEqual(json.loads(request.read_text())["notes"],
                             notes.replace("\r\n", "\n").replace("\r", "\n"))
            raise RuntimeError("helper sentinel")
        with patch.object(desktop, "install"), \
             patch.object(desktop.subprocess, "Popen", side_effect=inspect_request) as helper:
            with self.assertRaisesRegex(RuntimeError, "helper sentinel"):
                desktop.run("108600", notes=notes)
        helper.assert_called_once()

    def test_cli_rejects_invalid_notes_without_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = root / 'content'
            content.mkdir()
            (content / 'mod.info').write_text('fixture')
            notes = root / 'notes.txt'
            notes.write_bytes(b'ordinary\0invalid')
            output = root / 'release'
            result = subprocess.run([sys.executable, str(Path(package.__file__)), str(content),
                                     'ExampleMod', '0.1.1', '--notes-file', str(notes), '--out', str(output)],
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('unsupported control', result.stderr)
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()


class DescriptionContract(unittest.TestCase):
    def test_description_limits_and_steamcmd_build_file(self):
        import publisher
        self.assertEqual(publisher.listing_description("a\r\nb\rc".encode()), "a\nb\nc")
        self.assertEqual(len(publisher.listing_description(("é" * 4000).encode())), 4000)
        for bad in (b"x" * 8001, b"", b"  \n", b"bad\x00", "\ud800".encode("utf-8", "surrogatepass")):
            with self.subTest(bad=bad[:8]), self.assertRaises((ValueError, UnicodeDecodeError)):
                publisher.listing_description(bad)
        vdf = publisher.workshop_vdf("108600", "1", Path("/c"), "n", "[b]New[/b]")
        self.assertIn('"description" "[b]New[/b]"', vdf)
        self.assertNotIn("description", publisher.workshop_vdf("108600", "1", Path("/c"), "n"))

    def test_read_description_checks_raw_utf8_bytes_before_normalizing_newlines(self):
        exact = ("é" * 3998 + "\r\nx\n").encode("utf-8")
        self.assertEqual(len(exact), 8000)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "description.txt"
            path.write_bytes(exact)
            self.assertEqual(publisher.read_description(path), "é" * 3998 + "\nx\n")
            self.assertEqual(path.read_bytes(), exact)

            too_long = exact + b"z"
            path.write_bytes(too_long)
            with self.assertRaisesRegex(ValueError, "8000-byte limit"):
                publisher.read_description(path)
            self.assertEqual(path.read_bytes(), too_long)

            path.write_bytes(b"fixture\r\n\xff")
            with self.assertRaises(UnicodeDecodeError):
                publisher.read_description(path)
        self.assertIsNone(publisher.read_description(None))

    def test_read_description_uses_one_bounded_binary_read(self):
        stream = io.BytesIO("Fixture café\r\n".encode("utf-8"))
        with patch.object(Path, "open", return_value=stream), \
             patch.object(stream, "read", wraps=stream.read) as read:
            text = publisher.read_description(Path("fixture-description.txt"))
        self.assertEqual(text, "Fixture café\n")
        read.assert_called_once_with(publisher.MAX_DESCRIPTION_BYTES + 1)
        self.assertTrue(stream.closed)
