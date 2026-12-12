"""Use the currently signed-in Steam desktop client. Never sign in or start Steam."""

import argparse
from collections.abc import Callable
from contextlib import ExitStack
import ctypes as C
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from content_files import read_regular
from publisher import (
    MAX_PREVIEW_BYTES, listing_description, listing_tags, listing_title, positive_id, read_description, release_notes,
    write_diagnostic,
)
from steam_runtime import install, runtime_root

RESULT_PREFIX = "WORKSHOP_DESKTOP_RESULT="
HELPER_LOG_TAIL_BYTES = 16 * 1024


class UpdateResult(C.Structure):
    _layout_ = "ms"
    _pack_ = 8 if sys.platform == "win32" else 4
    _fields_ = [("result", C.c_int32), ("legal_required", C.c_bool), ("item_id", C.c_uint64)]


class DependencyResult(C.Structure):
    _layout_ = "ms"
    _pack_ = UpdateResult._pack_
    _fields_ = [("result", C.c_int32), ("item_id", C.c_uint64), ("child_id", C.c_uint64)]


class CreateResult(C.Structure):
    _layout_ = "ms"
    _pack_ = UpdateResult._pack_
    _fields_ = [("result", C.c_int32), ("item_id", C.c_uint64), ("legal_required", C.c_bool)]


class StringArray(C.Structure):
    """SteamParamStringArray_t: the tag list passed to SetItemTags."""
    _fields_ = [("strings", C.POINTER(C.c_char_p)), ("count", C.c_int32)]


# Steam's call-result IDs: CreateItemResult_t, SubmitItemUpdateResult_t, AddUGCDependencyResult_t, RemoveUGCDependencyResult_t.
CREATE_RESULT, SUBMIT_RESULT, ADD_DEPENDENCY_RESULT, REMOVE_DEPENDENCY_RESULT = 3403, 3404, 3412, 3413
# ERemoteStoragePublishedFileVisibility
VISIBILITY = {"public": 0, "friends": 1, "private": 2, "unlisted": 3}
COMMUNITY_FILE = 0  # k_EWorkshopFileTypeCommunity

FAILURES = {2: "Steam reported a general failure", 8: "the app/item parameters or Workshop configuration are invalid",
            9: "the item or content was not found", 15: "the current Steam account lacks permission or a game license",
            16: "Steam timed out", 25: "the Workshop or account limit was exceeded", 33: "Steam could not lock the item"}


