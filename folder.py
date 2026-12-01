"""Validate or publish an existing Workshop content folder without a registry."""

import argparse
import hashlib
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from content_files import check_names, content_name, content_tree, read_regular, regular_stat
from publisher import (DEFAULT_APP_ID, MAX_BYTES, MAX_FILES, add_backend_arguments, add_description_argument,
                       listing_description, positive_id, positive_timeout, publish_content, read_description,
                       release_notes, workshop_vdf)
from session import LOCAL_ROOT

UPLOAD_ROOT = LOCAL_ROOT.parent / "uploads"


def content_source(path: Path, app_id: str | None, item_id: str | None) -> tuple[Path, str, str]:
    path = path.expanduser()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Choose a regular content folder or a Project Zomboid Workshop folder")
    regular_stat(path)
    path = path.resolve()
    metadata = path / "workshop.txt"
    if (path / "Contents").is_dir() and metadata.is_file():
        if metadata.is_symlink() or metadata.stat().st_size > 65536:
            raise ValueError("Invalid Workshop metadata file")
        regular_stat(metadata)
        ids = [line.partition("=")[2].strip() for line in metadata.read_text(encoding="utf-8").splitlines()
               if line.startswith("id=")]
        if item_id is None:
            if len(ids) != 1:
                raise ValueError("Workshop metadata needs one existing id= or an explicit --item-id")
            item_id = ids[0]
        if app_id is None:
            app_id = DEFAULT_APP_ID
        path /= "Contents"
    if app_id is None or item_id is None:
        raise ValueError("A plain content folder needs --app-id and --item-id for the existing Workshop item")
    return path, positive_id(app_id, 32, "Steam application"), positive_id(item_id, 64, "Workshop updates")


def snapshot(source: Path, destination: Path) -> tuple[int, str]:
    regular_stat(source)
    destination.mkdir(mode=0o700)
    total = 0
    count = 0
    fingerprint = hashlib.sha256()
    names = []
    for path, value in content_tree(source):
        relative = path.relative_to(source)
        name = relative.as_posix()
        content_name(name)
        if any(part in {".git", ".hg", ".svn"} or part == ".env" or part.startswith(".env.") for part in relative.parts):
            raise ValueError("Choose the packaged content folder; Git metadata and environment files cannot be uploaded")
        mode = value.st_mode
        if stat.S_ISDIR(mode):
            continue
        count += 1
        if count > MAX_FILES:
            raise ValueError("Content exceeds the supported file count")
        names.append(name)
        data = read_regular(path, MAX_BYTES - total)
        total += len(data)
        if total > MAX_BYTES:
            raise ValueError("Content exceeds WORKSHOP_MAX_BYTES")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        fingerprint.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    if not count:
        raise ValueError("Content folder is empty")
    check_names(names)
    return count, fingerprint.hexdigest()


def publish_folder(path: Path, app_id: str | None, item_id: str | None, steamcmd_dir: Path,
                   username: str | None, notes: str, publish: bool, *, backend: str | None = None,
                   runtime_dir: Path | None = None, offline: bool = False, timeout: float = 180,
                   description: str | None = None) -> None:
    notes = release_notes(notes.encode("utf-8"))
    if description is not None:
        description = listing_description(description.encode("utf-8"))
    timeout = positive_timeout(timeout)
    source, app_id, item_id = content_source(path, app_id, item_id)
    if publish:
        UPLOAD_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        regular_stat(UPLOAD_ROOT)
        UPLOAD_ROOT.chmod(0o700)
        stage = Path(tempfile.mkdtemp(prefix="upload-", dir=UPLOAD_ROOT))
    else:
        stage = Path(tempfile.mkdtemp(prefix="workshop-folder-"))
    retained = False
    try:
        content = stage / "Contents"
        count, fingerprint = snapshot(source, content)
        upload = stage / "upload.vdf"
        upload.write_text(workshop_vdf(app_id, item_id, content, notes), encoding="utf-8")
        print(f"Validated {count} files for Steam app {app_id}, existing Workshop item {item_id}")
        print(f"Content SHA256: {fingerprint}")
        if publish:
            print(f"Upload snapshot: {stage}", flush=True)
            retained = True
            publish_content(content, app_id, item_id, notes, upload, backend=backend,
                            steamcmd_dir=steamcmd_dir, username=username, runtime_dir=runtime_dir, offline=offline,
                            timeout=timeout, description=description)
            retained = False
            if description is not None:
                print(f"Description: replaced ({len(description.encode('utf-8'))} bytes)")
            print(f"Published content to existing Workshop item {item_id}")
        elif description is not None:
            print(f"Description: replacement validated ({len(description.encode('utf-8'))} bytes; not uploaded)")
    finally:
        if retained:
            print(f"Upload snapshot retained at {stage}. Steam may still be reading these files. "
                  "Check the Workshop item and upload status before retrying or removing this directory.",
                  file=sys.stderr, flush=True)
        else:
            shutil.rmtree(stage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--app-id")
    parser.add_argument("--item-id")
    parser.add_argument("--steamcmd-dir", type=Path, default=LOCAL_ROOT)
    parser.add_argument("--username")
    parser.add_argument("--notes-file", type=Path)
    parser.add_argument("--timeout", type=float, default=180,
                        help="Positive finite seconds to wait for upload confirmation (default: 180)")
    add_description_argument(parser)
    add_backend_arguments(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        notes = args.notes_file.read_bytes().decode("utf-8") if args.notes_file else ""
        publish_folder(args.folder, args.app_id, args.item_id, args.steamcmd_dir.expanduser(),
                       args.username, notes, args.publish, backend=args.backend, runtime_dir=args.runtime_dir,
                       offline=args.offline, timeout=args.timeout, description=read_description(args.description_file))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Publisher stopped: {error}\n")


if __name__ == "__main__":
    main()
