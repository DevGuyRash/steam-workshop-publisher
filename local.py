"""Validate or publish a release in the foreground."""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

from publisher import add_backend_arguments, add_description_argument, read_description, upload
from content_files import regular_stat
from folder import UPLOAD_ROOT, cleanup_stage
from session import LOCAL_ROOT


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("tag")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--steamcmd-dir", type=Path, default=LOCAL_ROOT)
    parser.add_argument("--username")
    add_description_argument(parser)
    add_backend_arguments(parser)
    args = parser.parse_args()
    try:
        description = read_description(args.description_file)
    except (ValueError, OSError) as error:
        parser.exit(1, f"Publisher stopped: {error}\n")
    root = Path(__file__).resolve().parent
    try:
        if args.publish:
            UPLOAD_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
            regular_stat(UPLOAD_ROOT)
            UPLOAD_ROOT.chmod(0o700)
            work = Path(tempfile.mkdtemp(prefix="release-", dir=UPLOAD_ROOT))
        else:
            work = Path(tempfile.mkdtemp(prefix="workshop-release-"))
    except (OSError, ValueError) as error:
        location = f" under {UPLOAD_ROOT}" if args.publish else ""
        parser.exit(1, f"Publisher stopped: could not create the release staging directory{location}: {error}\n")
    retained = False
    try:
        stage = work / "stage"
        try:
            subprocess.run([sys.executable, str(root / "publisher.py"), "prepare", "--source", args.source,
                            "--tag", args.tag, "--out", str(stage)], check=True)
        except subprocess.CalledProcessError as error:
            # Prepare has already written its diagnostic to the inherited stderr.
            if error.returncode < 0:
                signal = -error.returncode
                parser.exit(128 + signal, f"Publisher stopped: release preparation was terminated by signal {signal}\n")
            parser.exit(error.returncode)
        if args.publish:
            print(f"Upload snapshot: {work}", flush=True)
            retained = True
            try:
                upload(stage, args.steamcmd_dir, args.username, backend=args.backend,
                       runtime_dir=args.runtime_dir, offline=args.offline, description=description)
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                parser.exit(1, f"Publisher stopped: {error}\n")
            retained = False
    finally:
        if retained:
            print(f"Upload snapshot retained at {work}. Checked release stage: {work / 'stage'}. "
                  "Steam may still be reading these files. Check the Workshop item and upload status "
                  "before retrying or removing this directory.", file=sys.stderr, flush=True)
        else:
            cleanup_stage(work)


if __name__ == "__main__":
    main()