class Steam:
    def __init__(self, library: Path, app_id: int):
        self.library = C.CDLL(str(library))
        self.initialized = False
        try:
            if not self.call("SteamAPI_IsSteamRunning", C.c_bool, [])():
                raise RuntimeError("Steam is not running. Start the desktop client and sign in, then retry. No separate login was attempted")
            error = C.create_string_buffer(1024)
            result = self.call("SteamAPI_InitFlat", C.c_int, [C.c_void_p])(error)
            if result != 0:
                raise RuntimeError(f"Steam client initialization failed (code {result}). Check that Steam is updated, runs as the same OS user, and owns the selected app. No separate login was attempted")
            self.initialized = True
            self.user = self.call("SteamAPI_SteamUser_v023", C.c_void_p, [])()
            self.utils = self.call("SteamAPI_SteamUtils_v010", C.c_void_p, [])()
            self.ugc = self.call("SteamAPI_SteamUGC_v021", C.c_void_p, [])()
            if not self.user or not self.utils or not self.ugc:
                raise RuntimeError("The Steam client does not provide the required Workshop interfaces. Update Steam and retry")
            if not self.logged_on():
                raise RuntimeError("Steam is running but its current account is not online. Sign in through Steam and retry. No separate login was attempted")
            if self.call("SteamAPI_ISteamUtils_GetAppID", C.c_uint32, [C.c_void_p])(self.utils) != app_id:
                raise RuntimeError("Steam initialized a different application ID; refusing to publish")
        except BaseException:
            self.close()
            raise

    def call(self, name, result, arguments):
        function = getattr(self.library, name)
        function.restype, function.argtypes = result, arguments
        return function

    def close(self):
        if self.initialized:
            self.call("SteamAPI_Shutdown", None, [])()
            self.initialized = False

    def logged_on(self):
        return self.call("SteamAPI_ISteamUser_BLoggedOn", C.c_bool, [C.c_void_p])(self.user)

    def wait(self, call: int, result: C.Structure, callback: int, timeout: float, what: str):
        """Wait for one Steam call result, then return it. Never reports success on its own."""
        completed = self.call("SteamAPI_ISteamUtils_IsAPICallCompleted", C.c_bool,
                              [C.c_void_p, C.c_uint64, C.POINTER(C.c_bool)])
        get_result = self.call("SteamAPI_ISteamUtils_GetAPICallResult", C.c_bool,
                               [C.c_void_p, C.c_uint64, C.c_void_p, C.c_int, C.c_int, C.POINTER(C.c_bool)])
        callbacks = self.call("SteamAPI_RunCallbacks", None, [])
        failed = C.c_bool()
        deadline = time.monotonic() + timeout
        while not completed(self.utils, call, C.byref(failed)):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Steam {what} timed out. Check the existing item before retrying")
            callbacks()
            if not self.logged_on():
                raise RuntimeError(f"Steam went offline during the {what}. Check the existing item before retrying")
            time.sleep(0.1)
        received = get_result(self.utils, call, C.byref(result), C.sizeof(result), callback, C.byref(failed))
        if not received or failed.value:
            raise RuntimeError(f"Steam did not return a valid Workshop {what} result. Check the existing item before retrying")
        if result.result != 1:
            reason = FAILURES.get(result.result, "Steam rejected the request")
            raise RuntimeError(f"Workshop {what} failed (result {result.result}): {reason}")
        return result

    def create(self, app_id: int, timeout: float) -> int:
        """Create one new, empty Workshop item and return its ID. Called at most once per run."""
        call = self.call("SteamAPI_ISteamUGC_CreateItem", C.c_uint64,
                         [C.c_void_p, C.c_uint32, C.c_int])(self.ugc, app_id, COMMUNITY_FILE)
        if call == 0:
            raise RuntimeError("Steam refused to create a Workshop item")
        result = self.wait(call, CreateResult(), CREATE_RESULT, timeout, "item creation")
        if result.item_id == 0:
            raise RuntimeError("Steam reported no new item ID. Check the account's Workshop items before retrying")
        return result.item_id

    def upload(self, app_id: int, item_id: int, content: Path | None, notes: str, timeout: float,
               description: str | None = None, title: str | None = None, tags: list[str] | None = None,
               visibility: str | None = None, preview: Path | None = None):
        """One item update. Without content it changes only the given listing fields."""
        handle = self.call("SteamAPI_ISteamUGC_StartItemUpdate", C.c_uint64,
                           [C.c_void_p, C.c_uint32, C.c_uint64])(self.ugc, app_id, item_id)
        if handle in (0, 2**64 - 1):
            raise RuntimeError("Steam refused the Workshop update handle. Check the app and existing item IDs")
        if content is not None and not self.call("SteamAPI_ISteamUGC_SetItemContent", C.c_bool,
                [C.c_void_p, C.c_uint64, C.c_char_p])(self.ugc, handle, str(content).encode("utf-8")):
            raise RuntimeError("Steam refused the content folder")
        if title is not None and not self.call("SteamAPI_ISteamUGC_SetItemTitle", C.c_bool,
                [C.c_void_p, C.c_uint64, C.c_char_p])(self.ugc, handle, title.encode("utf-8")):
            raise RuntimeError("Steam refused the Workshop title")
        if description is not None and not self.call("SteamAPI_ISteamUGC_SetItemDescription", C.c_bool,
                [C.c_void_p, C.c_uint64, C.c_char_p])(self.ugc, handle, description.encode("utf-8")):
            raise RuntimeError("Steam refused the Workshop description")
        if tags is not None:
            encoded = [tag.encode("utf-8") for tag in tags]
            array = (C.c_char_p * max(1, len(encoded)))(*encoded)
            strings = StringArray(C.cast(array, C.POINTER(C.c_char_p)), len(encoded))
            if not self.call("SteamAPI_ISteamUGC_SetItemTags", C.c_bool,
                    [C.c_void_p, C.c_uint64, C.POINTER(StringArray), C.c_bool])(self.ugc, handle, C.byref(strings), False):
                raise RuntimeError("Steam refused the Workshop tags")
        if visibility is not None and not self.call("SteamAPI_ISteamUGC_SetItemVisibility", C.c_bool,
                [C.c_void_p, C.c_uint64, C.c_int])(self.ugc, handle, VISIBILITY[visibility]):
            raise RuntimeError("Steam refused the Workshop visibility")
        if preview is not None and not self.call("SteamAPI_ISteamUGC_SetItemPreview", C.c_bool,
                [C.c_void_p, C.c_uint64, C.c_char_p])(self.ugc, handle, str(preview).encode("utf-8")):
            raise RuntimeError("Steam refused the preview image")
        call = self.call("SteamAPI_ISteamUGC_SubmitItemUpdate", C.c_uint64,
                         [C.c_void_p, C.c_uint64, C.c_char_p])(self.ugc, handle, notes.encode("utf-8"))
        if call == 0:
            raise RuntimeError("Steam refused the Workshop upload request")
        result = self.wait(call, UpdateResult(), SUBMIT_RESULT, timeout, "upload")
        if result.item_id != item_id:
            raise RuntimeError("Steam confirmed a different item ID; inspect Workshop before retrying")
        if result.legal_required:
            raise RuntimeError("Steam received the update but requires the current account to accept the Workshop agreement at https://steamcommunity.com/sharedfiles/workshoplegalagreement")

    def dependency(self, item_id: int, child_id: int, add: bool, timeout: float):
        """Add or remove one required item, and confirm Steam changed that exact pair."""
        name = "SteamAPI_ISteamUGC_AddDependency" if add else "SteamAPI_ISteamUGC_RemoveDependency"
        call = self.call(name, C.c_uint64, [C.c_void_p, C.c_uint64, C.c_uint64])(self.ugc, item_id, child_id)
        if call == 0:
            raise RuntimeError("Steam refused the required-item change")
        what = "required-item " + ("addition" if add else "removal")
        result = self.wait(call, DependencyResult(), ADD_DEPENDENCY_RESULT if add else REMOVE_DEPENDENCY_RESULT, timeout, what)
        if (result.item_id, result.child_id) != (item_id, child_id):
            raise RuntimeError("Steam confirmed a different required-item change; inspect Workshop before retrying")


