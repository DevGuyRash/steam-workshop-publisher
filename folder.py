"""Validate or publish an existing Workshop content folder without a registry."""

import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from content_files import check_names, content_name, content_tree, open_regular, read_regular, regular_stat
from publisher import (DEFAULT_APP_ID, MAX_BYTES, MAX_FILES, MAX_PREVIEW_BYTES, MEMBER_CHUNK_BYTES,
                       add_backend_arguments, add_description_argument, listing_description, listing_tags,
                       listing_title, positive_id, positive_timeout, print_status, publish_content, read_description,
                       read_notes_file, release_notes, workshop_metadata, workshop_vdf, write_diagnostic)
from session import LOCAL_ROOT

UPLOAD_ROOT = LOCAL_ROOT.parent / "uploads"
WORKSHOP_METADATA_FIELDS = {"version", "id", "title", "description", "tags", "visibility"}


def cleanup_stage(path: Path) -> None:
    """Remove a finished stage without turning a cleanup error into the operation's result."""
    try:
        shutil.rmtree(path)
    except OSError as error:
        print(f"Warning: could not remove staging directory {path}: {error}. Temporary files may remain.",
              file=sys.stderr, flush=True)


class _FolderStage:
    """Own checked file inputs until an upload is confirmed or the operator takes over."""

    def __init__(self, publish: bool, *, creating: bool = False) -> None:
        self.publish = publish
        self.creating = creating
        self.retained = False

    def __enter__(self):
        prefix = "workshop-create-" if self.creating else "upload-" if self.publish else "workshop-folder-"
        if self.publish:
            UPLOAD_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
            regular_stat(UPLOAD_ROOT)
            # The native backend resolves paths; report and retain the same canonical directory.
            upload_root = UPLOAD_ROOT.resolve(strict=True)
            upload_root.chmod(0o700)
            self.path = Path(tempfile.mkdtemp(prefix=prefix, dir=upload_root))
        else:
            self.path = Path(tempfile.mkdtemp(prefix=prefix))
        self.creation_receipt = self.path / "created-item.json" if self.creating else None
        return self

    @contextmanager
    def handoff(self):
        print_status(f"Upload snapshot: {self.path}", flush=True)
        self.retained = True
        # A backend failure or interruption does not establish whether it handed files to Steam.
        yield
        self.retained = False

    def __exit__(self, *_):
        if not self.retained:
            cleanup_stage(self.path)
            return
        caution = ("If Steam received the request, it may still be reading these files." if self.creating
                   else "Steam may still be reading these files.")
        creation = ""
        if self.creating and not os.path.lexists(self.creation_receipt):
            creation = " If Steam created an item, publish to it instead of running --create again."
        write_diagnostic(f"Upload snapshot retained at {self.path}. {caution} "
                         f"Check the Workshop item and upload status before retrying or removing this directory.{creation}")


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
        _, body, values = workshop_metadata(metadata.read_text(encoding="utf-8"))
        # An explicitly targeted non-Zomboid content folder can have a
        # workshop.txt note unrelated to packaging. Keep blank or recognizable
        # listings on the wrapper path, even if the listing ID is invalid.
        use_workshop_layout = (app_id in {None, DEFAULT_APP_ID} or item_id is None
                               or not body.strip()
                               or any(key.casefold() in WORKSHOP_METADATA_FIELDS for key in values))
        if use_workshop_layout:
            if item_id is None:
                ids = values.get("id", [])
                if len(ids) != 1:
                    raise ValueError("Workshop metadata needs one existing id= or an explicit --item-id")
                item_id = ids[0].strip()
            if app_id is None:
                app_id = DEFAULT_APP_ID
            path /= "Contents"
    if app_id is None or item_id is None:
        raise ValueError("A plain content folder needs --app-id and --item-id for the existing Workshop item")
    return path, positive_id(app_id, 32, "Steam application"), positive_id(item_id, 64, "Workshop updates")


VISIBILITY_NAMES = {"public": "public", "friends": "friends", "friendsonly": "friends", "private": "private",
                    "unlisted": "unlisted"}


def new_item_listing(path: Path) -> tuple[Path, dict]:
    """Read a Zomboid Workshop folder that has no item yet: its content and the listing for the new item."""
    path = path.expanduser()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Choose a Project Zomboid Workshop folder")
    regular_stat(path)
    path = path.resolve()
    metadata = path / "workshop.txt"
    if not (path / "Contents").is_dir() or not metadata.is_file() or metadata.is_symlink() or metadata.stat().st_size > 65536:
        raise ValueError("Creating an item needs a Project Zomboid Workshop folder with Contents and workshop.txt")
    regular_stat(metadata)
    _, _, values = workshop_metadata(metadata.read_text(encoding="utf-8"))
    return path, new_item_listing_fields(values, path / "preview.png")


