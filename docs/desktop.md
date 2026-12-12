# Publish with the existing desktop Steam session

Local publishing defaults to `auto`. It tries Steamworks initialization, verifies that the current account is online, and checks the selected application ID. This detects a usable login rather than assuming a running process or cached credential file proves authentication. Steam must already be running under the same OS user, with a license for the target app and permission to update the existing item. Start or sign into Steam through its own UI when needed; the publisher never reads passwords, login caches, or Steam Guard state.

```sh
python3 desktop.py probe --app-id 108600
python3 folder.py /path/to/content --app-id 123456 --item-id 1234567890 --publish
python3 local.py owner/example-mod v1.2.3 --publish
```

On Windows, use `python` or `py -3.12` instead of `python3`. Folder publishing requires Python 3.12+ and Steam. Release publishing additionally uses your existing GitHub CLI login. No installed game, JDK, compiler, `age`, SteamCMD, or service is needed for the desktop path. A compiler is used only by the development verification fixture.

## Choose a backend

| Selection | Behavior |
| --- | --- |
| `auto` (default) | Try the current desktop Steam session. Stop if unavailable. |
| `desktop` | Explicitly require the current desktop session. |
| `steamcmd` | Explicitly use a separate Linux SteamCMD login, which can replace another session. |

Set `WORKSHOP_BACKEND` to choose a default for local commands, or pass `--backend` to override it. Specifying a SteamCMD directory or username alone does not opt into a second login. `auto` and `desktop` never fall back to SteamCMD. The cloud workflow explicitly selects SteamCMD because GitHub-hosted workers cannot access another computer's desktop session.

## Pinned runtime and offline provisioning

