"""Validate source-owned mod releases and update their existing Steam Workshop items."""

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile

from content_files import check_names, content_name, content_tree, regular_stat

VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_BYTES = int(os.environ.get("WORKSHOP_MAX_BYTES", "1073741824"))
if MAX_BYTES < 1:
    raise ValueError("WORKSHOP_MAX_BYTES must be positive")
MAX_FILES = 10000
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MEMBER_CHUNK_BYTES = 256 * 1024
MAX_RELEASE_NOTES_BYTES = 65536
DEFAULT_APP_ID = "108600"
TEMP_ENV = ("TMPDIR", "TEMP", "TMP")
REQUIRED_CONFIG_FIELDS = {"mod_id", "item_id", "archive"}
CONFIG_FIELDS = REQUIRED_CONFIG_FIELDS | {"app_id"}


def print_status(message: str, *, flush: bool = False) -> None:
    """Escape only the console copy, never the path, listing or artifact itself."""
    if encoding := getattr(sys.stdout, "encoding", None):
        message = message.encode(encoding, errors="backslashreplace").decode(encoding)
    print(message, flush=flush)


def write_diagnostic(message: str) -> None:
    """A missing or broken stderr must not turn cancellation into another exit status."""
    stderr = sys.stderr
    if stderr is None:
        return
    message += "\n"
    try:
        try:
            descriptor = stderr.fileno()
        except (AttributeError, OSError, ValueError):
            stderr.write(message)
            flush = getattr(stderr, "flush", None)
            if callable(flush):
                flush()
        else:
            # A failed buffered write could be retried on exit and replace the signal status.
            os.write(descriptor, message.encode(getattr(stderr, "encoding", None) or "ascii", errors="backslashreplace"))
    except (OSError, ValueError):
        pass  # An unavailable diagnostic stream must not replace the signal status.


@dataclass(frozen=True)
class Mod:
    source: str
    mod_id: str
    item_id: str
    archive: str
    app_id: str = DEFAULT_APP_ID


def workshop_metadata(text: str) -> tuple[str, str, dict[str, list[str]]]:
    """Return the optional BOM, unchanged body, and fields (including duplicates)."""
    bom = "\ufeff"
    prefix = bom if text.startswith(bom) else ""
    body = text[len(prefix):]
    values: dict[str, list[str]] = {}
    for line in body.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values.setdefault(key.strip(), []).append(value)
    return prefix, body, values


def positive_id(value: str, bits: int, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value) or int(value) >= 2**bits:
        raise ValueError(f"{label} requires a positive decimal ID")
    return value


def positive_timeout(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Upload timeout must be a positive finite number of seconds")
    return value


def validate_source(value: str) -> None:
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value)
            or value.split("/")[1] in {".", ".."}):
        raise ValueError("Source repository must use owner/name")


def validate_mod(mod: Mod) -> None:
    validate_source(mod.source)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", mod.mod_id):
        raise ValueError("Invalid configured mod ID")
    positive_id(mod.item_id, 64, "Workshop updates")
    positive_id(mod.app_id, 32, "Steam application")
    if not re.fullmatch(r"[A-Za-z0-9_.-]*\{version\}[A-Za-z0-9_.-]*\.zip", mod.archive):
        raise ValueError("Configured archive must contain one {version} placeholder")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def release_version(tag: str) -> str:
    if not re.fullmatch("v" + VERSION, tag):
        raise ValueError("Tags must use stable vMAJOR.MINOR.PATCH")
    return tag[1:]


def checked_digest(value: str) -> str:
    if not DIGEST.fullmatch(value):
        raise ValueError("Expected a lowercase SHA256 digest")
    return value


def github_env() -> dict[str, str]:
    env = os.environ.copy()
    token = env.pop("SOURCE_RELEASES_TOKEN", "")
    if token:
        env["GH_TOKEN"] = token
    return env