def new_item_listing_fields(values: dict[str, list[str]], preview: Path) -> dict:
    """Validate first-publication listing fields, including the preview file type and size."""
    if values.get("id"):
        raise ValueError(f"workshop.txt already names item {values['id'][0].strip()}; publish to it instead of creating another")
    if len(values.get("title", [])) != 1:
        raise ValueError("workshop.txt needs exactly one title= line")
    visibilities = {VISIBILITY_NAMES.get(value.strip().lower()) for value in values.get("visibility", [])}
    if not visibilities or None in visibilities:
        raise ValueError("workshop.txt needs visibility=public, friendsOnly, private or unlisted")
    if len(visibilities) > 1:
        raise ValueError("workshop.txt has conflicting visibility= entries; choose one visibility")
    if preview.is_symlink() or not preview.is_file() or preview.stat().st_size > MAX_PREVIEW_BYTES:
        raise ValueError("Creating an item needs a preview.png of at most 1 MB next to workshop.txt")
    regular_stat(preview)
    tags = [tag for line in values.get("tags", []) for tag in line.split(";") if tag.strip()]
    return {
        "title": listing_title(values["title"][0]),
        "description": listing_description("\n".join(values.get("description", [])).encode("utf-8")),
        "tags": listing_tags(tags),
        "visibility": visibilities.pop(),
        "preview": preview,
    }


class _ItemIDConflict(ValueError):
    """The reread Workshop metadata already contains conflicting IDs."""


def record_item_id(metadata: Path, item_id: str) -> bool:
    """Record a confirmed ID if not already saved, returning whether the file changed."""
    with metadata.open(encoding="utf-8", newline="") as original:
        text = original.read()
        mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
    # The user can save workshop.txt while Steam is replying. Honor any ID already
    # visible on this read; the later replace is not a compare-and-swap.
    bom, body, values = workshop_metadata(text)
    ids = values.get("id", [])
    if ids:
        if len(ids) != 1:
            raise _ItemIDConflict("multiple id= entries; existing metadata left unchanged")
        try:
            existing = positive_id(ids[0].strip(), 64, "The existing Workshop item")
        except ValueError as error:
            raise _ItemIDConflict("invalid id= entry; existing metadata left unchanged") from error
        if existing != item_id:
            raise _ItemIDConflict(f"different Workshop item already recorded (id={existing}); "
                                  "existing metadata left unchanged")
        return False

    lines = body.splitlines(keepends=True)
    at = next((index + 1 for index, line in enumerate(lines) if line.startswith("version=")), 0)
    newline = next((end for end in ("\r\n", "\n", "\r") if lines and lines[0].endswith(end)), "\n")
    if at and at == len(lines) and not lines[-1].endswith(("\n", "\r")):
        lines.append(f"{newline}id={item_id}")
    else:
        lines.insert(at, f"id={item_id}{newline}")

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=metadata.parent,
                                         prefix=f".{metadata.name}-", suffix=".tmp", delete=False) as target:
            temporary = Path(target.name)
            target.write(bom)
            target.writelines(lines)
        if os.name == "posix":
            temporary.chmod(mode)
        os.replace(temporary, metadata)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Report the original save failure even if cleanup is blocked.
    return True