class WorkshopChangeError(RuntimeError):
    """A listing mutation was attempted, but not all changes were confirmed."""


def planned_changes(content, title, description, require, unrequire, preview=None):
    fields = [name for name, value in (("content", content), ("title", title), ("description", description),
                                       ("preview", preview)) if value is not None]
    if fields:
        yield (" and ".join(fields), None, None)
    for add, children in ((False, unrequire), (True, require)):
        verb = "add" if add else "remove"
        for child in children:
            yield (f"{verb} required item {child}", add, child)


def checked_preview(preview: Path) -> Path:
    preview = preview.resolve(strict=True)
    size = preview.stat().st_size if preview.is_file() else None
    if size is None or size > MAX_PREVIEW_BYTES:
        raise ValueError("The preview must be an image file of at most 1 MB")
    if size == 0:
        raise ValueError("The preview image file is empty")
    return preview


def read_helper_result(log, require, unrequire):
    # Preserve native-log headroom plus the validated ASCII IDs, JSON quotes and separators.
    limit = HELPER_LOG_TAIL_BYTES + sum(
        len(child) + 4 for children in (require, unrequire) for child in children
    )
    log.seek(0, os.SEEK_END)
    log.seek(max(0, log.tell() - limit))
    messages = [line.removeprefix(RESULT_PREFIX) for line in log.read(limit).decode("utf-8", errors="replace").splitlines()
                if line.startswith(RESULT_PREFIX)]
    if len(messages) != 1:
        raise RuntimeError("Desktop Steam helper failed without a valid result. No SteamCMD fallback was attempted")
    return json.loads(messages[0])


