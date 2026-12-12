"""Process-level first-publication checks: only the inert desktop below is available."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = b"\xef\xbb\xbfversion=1\r\ntitle=Example\r\ndescription=Example\r\nvisibility=private\r\n"

DESKTOP = r'''
import json
import os
from pathlib import Path
import time

root = Path(os.environ["PROOF_ROOT"])
token = os.environ["PROOF_ID"]
mode = os.environ["PROOF_MODE"]

def wait():
    limit = time.monotonic() + 15
    while not (root / "release").exists():
        if time.monotonic() > limit:
            raise AssertionError("fixture timed out")
        time.sleep(.01)

if mode == "late":
    (root / "validated").touch()
    wait()

def run(app_id, *, content, create=False, item_id=None, creation_receipt=None, **opts):
    assert app_id == "108600" and opts["offline"]
    record = root / (token + ".call")
    with record.open("x", encoding="utf-8") as out:
        json.dump([str(content.parent), create, item_id], out)
    if not create:
        assert item_id and opts["description"] is None and "title" not in opts and "tags" not in opts
        return {"ok": True, "uploaded": True, "item_id":item_id}
    assert creation_receipt == content.parent / "created-item.json"
    assert opts["visibility"] == "private" and opts["preview"].parent == content.parent
    if mode == "hold":
        wait()
    if mode == "lost":
        os._exit(86)  # The process stops after handoff without any local ID.
    with creation_receipt.open("x", encoding="ascii") as marker:
        json.dump({"app_id":app_id, "item_id":token}, marker)
    if mode == "interrupted":
        raise SystemExit(143)  # Creation receipt, not a confirmed upload.
    if mode == "crash":
        os._exit(87)
    if mode == "write-error":
        replace = os.replace
        def fail(src, dest):
            if Path(dest).name == "workshop.txt":
                raise PermissionError("fixture blocked metadata")
            return replace(src, dest)
        os.replace = fail
    return {"ok":True, "uploaded":True, "listing":True, "item_id":token}
'''


class FirstPublication(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name in ("folder.py", "content_files.py", "publisher.py"):
            shutil.copyfile(ROOT / name, self.root / name)
        (self.root / "session.py").write_text(
            'from pathlib import Path\nLOCAL_ROOT = Path.home() / "private" / "stub"\n', encoding="ascii")
        (self.root / "desktop.py").write_text(DESKTOP, encoding="utf-8")
        self.folder = self.package("New Item")

    def package(self, name):
        folder = self.root / "Workshop" / name
        (folder / "Contents").mkdir(parents=True)
        (folder / "workshop.txt").write_bytes(ORIGINAL)
        (folder / "preview.png").write_bytes(b"fixture")
        (folder / "Contents" / "sample.txt").write_bytes(b"payload")
        return folder

    def start(self, token, mode="ok", *, folder=None, create=True, dry=False):
        home = str(self.root)
        env = {"HOME": home, "USERPROFILE": home, "TMPDIR": home, "TMP": home, "TEMP": home,
               "PROOF_ROOT": home, "PROOF_ID": token, "PROOF_MODE": mode, "PYTHONUTF8": "1"}
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        args = [sys.executable, "-S", "-B", str(self.root / "folder.py"), str(folder or self.folder),
                "--backend", "desktop", "--offline", "--dry-run" if dry else "--publish"]
        process = subprocess.Popen(args + (["--create"] if create else []), cwd=self.root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   encoding="utf-8")
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
            process.communicate()

    def wait_for(self, name, process):
        limit = time.monotonic() + 10
        while not (self.root / name).exists():
            if process.poll() is not None:
                self.fail(process.communicate())
            self.assertLess(time.monotonic(), limit)
            time.sleep(.01)

    def finish(self, process, code):
        out, err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, code, out + err)
        return out + err

    def calls(self):
        return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in self.root.glob("*.call")}

    def test_overlapping_creates_and_independent_item(self):
        first = self.start("111", "hold")
        self.wait_for("111.call", first)
        # Distinct directories can differ only in case on a case-sensitive volume.
        other = self.package("Other Item" if self.folder.with_name("new item").exists() else "new item")
        alias = self.folder.parent / ".." / "Workshop" / self.folder.name
        if os.name == "posix":
            (self.root / "alias").symlink_to(self.folder.parent, target_is_directory=True)
            alias = self.root / "alias" / self.folder.name
        try:
            refused = self.finish(self.start("222", folder=alias), 1)
            self.assertIn(str(self.folder), refused)
            self.finish(self.start("333", folder=other), 0)
        finally:
            (self.root / "release").touch()
        self.finish(first, 0)
        self.assertEqual(set(self.calls()), {"111", "333"})
        self.assertEqual((self.folder / "workshop.txt").read_bytes(), ORIGINAL.replace(b"title=", b"id=111\r\ntitle="))
        self.assertIn(b"id=333\r\n", (other / "workshop.txt").read_bytes())
        self.finish(self.start("444", create=False), 0)
        self.assertEqual(self.calls()["444"][1:], [False, "111"])
        self.assertFalse(list((self.root / "private/uploads").iterdir()))

    def test_recovery_follows_directory_and_also_blocks_rebuilt_path(self):
        self.finish(self.start("111", "lost"), 86)
        stage = Path(self.calls()["111"][0])
        moved = self.folder.with_name("Renamed")
        old = self.folder.stat()
        self.folder.rename(moved)
        self.package(self.folder.name)
        if old.st_ino and os.path.samestat(old, moved.stat()):
            self.assertIn(str(stage), self.finish(self.start("222", folder=moved), 1))
        self.assertIn(str(stage), self.finish(self.start("333"), 1))
        self.assertEqual(set(self.calls()), {"111"})

    def test_confirmation_does_not_assign_a_replacement_directory(self):
        if not self.folder.stat().st_ino:
            self.skipTest("requires a directory identity")
        first = self.start("111", "hold")
        self.wait_for("111.call", first)
        moved = self.folder.with_name("Moved")
        try:
            self.folder.rename(moved)
            replacement = self.package(self.folder.name)
            self.finish(self.start("222", folder=moved), 1)
            self.finish(self.start("333", folder=replacement), 1)
        finally:
            (self.root / "release").touch()
        out = self.finish(first, 1)
        self.assertIn("Created Workshop item 111 and published its content", out)
        self.assertIn("Did not write id=111", out)
        self.assertIn("confirmed item 111", self.finish(self.start("444", folder=moved), 1))
        for package in (moved, replacement):
            self.assertEqual((package / "workshop.txt").read_bytes(), ORIGINAL)
        self.assertEqual(set(self.calls()), {"111"})

    def test_swapped_after_first_listing_read_does_not_upload_replacement(self):
        if not self.folder.stat().st_ino:
            self.skipTest("requires a directory identity")
        other = self.package("Other")  # Even identical listing fields do not make this the same folder.
        (other / "Contents/sample.txt").write_bytes(b"other")
        session = self.root / "session.py"
        with session.open("a", encoding="ascii") as hook:
            hook.write("""
