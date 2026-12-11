"""Package an existing Workshop content folder for a GitHub release."""

import argparse
from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
import zipfile

from publisher import (MAX_BYTES, MAX_FILES, MAX_MANIFEST_BYTES, MEMBER_CHUNK_BYTES, digest,
                       positive_id, print_status, read_notes_file, release_notes, release_version, workshop_metadata)
from content_files import check_names, content_name, content_tree, open_regular, read_regular, regular_stat


class PackageInterrupted(Exception):
    """A recorded CLI signal was reached at a safe checkpoint."""


class Cancellation:
    def __init__(self) -> None:
        self.signum: int | None = None
        self.committed = False

    def record(self, signum: int, _frame) -> None:
        if self.signum is None:
            self.signum = signum

    def checkpoint(self) -> None:
        if self.signum is not None:
            raise PackageInterrupted


class CheckpointReader:
    """Check for cancellation between the ordinary bounded reads of a copy or digest."""

    def __init__(self, source, checkpoint: Callable[[], None]):
        self.source = source
        self.checkpoint = checkpoint

    @property
    def name(self):
        return self.source.name

    def read(self, size: int = -1) -> bytes:
        self.checkpoint()
        return self.source.read(size)

    def readinto(self, buffer) -> int:
        self.checkpoint()
        return self.source.readinto(buffer)

    def readable(self) -> bool:
        return self.source.readable()


def report(message: str) -> None:
    stderr = sys.stderr
    if stderr is None:
        return
    message += "\n"
    try:
        try:
            fd = stderr.fileno()
        except (AttributeError, OSError, ValueError):
            stderr.write(message)
            flush = getattr(stderr, "flush", None)
            if callable(flush):
                flush()
        else:
            # Avoid leaving a buffered stderr write for Python to retry on exit.
            os.write(fd, message.encode(getattr(stderr, "encoding", None) or "utf-8", errors="backslashreplace"))
    except (OSError, ValueError):
        pass  # A missing diagnostic stream must not replace the primary result.


def has_workshop_wrapper(metadata: Path, preview: Path | None) -> bool:
    limit = 65_536
    data = read_regular(metadata, limit)
    if len(data) > limit:
        return False
    try:
        _, _, values = workshop_metadata(data.decode("utf-8"))
        ids = values.get("id", [])
        if not ids and preview is not None:
            # Recognize a real new-item listing without mistaking generic workshop.txt notes for wrappers.
            from folder import new_item_listing_fields
            if regular_stat(preview).st_size == 0:
                return False
            new_item_listing_fields(values, preview)
            return True
        if len(ids) != 1:
            return False
        positive_id(ids[0].strip(), 64, "Workshop updates")
    except ValueError:
        return False
    return True


def can_stream_member(limit: int) -> bool:
    zip64_limit = getattr(zipfile, "ZIP64_LIMIT", None)
    # The final size is not known until EOF. Leave headroom for compression
    # overhead and for writestr's larger-size ZIP64 heuristic.
    return type(zip64_limit) is int and zip64_limit >= 64 and 0 <= limit <= (zip64_limit + 1) // 2


def copy_member(source, target, limit: int) -> tuple[int, str]:
    size = 0
    member_hash = hashlib.sha256()
    while chunk := source.read(min(MEMBER_CHUNK_BYTES, limit - size + 1)):
        size += len(chunk)
        if size > limit:
            raise ValueError("Content grew beyond the package size limit")
        target.write(chunk)
        member_hash.update(chunk)
    return size, member_hash.hexdigest()


def write_streamed_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, path: Path, limit: int,
                          checkpoint: Callable[[], None]) -> tuple[int, str]:
    with open_regular(path) as source, archive.open(member, "w") as target:
        return copy_member(CheckpointReader(source, checkpoint), target, limit)