def gh(*args: str) -> bytes:
    result = subprocess.run(["gh", *args], env=github_env(), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError("GitHub release access failed; check the source read credential and release assets")
    return result.stdout


def decode_workshop_configuration(raw: str | bytes) -> object:
    pairs: list[tuple[str, object]] = []

    def remember_pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal pairs
        pairs = items
        return dict(items)

    settings = json.loads(raw, object_pairs_hook=remember_pairs)
    if isinstance(settings, dict):
        # The decoder visits children first, so these are the top-level pairs.
        seen: dict[str, object] = {}
        for field, value in pairs:
            if field not in CONFIG_FIELDS:
                continue
            if field in seen and seen[field] != value:
                raise ValueError(f"Conflicting values for {field} in workshop-publisher.json; review the setting before retrying")
            seen[field] = value
    return settings


def configured_mod(source: str) -> Mod:
    validate_source(source)
    try:
        raw = gh("api", f"repos/{source}/contents/workshop-publisher.json",
                 "--header", "Accept: application/vnd.github.raw+json")
    except RuntimeError:
        raise RuntimeError("Cannot read workshop-publisher.json from the source default branch; initialize and commit its publishing settings, and check source access") from None
    if len(raw) > 65536:
        raise ValueError("Source Workshop configuration exceeds the size limit")
    settings = decode_workshop_configuration(raw)
    if (not isinstance(settings, dict) or not REQUIRED_CONFIG_FIELDS <= settings.keys() <= CONFIG_FIELDS
            or not all(isinstance(value, str) for value in settings.values())):
        raise ValueError("workshop-publisher.json needs string mod_id, item_id, archive, and optional app_id fields")
    mod = Mod(source=source, **settings)
    validate_mod(mod)
    return mod


def latest_release(mod: Mod, tag: str) -> None:
    release = json.loads(gh("api", f"repos/{mod.source}/releases/latest"))
    if (release.get("tag_name") != tag or release.get("draft") is not False
            or release.get("prerelease") is not False or not release.get("published_at")):
        raise ValueError("Only the latest published stable source release may update Workshop")


def package_path(name: str, mod: Mod) -> PurePosixPath:
    if not isinstance(name, str):
        raise ValueError("Package member names must be strings")
    path = content_name(name)
    if path.parts[:1] != ("Contents",) or len(path.parts) < 2:
        raise ValueError("Package members must be normal files under Contents/")
    return path


def load_manifest(path: Path) -> dict:
    def require_unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("manifest.json must not contain duplicate JSON keys")
            result[key] = value
        return result

    manifest = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=require_unique_keys)
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must contain a JSON object with id, version, archiveSha256, and files fields")
    return manifest


def check_manifest_notes(manifest: dict, actual_hash: str) -> None:
    # Older producers only bound the ZIP. A present field, even null, is a claim.
    if "notesSha256" in manifest and manifest["notesSha256"] != actual_hash:
        raise ValueError("release-notes.txt does not match notesSha256 in manifest.json; use notes from the same package")


def manifest_files(manifest: dict, mod: Mod, version: str) -> dict[str, str]:
    if manifest.get("id") != mod.mod_id or manifest.get("version") != version:
        raise ValueError("Manifest identity does not match the source mod and release tag")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files or len(files) > MAX_FILES:
        raise ValueError("Manifest must contain a bounded, nonempty file map")
    for name, expected in files.items():
        package_path(name, mod)
        checked_digest(expected)
    check_names(files)
    return files