read = Path.read_text
def swap(self, *args, **kwargs):
    text = read(self, *args, **kwargs)
    other = self.parent.with_name("Other")
    if self.name == "workshop.txt" and other.exists():
        self.parent.rename(other.with_name("Moved"))
        other.rename(self.parent)
    return text
Path.read_text = swap
""")
        self.assertIn("folder changed", self.finish(self.start("111"), 1))
        self.assertFalse(self.calls())
        for package in (self.folder, other.with_name("Moved")):
            self.assertEqual((package / "workshop.txt").read_bytes(), ORIGINAL)
        self.finish(self.start("222"), 0)

    def test_changed_listing_before_dispatch_requires_fresh_validation(self):
        late = self.start("111", "late")
        self.wait_for("validated", late)
        edited = ORIGINAL.replace(b"title=Example", b"title=A different title")
        (self.folder / "workshop.txt").write_bytes(edited)
        (self.root / "release").touch()
        self.assertIn("listing changed", self.finish(late, 1))
        self.assertFalse(self.calls())
        self.assertEqual((self.folder / "workshop.txt").read_bytes(), edited)
        self.finish(self.start("222"), 0)

    def test_exchanged_packages_do_not_suggest_the_other_confirmed_item(self):
        if not self.folder.stat().st_ino:
            self.skipTest("requires a directory identity")
        other = self.package("Other")
        for folder, token in ((self.folder, "111"), (other, "222")):
            self.assertIn("Could not record", self.finish(self.start(token, "write-error", folder=folder), 1))
        claims = self.root / "private/first-publications"
        before = {p: p.read_bytes() for p in claims.iterdir()}
        moved = other.with_name("Moved")
        self.folder.rename(moved)
        other.rename(self.folder)
        moved.rename(other)
        for folder in (self.folder, other):
            out = self.finish(self.start("333", folder=folder), 1)
            self.assertIn("reservations disagree", out)
            self.assertNotIn("confirmed item", out)
            self.assertNotIn("id=", out)
            self.assertEqual((folder / "workshop.txt").read_bytes(), ORIGINAL)
        self.assertEqual(set(self.calls()), {"111", "222"})
        self.assertEqual(before, {p: p.read_bytes() for p in claims.iterdir()})

    def test_faults_before_helper_attempt_leave_no_reservation(self):
        session = self.root / "session.py"
        stub = session.read_text(encoding="ascii")
        with session.open("a", encoding="ascii") as hook:
            hook.write("""
import os, sys
if os.environ["PROOF_MODE"] == "status":
    write = sys.stdout.write
    def closed(value):
        if value.startswith("Using the existing desktop"):
            raise BrokenPipeError("status stopped")
        return write(value)
    sys.stdout.write = closed
else:
    resolve = Path.resolve
    def fail(self, *args, **kwargs):
        if self.name == "preview.png" and self.parent.parent.name == "uploads":
            raise OSError("preview stopped")
        return resolve(self, *args, **kwargs)
    Path.resolve = fail