def create_folder(path: Path, notes: str, publish: bool, *, backend: str | None = None, runtime_dir: Path | None = None,
                  offline: bool = False, timeout: float = 180) -> str | None:
    """Create a new Workshop item from a Zomboid Workshop folder: listing, preview and content in its first update."""
    notes = release_notes(notes.encode("utf-8"))
    timeout = positive_timeout(timeout)
    backend = backend if backend is not None else os.environ.get("WORKSHOP_BACKEND", "auto")
    if backend not in {"auto", "desktop"}:
        raise ValueError("Creating an item uses the desktop Steam session; select --backend desktop")
    root, listing = new_item_listing(path)
    app_id = DEFAULT_APP_ID
    with _FolderStage(publish, creating=True) as stage:
        content = stage.path / "Contents"
        count, fingerprint = snapshot(root / "Contents", content)
        preview = stage.path / "preview.png"
        preview_bytes = read_regular(listing["preview"], MAX_PREVIEW_BYTES)
        if not preview_bytes:
            raise ValueError("Creating an item needs a nonempty preview.png next to workshop.txt")
        if len(preview_bytes) > MAX_PREVIEW_BYTES:
            raise ValueError("Creating an item needs a preview.png of at most 1 MB next to workshop.txt")
        preview.write_bytes(preview_bytes)
        listing["preview"] = preview
        print_status(f"Validated {count} files for Steam app {app_id}, new Workshop item \"{listing['title']}\"")
        print(f"Content SHA256: {fingerprint}")
        print_status(f"Tags: {', '.join(listing['tags']) or 'none'}; visibility: {listing['visibility']}; "
                     f"description: {len(listing['description'].encode('utf-8'))} bytes; preview: {listing['preview'].name}")
        if not publish:
            return None
        from desktop import run
        print("Using the existing desktop Steam session; no separate login or SteamCMD fallback.", flush=True)
        with stage.handoff():
            result = run(app_id, content=content, notes=notes, runtime=runtime_dir, offline=offline,
                         timeout=timeout, create=True, creation_receipt=stage.creation_receipt, **listing)
            item_id = positive_id(result.get("item_id"), 64, "The new Workshop item")
        metadata = root / "workshop.txt"
        confirmation = (f"Created Workshop item {item_id} and published its content: "
                        f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}")
        try:
            wrote_id = record_item_id(metadata, item_id)
        except (OSError, UnicodeError, _ItemIDConflict) as error:
            if isinstance(error, _ItemIDConflict):
                recovery = ("Review the existing id= entries. To use the newly created item, "
                            f"set exactly one id={item_id} in {metadata}, then publish without --create.")
            else:
                recovery = (f"Add id={item_id} to {metadata}, "
                            "then publish without --create to update the existing item.")
            raise RuntimeError(f"{confirmation}\nCould not record id={item_id} in {metadata}: {error}\n"
                               f"Do not run --create again. {recovery}") from error
        print(confirmation)
        if wrote_id:
            print_status(f"Wrote id={item_id} to {metadata}; later uploads update this item")
        else:
            print_status(f"id={item_id} is already recorded in {metadata}; existing metadata left unchanged")
        return item_id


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
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        file_hash = hashlib.sha256()
        with open_regular(path) as original, target.open("wb") as staged:
            while chunk := original.read(min(MEMBER_CHUNK_BYTES, MAX_BYTES - total + 1)):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise ValueError("Content exceeds WORKSHOP_MAX_BYTES")
                staged.write(chunk)
                file_hash.update(chunk)
        fingerprint.update(name.encode("utf-8") + b"\0" + file_hash.digest())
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
    with _FolderStage(publish) as stage:
        content = stage.path / "Contents"
        count, fingerprint = snapshot(source, content)
        upload = stage.path / "upload.vdf"
        upload.write_text(workshop_vdf(app_id, item_id, content, notes), encoding="utf-8")
        print(f"Validated {count} files for Steam app {app_id}, existing Workshop item {item_id}")
        print(f"Content SHA256: {fingerprint}")
        if publish:
            with stage.handoff():
                publish_content(content, app_id, item_id, notes, upload, backend=backend,
                                steamcmd_dir=steamcmd_dir, username=username, runtime_dir=runtime_dir,
                                timeout=timeout, offline=offline, description=description)
            if description is not None:
                print(f"Description: replaced ({len(description.encode('utf-8'))} bytes)")
            print(f"Published content to existing Workshop item {item_id}")
        elif description is not None:
            print(f"Description: replacement validated ({len(description.encode('utf-8'))} bytes; not uploaded)")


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
    parser.add_argument("--create", action="store_true",
                        help="Create a new item from a Zomboid Workshop folder that has no id= yet (desktop Steam only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        notes = read_notes_file(args.notes_file) if args.notes_file else ""
        if args.create:
            if args.app_id is not None or args.item_id is not None or args.description_file:
                parser.error("--create reads the app, listing and description from workshop.txt")
            create_folder(args.folder, notes, args.publish, backend=args.backend, runtime_dir=args.runtime_dir,
                          offline=args.offline, timeout=args.timeout)
            return
        publish_folder(args.folder, args.app_id, args.item_id, args.steamcmd_dir.expanduser(),
                       args.username, notes, args.publish, backend=args.backend, runtime_dir=args.runtime_dir,
                       offline=args.offline, timeout=args.timeout, description=read_description(args.description_file))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Publisher stopped: {error}\n")


if __name__ == "__main__":
    main()