def vdf_string(value: str) -> str:
    if any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in value):
        raise ValueError("Workshop change notes contain unsupported control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'


def _decode_release_notes(data: bytes) -> str:
    if len(data) > MAX_RELEASE_NOTES_BYTES:
        raise ValueError("Release change notes exceed the supported size")
    return data.decode("utf-8")


def read_notes_file(path: Path) -> str:
    """Bound the input read and preserve original newlines for release artifacts."""
    with path.open("rb") as stream:
        return _decode_release_notes(stream.read(MAX_RELEASE_NOTES_BYTES + 1))


def release_notes(data: bytes) -> str:
    """Validate the shared publisher notes contract, not a Steam API limit."""
    notes = _decode_release_notes(data).replace("\r\n", "\n").replace("\r", "\n")
    vdf_string(notes)
    return notes


MAX_DESCRIPTION_BYTES = 8000


def listing_description(data: bytes) -> str:
    """Validate a replacement Workshop description: Steam's 8000-byte field, same text rules as notes."""
    if len(data) > MAX_DESCRIPTION_BYTES:
        raise ValueError("Workshop description exceeds Steam's 8000-byte limit")
    if not data.strip():
        raise ValueError("Workshop description is empty")
    description = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    vdf_string(description)
    return description


MAX_TITLE_BYTES = 128


def listing_title(text: str) -> str:
    """Validate a replacement Workshop title: one line within Steam's 128-byte field."""
    title = text.strip()
    if not title:
        raise ValueError("Workshop title is empty")
    if len(title.encode("utf-8")) > MAX_TITLE_BYTES:
        raise ValueError("Workshop title exceeds Steam's 128-byte limit")
    if any(ord(character) < 32 or ord(character) == 127 for character in title):
        raise ValueError("Workshop title must be one line without control characters")
    return title


MAX_PREVIEW_BYTES = 1024 * 1024


def listing_tags(tags: list[str]) -> list[str]:
    """Validate Workshop tags: each one line of at most 255 bytes, without commas, no duplicates."""
    checked = []
    for tag in tags:
        tag = tag.strip()
        if not tag or len(tag.encode("utf-8")) > 255 or "," in tag or any(ord(c) < 32 or ord(c) == 127 for c in tag):
            raise ValueError("Each Workshop tag must be one line of at most 255 bytes without commas")
        if tag not in checked:
            checked.append(tag)
    return checked


def workshop_vdf(app_id: str, item_id: str, content: Path, notes: str, description: str | None = None) -> str:
    values = {"appid": app_id, "publishedfileid": item_id,
              "contentfolder": str(content), "changenote": notes.replace("\r\n", "\n").replace("\r", "\n")}
    if description is not None:
        values["description"] = description
    return '"workshopitem"\n{\n' + "".join(f"  {vdf_string(key)} {vdf_string(value)}\n" for key, value in values.items()) + "}\n"


def vdf(mod: Mod, stage: Path, notes: str) -> str:
    return workshop_vdf(mod.app_id, mod.item_id, stage / "Contents", notes)


def prepare(source: str, tag: str, archive_hash: str | None, notes_hash: str | None, out: Path) -> None:
    version = release_version(tag)
    mod = configured_mod(source)
    if archive_hash is not None:
        checked_digest(archive_hash)
    if notes_hash is not None:
        checked_digest(notes_hash)
    out = out.absolute()
    if out.exists() or out.is_symlink():
        raise ValueError("The output staging directory must not exist")
    latest_release(mod, tag)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".workshop-stage-", dir=out.parent) as temporary:
        stage = Path(temporary) / "stage"
        stage.mkdir(mode=0o700)
        downloads = Path(temporary) / "downloads"
        downloads.mkdir(mode=0o700)
        archive_name = mod.archive.format(version=version)
        gh("release", "download", tag, "--repo", mod.source, "--dir", str(downloads),
           "--pattern", archive_name, "--pattern", "manifest.json", "--pattern", "release-notes.txt")
        archive = downloads / archive_name
        manifest_path = downloads / "manifest.json"
        notes_path = downloads / "release-notes.txt"
        missing = [asset.name for asset in (archive, manifest_path, notes_path) if not asset.is_file()]
        if missing:
            raise ValueError(f"Missing required files from GitHub release {mod.source} {tag}: {', '.join(missing)}. "
                             "Attach the listed files from the matching package to that release and retry.")
        if (archive.stat().st_size > MAX_BYTES or manifest_path.stat().st_size > MAX_MANIFEST_BYTES
                or notes_path.stat().st_size > MAX_RELEASE_NOTES_BYTES):
            raise ValueError("Release assets exceed the supported size")
        actual_archive_hash = file_sha256(archive)
        notes_bytes = notes_path.read_bytes()
        actual_notes_hash = digest(notes_bytes)
        if ((archive_hash is not None and actual_archive_hash != archive_hash)
                or (notes_hash is not None and actual_notes_hash != notes_hash)):
            raise ValueError("Release assets differ from the passing source build")
        archive_hash, notes_hash = actual_archive_hash, actual_notes_hash
        manifest = load_manifest(manifest_path)
        if manifest.get("archiveSha256") != archive_hash:
            raise ValueError("Archive differs from its manifest")
        check_manifest_notes(manifest, actual_notes_hash)
        notes = release_notes(notes_bytes)
        files = manifest_files(manifest, mod, version)
        with zipfile.ZipFile(archive) as package:
            members = package.infolist()
            if len(members) != len(files) or {info.filename for info in members} != set(files):
                raise ValueError("ZIP members must exactly match the manifest")
            if sum(info.file_size for info in members) > MAX_BYTES:
                raise ValueError("Expanded package exceeds the supported size")
            for info in members:
                path = package_path(info.filename, mod)
                mode = info.external_attr >> 16
                if info.is_dir() or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise ValueError("ZIP members must be regular files")
                destination = stage.joinpath(*path.parts)
                member_hash = hashlib.sha256()
                with package.open(info) as member:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with destination.open("wb") as target:
                        while chunk := member.read(MEMBER_CHUNK_BYTES):
                            member_hash.update(chunk)
                            target.write(chunk)
                if member_hash.hexdigest() != files[info.filename]:
                    raise ValueError("ZIP member differs from its manifest")
        (stage / "release-notes.txt").write_bytes(notes_bytes)
        (stage / "manifest.json").write_bytes(manifest_path.read_bytes())
        (stage / "stage.json").write_text(json.dumps({"source": mod.source, "tag": tag,
            "configuration": asdict(mod),
            "archive_sha256": archive_hash, "notes_sha256": notes_hash}) + "\n", encoding="utf-8")
        (stage / "upload.vdf").write_text(vdf(mod, out, notes), encoding="utf-8")
        stage.rename(out)
    print(f"Prepared {mod.source} {tag} for existing Workshop item {mod.item_id} "
          f"(configured Steam app {mod.app_id})")