""")
        shutil.copyfile(ROOT / "desktop.py", self.root / "desktop.py")
        (self.root / "steam_runtime.py").write_text(
            'def runtime_root(_): raise AssertionError("unexpected runtime setup")\n'
            'def install(*a, **kw): raise AssertionError("unexpected install")\n', encoding="ascii")
        for mode in ("status", "preview"):
            self.assertIn(mode + " stopped", self.finish(self.start("111", mode), 1))
            for leaf in ("uploads", "first-publications"):
                self.assertFalse(list((self.root / "private" / leaf).iterdir()))
        session.write_text(stub, encoding="ascii")
        (self.root / "desktop.py").write_text(DESKTOP, encoding="utf-8")
        self.finish(self.start("222"), 0)
        self.assertEqual(set(self.calls()), {"222"})

    def test_validated_before_winner_must_recheck(self):
        late = self.start("111", "late")
        self.wait_for("validated", late)
        try:
            self.finish(self.start("222"), 0)
        finally:
            (self.root / "release").touch()
        self.assertIn("already names item 222", self.finish(late, 1))
        self.assertEqual(set(self.calls()), {"222"})

    def test_unknown_and_creation_only_never_retry(self):
        for mode, code in (("lost", 86), ("crash", 87), ("interrupted", 143)):
            with self.subTest(mode=mode):
                folder = self.package(mode)
                token = str(1000 + code)
                self.finish(self.start(token, mode, folder=folder), code)
                stage = Path(self.calls()[token][0])
                self.assertEqual((stage / "Contents/sample.txt").read_bytes(), b"payload")
                self.assertEqual((stage / "preview.png").read_bytes(), b"fixture")
                self.assertEqual((stage / "created-item.json").exists(), mode != "lost")
                self.assertEqual((folder / "workshop.txt").read_bytes(), ORIGINAL)
                retry = str(2000 + code)
                refused = self.finish(self.start(retry, folder=folder), 1)
                self.assertNotIn(retry, self.calls())
                self.assertIn(str(stage), refused)
                self.assertNotIn("published its content", refused)
                self.assertNotIn("confirmed item", refused)
                self.assertIn("created-item.json", refused)
                self.assertIn("without --create", refused)

    def test_local_id_write_failure_cannot_trigger_another_create(self):
        out = self.finish(self.start("111", "write-error"), 1)
        self.assertIn("Created Workshop item 111 and published its content", out)
        self.assertEqual((self.folder / "workshop.txt").read_bytes(), ORIGINAL)
        self.assertFalse(Path(self.calls()["111"][0]).exists())
        refused = self.finish(self.start("222"), 1)
        self.assertIn("confirmed item 111 and its first update", refused)
        self.assertIn("without --create", refused)
        self.assertEqual(set(self.calls()), {"111"})
        (self.folder / "workshop.txt").write_bytes(b"id=111\n" + ORIGINAL[3:])
        self.finish(self.start("333", create=False), 0)
        self.assertEqual(self.calls()["333"][1:], [False, "111"])

    def test_no_helper_attempt_is_not_an_ambiguous_create(self):
        # Run the actual dispatcher, but only a failing inert runtime provider exists here.
        shutil.copyfile(ROOT / "desktop.py", self.root / "desktop.py")
        (self.root / "steam_runtime.py").write_text(
            'def runtime_root(_): return None\n'
            'def install(*args, **kwargs): raise ValueError("fixture setup stopped")\n', encoding="ascii")
        out = self.finish(self.start("111"), 1)
        self.assertIn("fixture setup stopped", out)
        self.assertNotIn("Upload snapshot retained", out)
        self.assertFalse(list((self.root / "private/uploads").iterdir()))
        (self.root / "desktop.py").write_text(DESKTOP, encoding="utf-8")
        self.finish(self.start("222"), 0)
        self.assertEqual(set(self.calls()), {"222"})

    def test_partial_reservation_is_not_permission_or_confirmation(self):
        self.finish(self.start("111", "lost"), 86)
        claims = list((self.root / "private/first-publications").iterdir())
        head = claims[0].read_bytes()
        for data in (b"", head + b"confirmed=404", b"../bad\nconfirmed=404\n"):
            for claim in claims:
                claim.write_bytes(data)
            out = self.finish(self.start("222"), 1)
            self.assertTrue(any(str(claim) in out for claim in claims))
            self.assertNotIn("confirmed item 404", out)
            self.assertTrue(all(claim.read_bytes() == data for claim in claims))
            self.assertEqual(set(self.calls()), {"111"})

    def test_validation_is_not_a_reservation(self):
        self.finish(self.start("111", dry=True), 0)
        self.assertFalse((self.root / "private").exists())
        (self.folder / "preview.png").write_bytes(b"")
        self.finish(self.start("222"), 1)
        self.assertFalse(self.calls())
        (self.folder / "preview.png").write_bytes(b"valid again")
        self.finish(self.start("333"), 0)
        self.assertEqual(set(self.calls()), {"333"})


if __name__ == "__main__":
    unittest.main()