The publisher's Python code uses the Steamworks flat C API through the standard library's `ctypes`. Its native dependency is the Valve Steamworks redistributable carried by the published [`steamworks-sys` 0.13.0 package](https://crates.io/crates/steamworks-sys/0.13.0). This is a third-party distribution of Valve's runtime, not an official Valve download endpoint. The archive URL, SHA256, platform member names, and individual library SHA256 values are pinned in `steam_runtime.py`. The source package is used only as a data archive; no Rust code, build script, or downloaded mod code executes. Rust is not a runtime dependency.

The dependency cache defaults to `.local/runtime` beside the publisher's scripts. `--runtime-dir /path/to/cache` overrides `WORKSHOP_RUNTIME_DIR`. Only the known native member is extracted, and the library hash is checked again before every load. The publisher does not search installed games, `PATH`, or system folders for interchangeable Steam API libraries. It deliberately communicates with the existing system Steam client through the pinned runtime. This is a fixed application dependency with an external Steam service, rather than a fully isolated Steam installation. Valve's downloaded binaries retain Valve's ownership and terms; this repository's MIT license covers its own code.

```sh
python3 desktop.py install-runtime --runtime-dir /path/to/cache
python3 desktop.py probe --app-id 108600 --runtime-dir /path/to/cache --offline
python3 folder.py /path/to/content --app-id 123456 --item-id 1234567890 --publish --offline --runtime-dir /path/to/cache
```

Provision once on a connected machine, then copy that cache alongside the same publisher revision if downloads must be disabled. `--offline` disables runtime downloads; it does not make Workshop uploads possible without an online Steam session. A checksum mismatch stops instead of silently replacing a dependency. Remove the affected runtime cache and provision again to repair corruption.

| OS and Python process | Native runtime |
| --- | --- |
| Windows x64 | `win64/steam_api64.dll` |
| macOS Intel or Apple Silicon | Universal `osx/libsteam_api.dylib` |
| Linux x64 | `linux64/libsteam_api.so` |
| Linux ARM64 | `linuxarm64/libsteam_api.so`; requires a compatible accessible Steam client |

32-bit Python and native Windows ARM64 Python are rejected. An x64 Python process on Windows uses the x64 runtime. Sandboxed Steam installations may require running the publisher in a context that can access their Steam IPC; the publisher does not bypass sandbox restrictions.

## Upload behavior and failures

The native helper runs under the same Python interpreter in a temporary working directory with the selected application ID. It calls `StartItemUpdate`, `SetItemContent`, and `SubmitItemUpdate`, preserving listing metadata and required items. With `--description-file` it also calls `SetItemDescription`; the SteamCMD backend writes the same text into a separate build file next to the checked stage, which stays unchanged. With `folder.py --create` it first calls `CreateItem` once, then sets the tags, visibility and preview with the title, description and content in that item's first update. Otherwise it does not create items. It never signs in, switches accounts, restarts Steam, or launches a game. It waits for Steam's call result, checks the result and returned item ID, and reports a Workshop agreement requirement separately. Raw native output is withheld, and unrelated GitHub and SteamCMD secrets are excluded from the helper's environment.

## Edit a listing without uploading

`desktop.py listing` changes an existing item's title, description, main preview image or required items through the same desktop session, without uploading content:

```sh
python3 desktop.py listing --app-id 108600 --item-id 1234567890 --title "New title" --description-file description.txt --unrequire 987654321 --require 555555555
```

Give any of `--title` (one line of at most 128 bytes), `--description-file`, `--preview IMAGE` (at most 1 MB, sent with `SetItemPreview`), and repeatable `--require ITEM_ID` / `--unrequire ITEM_ID`. Title, description and preview go in one item update (`SetItemTitle`, `SetItemDescription`, `SubmitItemUpdate`) with no `SetItemContent`. Required items change through `RemoveDependency` and then `AddDependency`, one confirmed call result per item; Steam must report the same parent and child for each. The SteamCMD backend has no equivalent, so listing edits are desktop-only.

Listing edits with required-item changes are not atomic. If Steam reports an error and the helper can return its results, the command exits nonzero and lists changes Steam confirmed, the change it could not confirm, and changes it did not attempt. A lost or mismatched reply does not establish whether the change took effect. If the helper is interrupted before it can report, the outcome may be unknown. The publisher does not retry or undo changes; inspect the listing in Steam before trying again.

The parent bounds the helper's lifetime. Cancellation or timeout kills and reaps that helper, not the user's Steam process. A received upload can finish independently of the foreground command. There is no unattended credential refresh or automatic resubmission.

Folder and local release uploads keep their checked content in private directories under `~/.local/share/steam-workshop-publisher/uploads/`. Existing-item folder snapshots use `upload-*`; first uploads use `workshop-create-*` and also keep the exact preview passed to Steam. Local release snapshots use `release-*` and contain the checked `stage` directory. The command tries to remove the snapshot after confirmed success, a dry run, or a failure before handoff. If cleanup fails, a warning names the directory that may still contain temporary files. The warning does not change the upload or validation result; do not repeat a confirmed upload just to remove its snapshot. Once the desktop backend is called, a failure may leave a snapshot even if Steam did not receive the request. If an upload attempt fails, times out, or is interrupted, the command prints the exact snapshot path and retains its files because Steam may still read them after the helper exits. The local release command also reports the exact checked-stage path. Leave a retained snapshot unchanged while the upload is pending. Check the item's update time and Steam's upload status before retrying or removing that directory. A retained snapshot does not establish that Steam accepted an upload or created an item. Before retrying a first upload, check whether Steam already created the item.

First uploads reserve the resolved folder path and, when nonzero, the directory’s device/inode identity. Each exclusive record under `~/.local/share/steam-workshop-publisher/first-publications/` names the same original snapshot, not a copy of the payload. The path protects a package rebuilt in place; a stable directory identity covers alternate spellings. Identity reuse may require manual review. The publisher checks the directory identity from before the first listing read through staging and ID recording. It rechecks the listing and any existing ID after acquiring the reservation. A change to the folder’s change time during staging also stops a first upload on filesystems that report it. Do not move, exchange or rebuild packages while publishing; these checks do not lock out external editors or provide a filesystem transaction. If the two reservations conflict, neither identifies a safe ID to enter. A normal return releases it after the ID is recorded. A reported failure known to precede any helper-launch attempt, including validation or status output, also releases it. After a possible handoff it survives failure or interruption, even if the process exits abruptly. A competing attempt reports recovery details when readable and refuses even if the record is incomplete. This requires cooperating publishers, common local state and a filesystem with atomic exclusive creation. It does not coordinate with other state directories, machines or tools.

For a first upload the helper records the returned `app_id` and `item_id` in `created-item.json` at the snapshot root, **outside** `Contents`, before updating the item. An interrupted command does not write this ID to `workshop.txt`. A confirmed update and a cancellation exit can both be true if the signal arrived after the helper finished. Check [first-upload recovery](agent-quickstart.md) before taking further action.

The folder command waits up to 180 seconds for upload confirmation by default. Pass `--timeout 600` to wait up to ten minutes. The value must be a positive finite number of seconds and applies to the selected desktop or SteamCMD backend. Increasing this wait does not change authentication or automatically retry a submission.

Valve documents [client initialization](https://partner.steamgames.com/doc/api/steam_api), [platform runtimes](https://partner.steamgames.com/doc/sdk/api), and [Workshop updates and results](https://partner.steamgames.com/doc/api/ISteamUGC). A game must expose compatible Workshop publishing and grant the current account the required permissions.

## Verification

The portable suite runs real folder/package commands and compiles a native C boundary fixture with Steamworks-compatible function signatures and callback packing. It covers 64-bit IDs, Unicode arguments, unavailable/offline accounts, application mismatch, denied updates, malformed completion, agreements, disconnects, timeouts, and helper cleanup without contacting Steam. A release journey exercises preparation, staged-byte validation, and default desktop routing with CRLF change notes and GitHub/Steam boundary doubles. Separate checks cover explicit backend selection, absent-runtime failure without SteamCMD fallback, portable paths, and native Windows junction rejection. Reserved-name cases include console devices, superscript port digits, and spaces before extensions; release manifests reject them before extraction. Windows/macOS CI also installs and loads the actual hash-pinned runtime without signing in or submitting content. Linux's full suite retains the existing SteamCMD and cloud fixtures.

A no-upload probe on a real signed-in client establishes local session reuse. It does not prove a live Workshop upload or every supported game, and no real item update is part of the automated tests.