def checked_stage(stage: Path) -> tuple[Mod, str]:
    stage = stage.absolute()
    regular_stat(stage)
    metadata = json.loads((stage / "stage.json").read_text(encoding="utf-8"))
    mod = configured_mod(metadata["source"])
    if metadata["configuration"] != asdict(mod):
        raise ValueError("Source Workshop configuration changed after staging")
    version = release_version(metadata["tag"])
    manifest = load_manifest(stage / "manifest.json")
    files = manifest_files(manifest, mod, version)
    if manifest.get("archiveSha256") != checked_digest(metadata["archive_sha256"]):
        raise ValueError("Staging archive identity changed")
    expected = set(files) | {"stage.json", "manifest.json", "release-notes.txt", "upload.vdf"}
    actual = set()
    for path, value in content_tree(stage):
        if stat.S_ISREG(value.st_mode):
            actual.add(path.relative_to(stage).as_posix())
    if actual != expected:
        raise ValueError("Staging file set changed")
    for name, expected_hash in files.items():
        if file_sha256(stage / name) != expected_hash:
            raise ValueError("Staging content changed")
    notes_bytes = (stage / "release-notes.txt").read_bytes()
    actual_notes_hash = digest(notes_bytes)
    if actual_notes_hash != checked_digest(metadata["notes_sha256"]):
        raise ValueError("Staging change notes changed")
    check_manifest_notes(manifest, actual_notes_hash)
    if (stage / "upload.vdf").read_text(encoding="utf-8") != vdf(mod, stage, notes_bytes.decode("utf-8")):
        raise ValueError("Workshop upload configuration changed")
    return mod, metadata["tag"]