def optional_helper_result(log, require=(), unrequire=()):
    """Recovery must survive a killed worker, a partial result, or an unreadable log."""
    try:
        result = read_helper_result(log, require, unrequire)
    except (OSError, RuntimeError, ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def report_listing_cancellation(log, returncode, *, app_id, item_id, listing, require, unrequire):
    result = optional_helper_result(log, require, unrequire) if returncode == 0 else {}
    confirmed = (result.get("ok") is True
                 and result.get("backend") == "desktop" and result.get("app_id") == app_id
                 and result.get("item_id") == item_id and result.get("uploaded") is False
                 and result.get("listing") is listing and result.get("require") == require
                 and result.get("unrequire") == unrequire)
    status = ("Steam confirmed all requested listing changes." if confirmed
              else "Steam may have applied some or all of the listing changes.")
    write_diagnostic(f"Workshop item {item_id} listing interrupted. {status} Check the item in Steam before retrying.")


def creation_marker(app_id: str, item_id: str) -> bytes:
    return json.dumps({"app_id": app_id, "item_id": item_id}).encode("ascii")


def creation_outcome(log, returncode, receipt: Path, app_id: str):
    """The ID is known before the upload starts. Only a matching final result confirms the upload."""
    result = optional_helper_result(log)
    complete = (returncode == 0 and result.get("ok") is True and result.get("backend") == "desktop"
                and result.get("app_id") == app_id and result.get("uploaded") is True
                and result.get("listing") is True and result.get("require") == [] and result.get("unrequire") == [])
    created = None
    try:
        raw = read_regular(receipt, 128)
        marker = json.loads(raw)
        if isinstance(marker, dict) and raw == creation_marker(app_id, marker.get("item_id")):
            created = positive_id(marker.get("item_id"), 64, "Created item")
    except (OSError, ValueError):
        pass  # The worker may have stopped before it could record the ID.
    if not created and (complete or result.get("ok") is False):
        # The terminal result may be all we have, e.g. if writing the marker failed.
        try:
            created = positive_id(result.get("item_id" if complete else "created_item_id"), 64, "Created item")
        except ValueError:
            pass
    confirmed = complete and created and result.get("item_id") == created
    failure = None
    if not confirmed:
        failure = (result.get("error") if result.get("ok") is False else None) or (
            "Desktop Steam helper exited without a matching result.")

    if created:
        status = "Steam confirmed its first update." if confirmed else "Its first update was not confirmed."
        recovery = (f"Workshop item {created} was created. {status} Reference for this attempt: id={created}. "
                    "Verify the original package and item in Steam before editing workshop.txt. "
                    "Update only a verified match without --create instead of creating another.")
    else:
        recovery = ("No new Workshop item ID was confirmed. Steam may still have created an item. "
                    "Check the account's Workshop items before trying --create again.")
    return result, failure, recovery


def run(app_id: str, *, content: Path | None = None, item_id: str | None = None, notes: str = "",
        runtime: Path | None = None, offline: bool = False, timeout: float = 180, description: str | None = None,
        title: str | None = None, require: tuple[str, ...] = (), unrequire: tuple[str, ...] = (),
        create: bool = False, tags: list[str] | None = None, visibility: str | None = None,
        preview: Path | None = None, creation_receipt: Path | None = None,
        on_create_not_started: Callable[[], None] | None = None) -> dict:
    launch_attempted = False
    cancelled = None
    previous, process = {}, None

    def cancel(signum, _frame):
        nonlocal cancelled
        cancelled = cancelled or signum

    try:
        app_id = positive_id(app_id, 32, "Steam application")
        if create:
            if item_id is not None or require or unrequire:
                raise ValueError("Creating an item takes no existing item ID or required-item changes")
            if content is None or title is None or description is None:
                raise ValueError("Creating an item needs content, a title and a description")
            tags = listing_tags(tags or [])
            if visibility not in VISIBILITY:
                raise ValueError("Visibility must be public, friends, private or unlisted")
            if preview is not None:
                preview = checked_preview(preview)
        elif tags is not None or visibility is not None:
            raise ValueError("Tags and visibility are set only when creating an item")
        if preview is not None and not create:
            preview = checked_preview(preview)
        if title is not None:
            title = listing_title(title)
        require = [positive_id(child, 64, "Required items") for child in require]
        unrequire = [positive_id(child, 64, "Required items") for child in unrequire]
        if set(require) & set(unrequire):
            raise ValueError("An item cannot be both added and removed as required")
        listing = title is not None or description is not None or preview is not None
        if not create and (content is not None or listing or require or unrequire):
            item_id = positive_id(item_id, 64, "Workshop updates")
        if content is not None:
            content = content.resolve(strict=True)
            if not content.is_dir():
                raise ValueError("Choose an existing content directory")
        notes = release_notes(notes.encode("utf-8"))
        if description is not None:
            description = listing_description(description.encode("utf-8"))
        root = runtime_root(runtime)
        install(root, offline=offline)
        for signum in (signal.SIGINT, signal.SIGTERM, *([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])):
            previous[signum] = signal.signal(signum, cancel)
        with tempfile.TemporaryDirectory(prefix="workshop-desktop-") as temporary, tempfile.TemporaryFile() as log, ExitStack() as cleanup:
            work = Path(temporary)
            (work / "steam_appid.txt").write_text(app_id, encoding="ascii")
            request = work / "request.json"
            if create:
                creation_receipt = (creation_receipt or work / "created-item.json").absolute()
                if os.path.lexists(creation_receipt):
                    raise ValueError("A creation receipt already exists; check the Workshop item before retrying")
            request.write_text(json.dumps({"app_id": app_id, "item_id": item_id,
                "content": str(content) if content is not None else None, "notes": notes, "timeout": timeout,
                "description": description, "title": title, "require": require, "unrequire": unrequire,
                "create": create, "tags": tags, "visibility": visibility,
                "creation_receipt": str(creation_receipt) if create else None,
                "preview": str(preview) if preview is not None else None}), encoding="utf-8")
            env = {key: value for key, value in os.environ.items() if key not in {
                "GH_TOKEN", "GITHUB_TOKEN", "SOURCE_RELEASES_TOKEN", "STEAM_SESSION_KEY", "STEAM_USERNAME",
                "STEAM_CONFIG_VDF", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"}}
            env.update(SteamAppId=app_id, SteamGameId=app_id)
            if cancelled is None:
                command = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "_worker",
                           "--request", str(request), "--runtime-dir", str(root)]
                # From this point on, even a failed launch may have reached the helper.
                launch_attempted = True
                process = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT)
                def reap_helper():
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                cleanup.callback(reap_helper)
                # Creating waits for two Steam results: the new item, then its first update.
                timed_out = False
                deadline = time.monotonic() + timeout * (2 if create else 1) + 5
                while cancelled is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        returncode = process.wait(timeout=min(remaining, 0.1))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if create:
                    cleanup.close()  # No more writes to either receipt, even on cancellation or timeout.
                    result, failure, recovery = creation_outcome(log, process.poll(), creation_receipt, app_id)
                    # A signal can also arrive while reading the final receipt.
                    if cancelled is not None:
                        write_diagnostic(f"Workshop creation interrupted. {recovery}")
                        raise SystemExit(128 + cancelled)
                    if timed_out:
                        failure = "Desktop Steam helper timed out."
                    if failure:
                        raise RuntimeError(f"{failure}\n{recovery}")
                    return result
                if timed_out:
                    raise RuntimeError("Desktop Steam helper timed out; inspect the existing item before retrying an upload")
            if cancelled is not None:
                if create:
                    write_diagnostic("Workshop creation interrupted before the helper started. No request was sent.")
                elif process is not None and content is None and (listing or require or unrequire):
                    cleanup.close()  # Inspect the receipt only once the helper can no longer write it.
                    report_listing_cancellation(log, process.poll(), app_id=app_id, item_id=item_id,
                                                listing=listing, require=require, unrequire=unrequire)
                raise SystemExit(128 + cancelled)
            result = read_helper_result(log, require, unrequire)
            if returncode != 0 or not result.get("ok"):
                error = result.get("error", "Desktop Steam failed. No SteamCMD fallback was attempted")
                if require or unrequire:
                    labels = [label for label, _, _ in planned_changes(content, title, description, require, unrequire, preview)]
                    count = result.get("confirmed_changes")
                    if type(count) is int and 0 <= count < len(labels):
                        confirmed = ", ".join(labels[:count]) or "none"
                        remaining = ", ".join(labels[count + 1:]) or "none"
                        raise WorkshopChangeError(
                            f"Workshop item {item_id} update incomplete.\n"
                            f"Confirmed: {confirmed}\n"
                            f"Not confirmed: {labels[count]} ({error})\n"
                            f"Not attempted: {remaining}\n"
                            "Check the item in Steam before retrying."
                        )
                raise RuntimeError(error)
            return result
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if create and not launch_attempted and on_create_not_started is not None:
            on_create_not_started()


def worker(request: Path, runtime: Path):
    steam = None
    confirmed_changes = None
    created = None
    try:
        data = json.loads(request.read_text(encoding="utf-8"))
        app_id = int(positive_id(data["app_id"], 32, "Steam application"))
        steam = Steam(install(runtime, offline=True), app_id)
        content, title, description = data["content"], data.get("title"), data.get("description")
        changes = {"require": data.get("require") or [], "unrequire": data.get("unrequire") or []}
        if data.get("create"):
            created = steam.create(app_id, data["timeout"])
            # Separate from native output, the content being uploaded and the author's workshop.txt.
            # Close before starting the upload so the parent can recover the ID even if it has to kill us.
            with Path(data["creation_receipt"]).open("xb") as marker:
                marker.write(creation_marker(str(app_id), str(created)))
            steam.upload(app_id, created, Path(content), data["notes"], data["timeout"], description, title,
                         data["tags"], data["visibility"], Path(data["preview"]) if data.get("preview") else None)
            result = {"ok": True, "backend": "desktop", "app_id": str(app_id), "uploaded": True, "listing": True,
                      "item_id": str(created), **changes}
            print(RESULT_PREFIX + json.dumps(result), flush=True)
            return 0
        preview = Path(data["preview"]) if data.get("preview") else None
        listing = title is not None or description is not None or preview is not None
        if content is not None or listing or changes["require"] or changes["unrequire"]:
            item_id = int(positive_id(data["item_id"], 64, "Workshop updates"))
            confirmed_changes = 0
            for _, add, child in planned_changes(content, title, description, preview=preview, **changes):
                if add is None:
                    steam.upload(app_id, item_id, Path(content) if content is not None else None, data["notes"],
                                 data["timeout"], description, title, preview=preview)
                else:
                    steam.dependency(item_id, int(child), add, data["timeout"])
                confirmed_changes += 1
        result = {"ok": True, "backend": "desktop", "app_id": str(app_id), "uploaded": content is not None,
                  "listing": listing, **changes}
        if content is None and confirmed_changes is not None:
            result["item_id"] = str(item_id)
        code = 0
    except (ValueError, OSError, RuntimeError, AttributeError) as error:
        result, code = {"ok": False, "error": str(error), "confirmed_changes": confirmed_changes,
                        "created_item_id": str(created) if created else None}, 1
    finally:
        if steam is not None:
            steam.close()
    print(RESULT_PREFIX + json.dumps(result), flush=True)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(
        dest="command", required=True, metavar="{probe,install-runtime,listing}"
    )
    probe = commands.add_parser("probe", help="Detect a usable existing login without uploading")
    probe.add_argument("--app-id", required=True)
    probe.add_argument("--offline", action="store_true", help="Use only the cached runtime; Steam itself must still be online")
    setup = commands.add_parser("install-runtime", help="Cache the pinned runtime without accessing Steam")
    listing = commands.add_parser("listing", help="Change an existing item's title, description or required items without uploading content")
    listing.add_argument("--app-id", required=True)
    listing.add_argument("--item-id", required=True)
    listing.add_argument("--title", help="Replacement title, one line of at most 128 bytes")
    listing.add_argument("--description-file", type=Path, help="UTF-8 text that replaces the description")
    listing.add_argument("--preview", type=Path, help="Nonempty image of at most 1 MB that replaces the main preview image")
    listing.add_argument("--require", action="append", default=[], metavar="ITEM_ID", help="Add a required Workshop item; repeatable")
    listing.add_argument("--unrequire", action="append", default=[], metavar="ITEM_ID", help="Remove a required Workshop item; repeatable")
    listing.add_argument("--offline", action="store_true", help="Use only the cached runtime; Steam itself must still be online")
    # Register the internal command without creating a help entry.
    internal = commands.add_parser("_worker")
    internal.add_argument("--request", type=Path, required=True)
    for command in (probe, setup, listing, internal):
        command.add_argument("--runtime-dir", type=Path)
    args = parser.parse_args()
    if args.command == "_worker":
        raise SystemExit(worker(args.request, runtime_root(args.runtime_dir)))
    try:
        if args.command == "install-runtime":
            print(install(runtime_root(args.runtime_dir)))
        elif args.command == "listing":
            description = read_description(args.description_file)
            if args.title is None and description is None and args.preview is None and not args.require and not args.unrequire:
                parser.error("listing needs --title, --description-file, --preview, --require or --unrequire")
            result = run(args.app_id, item_id=args.item_id, runtime=args.runtime_dir, offline=args.offline,
                         description=description, title=args.title, require=tuple(args.require), unrequire=tuple(args.unrequire),
                         preview=args.preview)
            changed = [name for name, done in (("title", args.title is not None), ("description", description is not None),
                                               ("preview", args.preview is not None)) if done]
            changed += [f"required +{child}" for child in result["require"]] + [f"required -{child}" for child in result["unrequire"]]
            print(f"Updated Workshop item {args.item_id}: {', '.join(changed)}. No content was uploaded")
        else:
            run(args.app_id, runtime=args.runtime_dir, offline=args.offline)
            print(f"Desktop Steam is online and ready for app {args.app_id}. No upload or separate login was attempted")
    except WorkshopChangeError as error:
        parser.exit(1, f"{error}\n")
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Desktop Steam unavailable: {error}\n")


if __name__ == "__main__":
    main()