def write_spooled_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, path: Path,
                         limit: int, stage: Path, checkpoint: Callable[[], None]) -> tuple[int, str]:
    # zipfile chooses the local header before writing. Capture the checked
    # source once so it makes writestr's decision from the actual byte count.
    with tempfile.TemporaryFile(dir=stage) as spool:
        with open_regular(path) as source:
            size, member_digest = copy_member(CheckpointReader(source, checkpoint), spool, limit)
        member.file_size = size
        spool.seek(0)
        with archive.open(member, "w") as target:
            shutil.copyfileobj(CheckpointReader(spool, checkpoint), target, length=MEMBER_CHUNK_BYTES)
    return size, member_digest


def build(content: Path, mod_id: str, version: str, output: Path, notes: str, *,
          cancellation: Cancellation | None = None) -> None:
    cancellation = cancellation or Cancellation()
    checkpoint = cancellation.checkpoint
    checkpoint()
    release_version("v" + version)
    notes_bytes = notes.encode("utf-8")
    release_notes(notes_bytes)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", mod_id):
        raise ValueError("Use a mod ID containing letters, digits, underscores, or hyphens")
    if not content.is_dir():
        raise ValueError("Content must be an existing regular directory")
    source_root = regular_stat(content)
    # An output inside the source becomes input to future releases. Compare
    # directory identities so symlinked parents and case aliases also count.
    destination = Path(os.path.realpath(output))
    for ancestor in (destination, *destination.parents):
        try:
            same_directory = os.path.samestat(source_root, ancestor.stat())
        except FileNotFoundError:
            continue
        if same_directory:
            raise ValueError("Package output must be outside the content directory; choose a sibling with --out.")
    files = {}
    has_workshop_contents = False
    for path, value in content_tree(content):
        checkpoint()
        relative = path.relative_to(content)
        if any(part in {".git", ".hg", ".svn"} or part == ".env" or part.startswith(".env.") for part in relative.parts):
            raise ValueError("Select the content folder, excluding version-control metadata and environment files")
        if relative.parts == ("Contents",) and stat.S_ISDIR(value.st_mode):
            has_workshop_contents = True
        if stat.S_ISREG(value.st_mode):
            name = "Contents/" + relative.as_posix()
            content_name(name)
            files[name] = path
    if not files or len(files) > MAX_FILES or sum(path.stat().st_size for path in files.values()) > MAX_BYTES:
        raise ValueError("Content is empty or exceeds the package size limit")
    check_names(files)
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists: {output}")
    metadata = files.get("Contents/workshop.txt")
    preview = files.get("Contents/preview.png")
    if has_workshop_contents and metadata is not None and has_workshop_wrapper(metadata, preview):
        raise ValueError("You selected a Workshop root. Pass its Contents subdirectory as the content input.")

    # Build complete artifacts before reserving the destination, and roll back
    # handled commit failures. mkdir reserves it without replacing an existing
    # (even empty) directory, unlike a directory rename on POSIX.
    checkpoint()
    output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint()
    # Cleanup below checks ownership; the finalizer must not remove a replacement.
    temporary = tempfile.TemporaryDirectory(prefix=".package-", dir=output.parent, delete=False)
    stage = Path(temporary.name)
    stage_identity = stage.lstat()
    try:
        checkpoint()
        archive = stage / f"{mod_id}-{version}.zip"
        manifest = {}
        total = 0
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
            for name, path in files.items():
                checkpoint()
                limit = MAX_BYTES - total
                member = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                member.compress_type = zipfile.ZIP_DEFLATED
                member.external_attr = 0o100644 << 16
                if can_stream_member(limit):
                    size, member_digest = write_streamed_member(package, member, path, limit, checkpoint)
                else:
                    size, member_digest = write_spooled_member(package, member, path, limit, stage, checkpoint)
                total += size
                manifest[name] = member_digest
        checkpoint()
        archive_size = archive.stat().st_size
        if archive_size > MAX_BYTES:
            raise ValueError(
                f"Generated ZIP is {archive_size} bytes, above WORKSHOP_MAX_BYTES={MAX_BYTES}. "
                "Reduce the package size or use a larger limit for both packaging and release validation."
            )
        with archive.open("rb") as source:
            archive_hash = hashlib.file_digest(CheckpointReader(source, checkpoint), "sha256").hexdigest()
        checkpoint()
        manifest_path = stage / "manifest.json"
        manifest_path.write_text(json.dumps({"id": mod_id, "version": version,
            "archiveSha256": archive_hash, "notesSha256": digest(notes_bytes), "files": manifest}, indent=2) + "\n")
        manifest_size = manifest_path.stat().st_size
        if manifest_size > MAX_MANIFEST_BYTES:
            raise ValueError(
                f"Generated manifest.json is {manifest_size} bytes, above the {MAX_MANIFEST_BYTES}-byte release validation limit. "
                "Select fewer files or shorter relative paths."
            )
        (stage / "release-notes.txt").write_bytes(notes_bytes)
        checkpoint()
        output.mkdir(exist_ok=False)
        owned = output.lstat()
        moved = []
        try:
            checkpoint()
            for artifact in stage.iterdir():
                checkpoint()
                destination = output / artifact.name
                with destination.open("xb") as target:
                    moved.append((destination, os.fstat(target.fileno())))
                    checkpoint()
                    with artifact.open("rb") as source:
                        shutil.copyfileobj(CheckpointReader(source, checkpoint), target)
            # The last closed file and this checkpoint mark a completed package.
            checkpoint()
            cancellation.committed = True
        except BaseException:
            # Never remove a destination that was replaced by another process.
            try:
                current = output.lstat()
                if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                    for destination, identity in moved:
                        try:
                            current_file = destination.lstat()
                            if (current_file.st_dev, current_file.st_ino) == (identity.st_dev, identity.st_ino):
                                destination.unlink()
                        except FileNotFoundError:
                            pass
                    output.rmdir()
            except OSError:
                pass
            raise
    finally:
        # The staging files are auxiliary. Their cleanup must not change the
        # result of committing the artifacts or hide the original failure.
        try:
            if os.path.samestat(stage.lstat(), stage_identity):
                temporary.cleanup()
        except FileNotFoundError:
            pass
        except OSError:
            report(f"Warning: could not remove package staging directory {stage}. Temporary files may remain.")
    checkpoint()  # Keep a committed package, but honor any signal received during cleanup.
    archive = output / archive.name
    print_status(f"Packaged {len(files)} files in {archive}. Attach all three files to GitHub release v{version}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("content", type=Path)
    parser.add_argument("id")
    parser.add_argument("version")
    parser.add_argument("--out", type=Path, help="New release directory outside the selected content")
    parser.add_argument("--notes-file", type=Path)
    args = parser.parse_args()
    output = args.out or Path(".local/packages") / f"{args.id}-{args.version}"
    cancellation = Cancellation()
    previous = {}
    signals = (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
    try:
        # Never raise from a handler: a directory or file may just have been created
        # without its rollback identity having been saved yet.
        for signum in signals:
            if signum is not None and signal.getsignal(signum) != signal.SIG_IGN:
                previous[signum] = signal.signal(signum, cancellation.record)
        try:
            cancellation.checkpoint()
            build(args.content, args.id, args.version, output,
                  read_notes_file(args.notes_file) if args.notes_file else f"Release v{args.version}\n",
                  cancellation=cancellation)
        except PackageInterrupted:
            pass
        except (ValueError, OSError) as error:
            parser.exit(1, str(error) + "\n")
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if cancellation.signum is not None:
        if cancellation.committed:
            report(f"Package completed before interruption; kept at {output}.")
        else:
            report("Packaging interrupted before commit.")
        raise SystemExit(128 + cancellation.signum)


if __name__ == "__main__":
    main()