def send_to_steam(vdf_path: Path, item_id: str, steamcmd_dir: Path, username: str, timeout: float = 180, *,
                  scratch: Path | None = None) -> None:
    if not sys.platform.startswith("linux"):
        raise ValueError("The SteamCMD backend is Linux-only. Use desktop Steam on Windows or macOS, or the explicit GitHub workflow")
    if not re.fullmatch(r"[A-Za-z0-9_@.\-]{1,64}", username):
        raise ValueError("Invalid Steam account name")
    launcher = steamcmd_dir.absolute() / "steamcmd.sh"
    if not launcher.is_file():
        raise ValueError("SteamCMD is not installed in the supplied directory")
    env = {key: value for key, value in os.environ.items()
           if key not in {"GH_TOKEN", "GITHUB_TOKEN", "SOURCE_RELEASES_TOKEN", "STEAM_SESSION_KEY"}}
    env["HOME"] = str(launcher.parent)
    if scratch is not None:
        env.update({key: str(scratch) for key in TEMP_ENV})
    # The supported SteamCMD launcher is POSIX/Linux. Record cancellation rather
    # than raising inside Popen, so a signal cannot lose an already-spawned child.
    cancelled = None
    previous = {}
    process = None

    def cancel(signum, _frame):
        nonlocal cancelled
        if cancelled is None:
            cancelled = signum

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, cancel)
        with tempfile.TemporaryFile(mode="w+b", dir=scratch) as log:
            if cancelled is not None:
                return
            try:
                process = subprocess.Popen([str(launcher), "+@ShutdownOnFailedCommand", "1", "+@NoPromptForPassword", "1",
                    "+login", username, "+workshop_build_item", str(vdf_path.absolute()), "+quit"],
                    cwd=launcher.parent, env=env, stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True)
                deadline = time.monotonic() + timeout
                while cancelled is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError("SteamCMD timed out; renew the publishing session if Steam authentication expired")
                    try:
                        returncode = process.wait(timeout=min(remaining, 0.1))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if cancelled is not None:
                    return
            except OSError as error:
                raise RuntimeError("SteamCMD could not start; check its installed runtime dependencies") from error
            log.seek(0)
            output = log.read().decode("utf-8", errors="replace")
        success = re.search(r"Success\.\s+Published item\s+" + re.escape(item_id) + r"(?:\D|$)", output)
        failure = re.search(r"ERROR!|Login Failure|Invalid Password|Not logged on|Failed to update workshop item", output, re.IGNORECASE)
        if returncode != 0 or not success or failure:
            raise RuntimeError("SteamCMD upload failed; renew the publishing session or check item ownership. Steam output is withheld")
    finally:
        try:
            if process is not None and (cancelled is not None or process.poll() is None):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        if cancelled is not None:
            raise SystemExit(128 + cancelled)


def add_description_argument(parser) -> None:
    parser.add_argument("--description-file", type=Path,
                        help="UTF-8 text that replaces the Workshop description (at most 8000 bytes). Omit to keep it")


def read_description(path: Path | None) -> str | None:
    if path is None:
        return None
    with path.open("rb") as stream:
        data = stream.read(MAX_DESCRIPTION_BYTES + 1)
    return listing_description(data)


def add_backend_arguments(parser) -> None:
    parser.add_argument("--backend", choices=("auto", "desktop", "steamcmd"),
                        help="auto (default) detects desktop Steam; SteamCMD sign-in requires explicit selection. Overrides WORKSHOP_BACKEND")
    parser.add_argument("--runtime-dir", type=Path, help="Pinned desktop runtime cache; overrides WORKSHOP_RUNTIME_DIR")
    parser.add_argument("--offline", action="store_true", help="Do not download the desktop runtime; Steam must still be online")


def steamcmd_scratch(stage: Path) -> tempfile.TemporaryDirectory:
    stage = stage.resolve()
    # tempfile.gettempdir() probes with writes; resolve and exclude the stage before trying any directory.
    for root in (*(os.environ.get(key) for key in TEMP_ENV), "/tmp", "/var/tmp", "/usr/tmp", str(stage.parent)):
        if root:
            try:
                directory = Path(root).resolve()
                if not directory.is_relative_to(stage):
                    return tempfile.TemporaryDirectory(prefix="workshop-steamcmd-", dir=directory)
            except (OSError, RuntimeError):
                continue
    raise OSError("No usable SteamCMD temporary directory outside the checked stage; set TMPDIR to a writable directory outside it")


