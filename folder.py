"""Validate or publish an existing Workshop content folder without a registry."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import re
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
    root, _, listing = _read_new_item(path)
    return root, listing


def _same_folder(root: Path, identity: os.stat_result, *, staging: bool = False) -> bool:
    try:
        current = regular_stat(root)
        if not os.path.samestat(identity, current):
            return False
        # On POSIX a directory exchanged and restored while staging can have the same
        # inode but a different change time. Later editor saves remain supported.
        return not staging or current.st_ctime_ns == identity.st_ctime_ns
    except (OSError, ValueError):
        return False


def _read_new_item(path: Path) -> tuple[Path, os.stat_result, dict]:
    path = path.expanduser()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Choose a Project Zomboid Workshop folder")
    # Pin before any metadata read: the package can be renamed while reading the listing.
    identity = regular_stat(path)
    path = path.resolve()
    metadata = path / "workshop.txt"
    if not (path / "Contents").is_dir() or not metadata.is_file() or metadata.is_symlink() or metadata.stat().st_size > 65536:
        raise ValueError("Creating an item needs a Project Zomboid Workshop folder with Contents and workshop.txt")
    regular_stat(metadata)
    _, _, values = workshop_metadata(metadata.read_text(encoding="utf-8"))
    if not _same_folder(path, identity):
        raise ValueError("Workshop folder changed while reading the listing")
    return path, identity, new_item_listing_fields(values, path / "preview.png")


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


class _FolderChanged(ValueError):
    """The original package no longer occupies the requested path."""


def record_item_id(metadata: Path, item_id: str, *, folder_identity: os.stat_result | None = None) -> bool:
    """Record a confirmed ID if not already saved, returning whether the file changed."""
    def check_origin():
        if folder_identity is not None and not _same_folder(metadata.parent, folder_identity):
            raise _FolderChanged("original Workshop folder moved or became unavailable")

    check_origin()
    with metadata.open(encoding="utf-8", newline="") as original:
        text = original.read()
        mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
    check_origin()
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
        check_origin()
        os.replace(temporary, metadata)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Report the original save failure even if cleanup is blocked.
    return True


def _prior_attempt(observed: dict, directory_claim: Path | None, uploads: Path) -> str:
    """A partial confirmation must not hide the snapshot or imply success."""
    attempts = [re.fullmatch(rb"(workshop-create-[a-z0-9_]+)\n(.*)", raw, re.DOTALL)
                for raw in observed.values()]
    if not attempts or not all(attempts):
        return "No consistent recovery record. Do not infer an ID from the path. "
    if len({attempt[1] for attempt in attempts}) != 1:
        return "The path and directory reservations disagree. Do not assign an ID from either record. "
    snapshot = uploads / attempts[0][1].decode("ascii")
    confirmed = re.fullmatch(rb"confirmed=([1-9][0-9]{0,19})\n", attempts[0][2])
    if confirmed and len(set(observed.values())) == 1:
        if directory_claim not in observed:
            return "A prior upload to this path is unresolved locally. Do not infer an ID from the path. "
        try:
            item = positive_id(confirmed[1].decode("ascii"), 64, "The new Workshop item")
            return f"For the prior attempt, Steam confirmed item {item} and its first update. "
        except ValueError:
            pass
    return (f"Check the prior attempt's upload snapshot at {snapshot}. Its created-item.json can confirm "
            "creation only, not the first update; a missing ID does not rule out creation. ")


def _pending_message(root: Path, claims: list[Path], directory_claim: Path | None, uploads: Path) -> str:
    """A previous attempt is not proof of a match to the package now at this path."""
    observed = {}
    for claim in claims:
        try:
            observed[claim] = read_regular(claim, 256)
        except FileNotFoundError:
            continue  # Never launch on this attempt, even if the writer just finished.
        except (OSError, ValueError):
            observed[claim] = b""
    detail = _prior_attempt(observed, directory_claim, uploads)
    return (f"First publication in progress or unresolved for {root}. No new request was sent. "
            f"{detail}Wait for the original publisher. Verify the original package and the account's Workshop "
            "items before editing workshop.txt. Update only a verified match without --create. "
            f"Keep the reservations until resolved: {', '.join(map(str, observed or claims))}")


@contextmanager
def _first_publication(root: Path, identity: os.stat_result, listing: dict, stage: _FolderStage):
    """An exclusive local intent, not a process lock: an interrupted request can outlive the process."""
    from desktop import run

    uploads = stage.path.parent
    directory = uploads.parent / "first-publications"
    directory.mkdir(mode=0o700, exist_ok=True)
    regular_stat(directory)
    # Resolve spellings and the directory itself. POSIX normcase does not fold names on
    # case-insensitive volumes. A path record also protects a package rebuilt in place.
    keys = [os.fsencode(os.path.normcase(root))]
    if identity.st_ino:
        keys.append(f"directory\0{identity.st_dev}:{identity.st_ino}".encode("ascii"))
    claims = [directory / hashlib.sha256(key).hexdigest() for key in keys]
    records = {}
    pending = False

    def not_started():
        # Only desktop can establish that it never attempted to launch its helper.
        nonlocal pending
        pending = False

    def dispatch(app_id, **options):
        nonlocal pending
        # A winner can finish between initial validation and staging, or the path can change hands.
        if not _same_folder(root, identity):
            raise ValueError("Workshop folder changed before the first publication")
        current_root, current_listing = new_item_listing(root)
        if current_root != root or not _same_folder(root, identity, staging=True) or current_listing != listing:
            raise ValueError("Workshop folder or listing changed while preparing the first publication")
        pending = True
        return run(app_id, on_create_not_started=not_started, **options)

    def note(value: str):
        line = (value + "\n").encode("ascii")
        for record in records.values():
            if record.write(line) != len(line):
                raise OSError("Short write to first-publication reservation")

    try:
        with ExitStack() as opened:
            for claim in claims:
                try:
                    record = claim.open("xb", buffering=0)
                except FileExistsError as error:
                    remaining = [key for key in claims if key not in records]
                    folder_claim = claims[-1] if identity.st_ino else None
                    raise RuntimeError(_pending_message(root, remaining, folder_claim, uploads)) from error
                records[claim] = opened.enter_context(record)
            note(stage.path.name)
            yield dispatch, note
            pending = False  # Only after the confirmed ID is in workshop.txt.
    finally:
        if pending:
            write_diagnostic(f"First publication for {root} needs local review. Reservations kept at "
                             f"{', '.join(map(str, records))}. Do not repeat --create before checking "
                             "Steam and the original publisher.")
        else:
            stage.retained = False
            for claim in records:  # Only files this invocation created, even on partial acquisition.
                try:
                    claim.unlink()
                except OSError as error:
                    write_diagnostic(f"Warning: could not clear first-publication reservation {claim}: {error}")


def create_folder(path: Path, notes: str, publish: bool, *, backend: str | None = None, runtime_dir: Path | None = None,
                  offline: bool = False, timeout: float = 180) -> str | None:
    """Create a new Workshop item from a Zomboid Workshop folder: listing, preview and content in its first update."""
    notes = release_notes(notes.encode("utf-8"))
    timeout = positive_timeout(timeout)
    backend = backend if backend is not None else os.environ.get("WORKSHOP_BACKEND", "auto")
    if backend not in {"auto", "desktop"}:
        raise ValueError("Creating an item uses the desktop Steam session; select --backend desktop")
    root, identity, listing = _read_new_item(path)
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
        if not _same_folder(root, identity, staging=True):
            raise ValueError("Workshop folder changed while preparing the first publication")
        print_status(f"Validated {count} files for Steam app {app_id}, new Workshop item \"{listing['title']}\"")
        print(f"Content SHA256: {fingerprint}")
        print_status(f"Tags: {', '.join(listing['tags']) or 'none'}; visibility: {listing['visibility']}; "
                     f"description: {len(listing['description'].encode('utf-8'))} bytes; preview: {listing['preview'].name}")
        if not publish:
            return None
        with _first_publication(root, identity, listing, stage) as (dispatch, note):
            print("Using the existing desktop Steam session; no separate login or SteamCMD fallback.", flush=True)
            with stage.handoff():
                result = dispatch(app_id, content=content, notes=notes, runtime=runtime_dir, offline=offline,
                                  timeout=timeout, create=True, creation_receipt=stage.creation_receipt,
                                  **dict(listing, preview=preview))
                item_id = positive_id(result.get("item_id"), 64, "The new Workshop item")
                # Only a matching final response confirms the update, not created-item.json.
                try:
                    note(f"confirmed={item_id}")
                    recorded = True
                except OSError as error:
                    recorded = False
                    write_diagnostic(f"Warning: could not record the confirmed first update for {item_id}: {error}")
            stage.retained = not recorded  # Keep the helper receipt if both local writes fail.
            metadata = root / "workshop.txt"
            confirmation = (f"Created Workshop item {item_id} and published its content: "
                            f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}")
            try:
                wrote_id = record_item_id(metadata, item_id, folder_identity=identity)
            except (OSError, UnicodeError, _ItemIDConflict, _FolderChanged) as error:
                if isinstance(error, _FolderChanged) or not _same_folder(root, identity):
                    raise RuntimeError(f"{confirmation}\nThe original Workshop folder at {root} changed or is unavailable. "
                                       f"Did not write id={item_id}. Do not assign it to a replacement. "
                                       "Verify the original package before updating without --create.") from error
                if isinstance(error, _ItemIDConflict):
                    recovery = ("Review the existing id= entries and the actual Workshop items. "
                                "Update only the verified match without --create.")
                else:
                    recovery = (f"Only after verifying the original package and Workshop item: Add id={item_id} "
                                f"to {metadata}, then publish without --create to update the existing item.")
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
