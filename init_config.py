"""Create publishing settings in a mod's own repository."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import tempfile

from publisher import DEFAULT_APP_ID, Mod, decode_workshop_configuration, validate_mod


def initialize(directory: Path, mod_id: str, item_id: str, app_id: str) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Choose an existing mod repository directory")
    mod = Mod(source="owner/repository", mod_id=mod_id, item_id=item_id,
              app_id=app_id, archive=mod_id + "-{version}.zip")
    validate_mod(mod)
    configuration = asdict(mod)
    del configuration["source"]
    path = directory / "workshop-publisher.json"
    if check_existing(path, configuration):
        return
    # Finish writing and syncing before the final name becomes visible. Keep
    # staging on the same filesystem so installation never falls back to a copy.
    with tempfile.TemporaryDirectory(prefix=".workshop-config-", dir=directory) as temporary:
        staged = Path(temporary) / path.name
        with staged.open("x", encoding="utf-8") as output:
            output.write(json.dumps(configuration, indent=2) + "\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            if os.name == "nt":
                os.rename(staged, path)  # On Windows, rename fails if the destination exists.
            else:
                os.link(staged, path)  # POSIX rename could overwrite a competing initializer.
        except FileExistsError:
            if check_existing(path, configuration):
                return
            # The competing entry disappeared before it could be checked.
            raise ValueError(f"Publishing settings changed during initialization: {path}. Retry after reviewing it.") from None
    # A valid native path must not turn a completed initialization into an encoding failure.
    shown = str(path)
    if encoding := getattr(sys.stdout, "encoding", None):
        shown = shown.encode(encoding, errors="backslashreplace").decode(encoding)
    print(f"Created {shown}. Commit it to the mod repository's default branch before publishing.")


def check_existing(path: Path, configuration: dict[str, str]) -> bool:
    if path.is_symlink():
        raise ValueError("Refusing a configuration symlink")
    try:
        existing = decode_workshop_configuration(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError(f"Invalid JSON in {path}. Review the existing publishing settings before retrying.") from None
    if isinstance(existing, dict):
        existing.setdefault("app_id", DEFAULT_APP_ID)
    if existing != configuration:
        raise ValueError("Publishing settings already exist; review them instead of overwriting another item")
    print("Workshop publishing settings already match")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("mod_id")
    parser.add_argument("item_id")
    parser.add_argument("app_id", nargs="?", default=DEFAULT_APP_ID)
    args = parser.parse_args()
    try:
        initialize(args.directory.expanduser(), args.mod_id, args.item_id, args.app_id)
    except (ValueError, OSError) as error:
        parser.exit(1, str(error) + "\n")