def publish_content(content: Path, app_id: str, item_id: str, notes: str, vdf_path: Path, *,
                    backend: str | None = None, steamcmd_dir: Path | None = None, username: str | None = None,
                    runtime_dir: Path | None = None, offline: bool = False, timeout: float = 180,
                    description: str | None = None) -> None:
    timeout = positive_timeout(timeout)
    if description is not None:
        description = listing_description(description.encode("utf-8"))
    backend = backend if backend is not None else os.environ.get("WORKSHOP_BACKEND", "auto")
    if backend not in {"auto", "desktop", "steamcmd"}:
        raise ValueError("WORKSHOP_BACKEND must be auto, desktop, or steamcmd")
    if backend in {"auto", "desktop"}:
        from desktop import run
        print("Using the existing desktop Steam session; no separate login or SteamCMD fallback.", flush=True)
        run(app_id, content=content, item_id=item_id, notes=notes, runtime=runtime_dir, offline=offline, timeout=timeout,
            description=description)
        return
    if not sys.platform.startswith("linux"):
        raise ValueError("The SteamCMD backend is Linux-only. Select desktop or use the explicit GitHub workflow")
    from session import LOCAL_ROOT
    steamcmd_dir = steamcmd_dir or LOCAL_ROOT
    if username is None:
        account_file = steamcmd_dir / "username"
        if not account_file.is_file():
            raise ValueError("Run just login in your own terminal before explicit SteamCMD publishing")
        username = account_file.read_text(encoding="utf-8").strip()
    # SteamCMD can rewrite its input VDF. Keep that file outside the checked stage
    # and alive until send_to_steam returns or stops its helper.
    temporary = steamcmd_scratch(vdf_path.parent)
    scratch = Path(temporary.name)
    try:
        build = scratch / "upload.vdf"
        if description is None:
            build.write_bytes(vdf_path.read_bytes())
        else:
            build.write_text(workshop_vdf(app_id, item_id, content.absolute(), notes, description), encoding="utf-8")
        print("Using a separate SteamCMD login; this may replace another Steam client or game session.", flush=True)
        send_to_steam(build, item_id, steamcmd_dir, username, timeout=timeout, scratch=scratch)
    finally:
        # Auxiliary files are no longer needed. Their cleanup must not replace
        # the upload's confirmation, primary error, or cancellation status.
        try:
            temporary.cleanup()
        except OSError:
            print(f"Warning: could not remove SteamCMD scratch directory {scratch}. Temporary files may remain.",
                  file=sys.stderr, flush=True)


def upload(stage: Path, steamcmd_dir: Path | None = None, username: str | None = None, *,
           backend: str | None = None, runtime_dir: Path | None = None, offline: bool = False,
           description: str | None = None) -> None:
    mod, tag = checked_stage(stage)
    latest_release(mod, tag)
    notes = (stage / "release-notes.txt").read_text(encoding="utf-8")
    publish_content(stage / "Contents", mod.app_id, mod.item_id, notes, stage / "upload.vdf", backend=backend,
                    steamcmd_dir=steamcmd_dir, username=username, runtime_dir=runtime_dir, offline=offline,
                    description=description)
    print(f"Published {tag} to existing Workshop item {mod.item_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--source", required=True, help="Source repository owner/name")
    prepare_parser.add_argument("--tag", required=True)
    prepare_parser.add_argument("--archive-sha256")
    prepare_parser.add_argument("--notes-sha256")
    prepare_parser.add_argument("--out", type=Path, required=True)
    upload_parser = commands.add_parser("upload")
    upload_parser.add_argument("--stage", type=Path, required=True)
    upload_parser.add_argument("--steamcmd-dir", type=Path)
    upload_parser.add_argument("--username")
    add_description_argument(upload_parser)
    add_backend_arguments(upload_parser)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.source, args.tag, args.archive_sha256, args.notes_sha256, args.out)
        else:
            upload(args.stage, args.steamcmd_dir, args.username, backend=args.backend, runtime_dir=args.runtime_dir,
                   offline=args.offline, description=read_description(args.description_file))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"Publisher stopped: {error}\n")


if __name__ == "__main__":
    main()
