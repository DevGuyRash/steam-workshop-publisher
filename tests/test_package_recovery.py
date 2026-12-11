"""Failure injection for local packaging; no publication or network access."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import package


class PackageRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.content = self.root / 'content'
        self.content.mkdir()
        (self.content / 'mod.txt').write_text('original')
        self.output = self.root / 'nested' / 'release'

    def build(self):
        package.build(self.content, 'Example', '1.2.3', self.output, 'notes')

    def assert_retry(self):
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.output.parent.glob('.package-*')), [])
        self.assertEqual((self.content / 'mod.txt').read_text(), 'original')
        self.build()
        self.assertEqual({p.name for p in self.output.iterdir()},
                         {'Example-1.2.3.zip', 'manifest.json', 'release-notes.txt'})

    def test_read_and_archive_failures_are_retryable(self):
        stock = 1 << 30
        cases = ((stock, 'package.open_regular'), (stock, 'package.zipfile.ZipFile.open'),
                 (stock + 1, 'package.open_regular'), (stock + 1, 'package.zipfile.ZipFile.open'),
                 (stock + 1, 'package.tempfile.TemporaryFile'))
        for cap, target in cases:
            with self.subTest(cap=cap, target=target), patch.object(package, 'MAX_BYTES', cap):
                with patch(target, side_effect=OSError('injected')):
                    with self.assertRaisesRegex(OSError, 'injected'):
                        self.build()
                self.assert_retry()
                for p in self.output.iterdir():
                    p.unlink()
                self.output.rmdir()

    def test_spool_io_failures_release_the_handle_and_are_retryable(self):
        for method in ('write', 'read'):
            with self.subTest(method=method), patch.object(package, 'MAX_BYTES', (1 << 30) + 1):
                spool = io.BytesIO()
                original = getattr(spool, method)

                def fail(*args):
                    result = original(*args)
                    # Fail after staging bytes or after replaying the first chunk.
                    if method == 'write' or not result:
                        raise OSError('injected spool failure')
                    return result

                with patch.object(package.tempfile, 'TemporaryFile', return_value=spool), patch.object(spool, method, fail):
                    with self.assertRaisesRegex(OSError, 'injected spool failure'):
                        self.build()
                self.assertTrue(spool.closed)
                self.assert_retry()
                for p in self.output.iterdir():
                    p.unlink()
                self.output.rmdir()

    def test_archive_digest_uses_bounded_reads_and_matches_output_bytes(self):
        original = Path.open
        reads = []

        class BoundedArchive(io.BufferedReader):
            def check(self, size):
                if not 0 <= size <= 1024 * 1024:
                    raise AssertionError("unbounded read of the staged ZIP")
                reads.append(size)

            def read(self, size=-1):
                self.check(size)
                return super().read(size)

            def readinto(self, buffer):
                self.check(len(buffer))
                return super().readinto(buffer)

        def open_file(path, mode="r", *args, **kwargs):
            if mode == "rb" and path.suffix == ".zip" and path.parent.name.startswith(".package-"):
                return BoundedArchive(original(path, mode, buffering=0))
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            self.build()
        self.assertTrue(reads)
        archive = self.output / "Example-1.2.3.zip"
        manifest = json.loads((self.output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["archiveSha256"], hashlib.sha256(archive.read_bytes()).hexdigest())

    def test_staged_archive_open_failure_leaves_no_output_and_allows_retry(self):
        original = Path.open

        def open_file(path, mode="r", *args, **kwargs):
            if mode == "rb" and path.suffix == ".zip" and path.parent.name.startswith(".package-"):
                raise OSError("injected staged ZIP read failure")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            with self.assertRaisesRegex(OSError, "injected staged ZIP read failure"):
                self.build()
        self.assert_retry()

    def test_metadata_failures_are_retryable(self):
        for filename, method in (('manifest.json', 'write_text'), ('release-notes.txt', 'write_bytes')):
            with self.subTest(filename=filename):
                original = getattr(Path, method)
                def write(path, *args, **kwargs):
                    if path.name == filename:
                        raise OSError('injected')
                    return original(path, *args, **kwargs)
                with patch.object(Path, method, write):
                    with self.assertRaisesRegex(OSError, 'injected'):
                        self.build()
                self.assert_retry()
                for p in self.output.iterdir():
                    p.unlink()
                self.output.rmdir()

    def test_existing_destination_is_untouched(self):
        self.output.mkdir(parents=True)
        (self.output / 'foreign').write_text('keep')
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual((self.output / 'foreign').read_text(), 'keep')

    def test_concurrent_empty_destination_is_not_replaced(self):
        original = Path.mkdir
        identity = []
        def mkdir(path, *args, **kwargs):
            if path == self.output:
                original(path)
                identity.append(path.stat().st_ino)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'mkdir', mkdir):
            with self.assertRaises(FileExistsError):
                self.build()
        self.assertEqual(self.output.stat().st_ino, identity[0])
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(list(self.output.parent.glob('.package-*')), [])

    def test_second_commit_open_failure_is_retryable(self):
        original = Path.open
        calls = []
        def open_file(dest, mode="r", *args, **kwargs):
            if mode != "xb":
                return original(dest, mode, *args, **kwargs)
            calls.append(dest)
            if len(calls) == 2:
                raise OSError('injected')
            return original(dest, mode, *args, **kwargs)
        with patch.object(Path, 'open', open_file):
            with self.assertRaisesRegex(OSError, 'injected'):
                self.build()
        self.assert_retry()

    def test_foreign_replacement_is_preserved_during_rollback(self):
        original = Path.open
        calls = []
        def open_file(dest, mode="r", *args, **kwargs):
            if mode != "xb":
                return original(dest, mode, *args, **kwargs)
            calls.append(dest)
            if len(calls) == 2:
                first = calls[0]
                first.rename(first.with_suffix('.saved'))
                first.write_text('foreign replacement')
                raise OSError('injected')
            return original(dest, mode, *args, **kwargs)
        with patch.object(Path, 'open', open_file):
            with self.assertRaisesRegex(OSError, 'injected'):
                self.build()
        self.assertEqual(calls[0].read_text(), 'foreign replacement')
        self.assertEqual(list(self.output.parent.glob('.package-*')), [])

    def test_partial_copy_failure_is_retryable(self):
        for error in (OSError, KeyboardInterrupt):
            with self.subTest(error=error):
                def fail(source, target):
                    target.write(b'partial')
                    raise error('injected')
                with patch.object(package.shutil, 'copyfileobj', fail):
                    with self.assertRaisesRegex(error, 'injected'):
                        self.build()
                self.assert_retry()
                for p in self.output.iterdir():
                    p.unlink()
                self.output.rmdir()

    def test_replaced_output_directory_is_not_cleaned(self):
        original = Path.open
        calls = []
        def open_file(dest, mode='r', *args, **kwargs):
            if mode == 'xb':
                calls.append(dest)
                if len(calls) == 2:
                    self.output.rename(self.output.with_name('displaced'))
                    self.output.mkdir()
                    (self.output / 'foreign').write_text('keep')
                    raise OSError('injected')
            return original(dest, mode, *args, **kwargs)
        with patch.object(Path, 'open', open_file):
            with self.assertRaisesRegex(OSError, 'injected'):
                self.build()
        self.assertEqual((self.output / 'foreign').read_text(), 'keep')
        self.assertEqual(list(self.output.parent.glob('.package-*')), [])
