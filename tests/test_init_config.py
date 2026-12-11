"""Test the actual init CLI with deterministic local write and install failures."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "init_config.py"
CONFIG = "workshop-publisher.json"
FAULT_DRIVER = r"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
from unittest.mock import patch

fault, *arguments = sys.argv[1:]
script, repository, _, item_id, *_ = arguments
sys.argv = arguments
sys.path.insert(0, str(Path(script).parent))
original_open = Path.open
install_name = "rename" if os.name == "nt" else "link"
original_install = getattr(os, install_name)

@contextmanager
def interrupted_open(path, *args, **kwargs):
    mode = args[0] if args else kwargs.get("mode", "r")
    with original_open(path, *args, **kwargs) as stream:
        if path.name == "workshop-publisher.json" and mode in ("x", "w"):
            interrupted_write = stream.write
            def write(data):
                interrupted_write(data[:12])
                stream.flush()
                raise OSError("injected interrupted write")
            stream.write = write
        yield stream

def race_install(staged, destination):
    assert not Path(destination).exists()
    assert json.loads(Path(staged).read_text(encoding="utf-8"))["item_id"] == item_id
    gate = Path(repository).parent / "race"
    (gate / str(os.getpid())).touch()
    deadline = time.monotonic() + 8
    while len(list(gate.iterdir())) < 2:
        if time.monotonic() >= deadline:
            raise TimeoutError("init peer never reached atomic installation")
        time.sleep(0.02)
    return original_install(staged, destination)

patches = {
    "write": patch.object(Path, "open", interrupted_open),
    "sync": patch.object(os, "fsync", side_effect=OSError("injected sync failure")),
    "parent": patch.object(tempfile, "mkdtemp", side_effect=PermissionError("injected staging permission error")),
    "install": patch.object(os, install_name, side_effect=PermissionError("injected install permission error")),
    "race": patch.object(os, install_name, race_install),
}
with patches[fault]:
    runpy.run_path(script, run_name="__main__")
"""


class InitConfigCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "mod-repo"
        self.repo.mkdir()
        self.config = self.repo / CONFIG

    def command(self, item="1234", *, fault=None, repository=None, app_id=None):
        entry = [str(SCRIPT)] if fault is None else ["-c", FAULT_DRIVER, fault, str(SCRIPT)]
        command = [sys.executable, "-B", *entry, str(repository or self.repo), "ExampleMod", item]
        if app_id is not None:
            command.append(app_id)
        return command

    def init(self, item="1234", **options):
        return subprocess.run(self.command(item, **options), capture_output=True, text=True, timeout=15)

    def assert_config(self, item="1234"):
        self.assertEqual(list(self.repo.iterdir()), [self.config])
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), {
            "mod_id": "ExampleMod", "item_id": item,
            "archive": "ExampleMod-{version}.zip", "app_id": "108600",
        })

    def test_normal_init_and_matching_retry(self):
        result = self.init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Created", result.stdout)
        self.assert_config()
        before = self.config.read_bytes()
        result = self.init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already match", result.stdout)
        self.assertEqual(self.config.read_bytes(), before)

    def test_non_ascii_repository_path_reports_success_on_redirected_stdout(self):
        for encoding in ("cp1252", "utf-8"):
            with self.subTest(encoding=encoding):
                repo = self.root / f"Mod café (雪) {encoding}"
                repo.mkdir()
                config = repo / CONFIG
                env = {**os.environ, "PYTHONIOENCODING": f"{encoding}:strict"}
                result = subprocess.run(self.command(repository=repo), capture_output=True,
                                        encoding=encoding, env=env, timeout=15)
                self.assertEqual(list(repo.iterdir()), [config])
                self.assertEqual(json.loads(config.read_text(encoding="utf-8")), {
                    "mod_id": "ExampleMod", "item_id": "1234",
                    "archive": "ExampleMod-{version}.zip", "app_id": "108600",
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                shown = str(config).encode(encoding, errors="backslashreplace").decode(encoding)
                self.assertEqual(result.stdout,
                                 f"Created {shown}. Commit it to the mod repository's default branch before publishing.\n")

    def test_existing_utf8_bom_config_is_checked_without_rewriting(self):
        settings = {"mod_id": "ExampleMod", "item_id": "1234",
                    "archive": "ExampleMod-{version}.zip", "app_id": "108600"}
        original = (json.dumps(settings, indent=2) + "\n").encode("utf-8-sig")
        self.config.write_bytes(original)
        self.config.chmod(0o640)
        os.utime(self.config, (1_600_000_000, 1_600_000_000))
        before = self.config.stat()

        for item, status in (("1234", 0), ("5678", 1)):
            with self.subTest(item=item):
                result = self.init(item)
                self.assertEqual(list(self.repo.iterdir()), [self.config])
                self.assertEqual(self.config.read_bytes(), original)
                after = self.config.stat()
                self.assertEqual(after.st_ino, before.st_ino)
                self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
                self.assertEqual(after.st_mode, before.st_mode)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                if status == 0:
                    self.assertIn("already match", result.stdout)
                    self.assertFalse(result.stderr)
                else:
                    self.assertIn("instead of overwriting", result.stderr)
                    self.assertFalse(result.stdout)

    def test_existing_config_without_an_app_id_matches_the_default_without_rewrite(self):
        settings = {"mod_id": "ExampleMod", "item_id": "1234", "archive": "ExampleMod-{version}.zip"}
        self.config.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        before = self.config.read_bytes()
        metadata = self.config.stat()
        for app_id in (None, "108600"):
            with self.subTest(app_id=app_id):
                result = self.init(app_id=app_id)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("already match", result.stdout)
                self.assertFalse(result.stderr)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(self.config.stat().st_ino, metadata.st_ino)
                self.assertEqual(self.config.stat().st_mtime_ns, metadata.st_mtime_ns)
                self.assertEqual(list(self.repo.iterdir()), [self.config])

    def test_missing_app_default_does_not_mask_other_existing_config_differences(self):
        settings = {"mod_id": "ExampleMod", "item_id": "1234", "archive": "ExampleMod-{version}.zip"}
        cases = (({}, "440"), ({"app_id": None}, None), ({"app_id": ""}, None),
                 ({"app_id": 108600}, None), ({"app_id": "0"}, None), ({"app_id": "440"}, None),
                 ({"item_id": "5678"}, None), ({"archive": "OtherMod-{version}.zip"}, None),
                 ({"unexpected": "setting"}, None))
        for override, app_id in cases:
            with self.subTest(override=override, app_id=app_id):
                self.config.write_text(json.dumps({**settings, **override}), encoding="utf-8")
                before = self.config.read_bytes()
                result = self.init(app_id=app_id)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(result.stdout)
                self.assertIn("instead of overwriting", result.stderr)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(list(self.repo.iterdir()), [self.config])

    def test_interrupted_first_write_or_sync_leaves_no_config_and_retry_succeeds(self):
        for fault, message in (("write", "injected interrupted write"), ("sync", "injected sync failure")):
            with self.subTest(fault=fault):
                result = self.init(fault=fault)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.repo.iterdir()), [])
        result = self.init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_config()

    def test_invalid_existing_config_is_not_replaced_and_names_the_file(self):
        for original in (b'{ "mod_id"', b"\xff"):
            with self.subTest(original=original):
                self.config.write_bytes(original)
                result = self.init()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(CONFIG, result.stderr)
                self.assertIn("Invalid JSON", result.stderr)
                self.assertIn("review", result.stderr.lower())
                self.assertEqual(list(self.repo.iterdir()), [self.config])
                self.assertEqual(self.config.read_bytes(), original)

    def test_conflicting_repeats_cannot_report_that_existing_settings_match(self):
        self.assertEqual(self.init().returncode, 0)
        original = self.config.read_text(encoding="utf-8")
        settings = json.loads(original)
        alternatives = {"mod_id": "OtherMod", "item_id": "5678", "app_id": "440",
                        "archive": "OtherMod-{version}.zip"}
        for field, other in alternatives.items():
            expected = f'  "{field}": {json.dumps(settings[field])}'
            conflict = f'  "{field}": {json.dumps(other)}'
            for first, second in ((conflict, expected), (expected, conflict)):
                with self.subTest(field=field, conflicting_value_first=first == conflict):
                    raw = original.replace(expected, first + ",\n" + second)
                    self.config.write_text(raw, encoding="utf-8")
                    before = self.config.read_bytes()
                    result = self.init()
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertFalse(result.stdout)
                    self.assertIn(f"Conflicting values for {field} in {CONFIG}", result.stderr)
                    self.assertNotIn(other, result.stderr)
                    self.assertEqual(self.config.read_bytes(), before)
                    self.assertEqual(list(self.repo.iterdir()), [self.config])

    def test_identical_repeats_still_match_without_rewriting_the_config(self):
        self.assertEqual(self.init().returncode, 0)
        original = self.config.read_text(encoding="utf-8")
        field = '  "item_id": "1234",\n'
        self.assertIn(field, original)
        self.config.write_text(original.replace(field, field * 2), encoding="utf-8")
        before = self.config.read_bytes()
        result = self.init()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already match", result.stdout)
        self.assertEqual(self.config.read_bytes(), before)

    def test_unavailable_parent_and_install_leave_no_output_and_retry(self):
        missing = self.root / "missing"
        result = self.init(repository=missing)
        self.assertEqual(result.returncode, 1)
        self.assertIn("existing mod repository", result.stderr)
        self.assertFalse(missing.exists())
        for fault in ("parent", "install"):
            with self.subTest(fault=fault):
                result = self.init(fault=fault)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("permission error", result.stderr)
                self.assertEqual(list(self.repo.iterdir()), [])
        result = self.init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_config()

    def race(self, *items):
        gate = self.root / "race"
        gate.mkdir()
        with ExitStack() as stack:
            processes = [stack.enter_context(subprocess.Popen(self.command(item, fault="race"),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)) for item in items]
            try:
                results = [process.communicate(timeout=15) for process in processes]
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
        self.assertEqual(len(list(gate.iterdir())), 2, results)
        return [(process.returncode, stdout, stderr) for process, (stdout, stderr) in zip(processes, results)]

    def test_concurrent_identical_configs_both_succeed(self):
        results = self.race("1234", "1234")
        self.assertEqual([result[0] for result in results], [0, 0], results)
        self.assertEqual(sum("Created" in result[1] for result in results), 1)
        self.assertEqual(sum("already match" in result[1] for result in results), 1)
        self.assert_config()

    def test_concurrent_conflicting_configs_never_overwrite_winner(self):
        items = ("1234", "5678")
        results = self.race(*items)
        self.assertEqual(sorted(result[0] for result in results), [0, 1], results)
        for item, (status, stdout, stderr) in zip(items, results):
            if status == 0:
                self.assertIn("Created", stdout)
                self.assert_config(item)
            else:
                self.assertIn("instead of overwriting", stderr)
