# Publish another mod with the shared publisher

Use this guide from the shared publisher checkout. Supply that checkout or repository URL to the agent along with the mod's packaged content and existing Workshop item ID. The publisher needs no code changes or central registration for another mod.

The tool updates existing Workshop items, and can create the first item for a Project Zomboid Workshop folder through desktop Steam (see below). For other games, create the first item through the game's supported uploader. The active Steam account needs the target game license and permission to update that item.

## Create a Zomboid item

When `workshop.txt` has no `id=` yet, validate the listing and content, then create the item:

```sh
python3 folder.py "/path/to/Workshop/ExampleMod" --create --dry-run
python3 folder.py "/path/to/Workshop/ExampleMod" --create --publish --backend desktop
```

The listing comes from `workshop.txt` (one `title=`, the `description=` lines, `tags=` separated by `;`, and `visibility=public`, `friendsOnly`, `private` or `unlisted`) and `preview.png` of at most 1 MB. Creation calls `CreateItem` once, then one update sets the listing, preview and content. On success the new `id=` is written after `version=`, so later runs update the item instead. If an editor already saved that same ID during upload, the publisher leaves the file unchanged. If Steam confirms the first upload but the ID cannot be saved locally, the command reports the confirmed item and its URL. Review the existing file rather than appending a second ID. If you choose the newly created item, set exactly one `id=` to that ID and use the normal update command without `--create`. Creation refuses a folder that already has `id=` before contacting Steam.

**Run one first upload per folder.** Publishers using the same local state reserve the resolved Workshop folder before calling the desktop helper. A competing `--create --publish` stops. Validation alone does not take a reservation or check whether another upload is running. Where directory identity is available, it is reserved as well, so alternate spellings on the same volume cannot independently claim the same directory. Separate state directories, copies on other paths and machines are not coordinated.

**If creation is interrupted, check the account's Workshop items and upload status before retrying.** Steam can create an empty item before it accepts the first update. Look for the new ID in the diagnostic or in `created-item.json` in the retained snapshot. This file records creation, not a successful upload. No ID does **not** mean no item was created.

**Verify the original package before entering an ID.** Never infer a match just because a folder name or path matches. If the path and directory reservations disagree, stop and reconcile both original uploads against the account. Do not assign either ID from those records.

If the item is a verified match, keep exactly one `id=<that item ID>` in `workshop.txt`. Do not repeat `--create`. If the content still needs uploading, use the existing-item command below. Check the listing, tags, visibility and preview separately: a normal content upload doesn't repeat the initial listing setup.

The reservation files printed after an unresolved attempt are outside the upload snapshot. They do not expire: a stopped process, missing receipt or missing snapshot is **not** proof that no request reached Steam. A confirmed upload with a failed local ID write can leave a reservation naming that item even after the snapshot is cleaned up. An ordinary existing-item update does not need the reservation cleared. Only if the original publisher and its helper have both stopped **and** you have verified there is no item or pending request should you move aside the reservation files for that attempt before a deliberate new attempt. If unsure, stop.

## Use a local folder

Local folder publishing requires Python 3.12+, packaged content, and the Steam desktop client running and signed in under the same OS user. The native Steamworks runtime downloads automatically on first use and stays in the publisher's cache. This path needs no GitHub token, release assets, configuration file, SteamCMD setup, compiler, or service.

Run the following commands from the publisher checkout. On Windows, use `python` or `py -3.12` instead of `python3`. Replace the example paths with the mod's real packaged directory.

1. For a Zomboid Workshop folder containing `Contents` and an existing `id=` in `workshop.txt`, validate the content and item mapping.

   ```sh
   python3 folder.py "/path/to/Workshop/ExampleMod" --dry-run
   ```

   Expect `Validated ... files` with application ID `108600` and the existing item ID. Validation does not connect to Steam or upload anything.

2. Probe the current session for the game's application ID.

   ```sh
   python3 desktop.py probe --app-id 108600
   ```

   Expect `Desktop Steam is online and ready`. This does not upload content or open a separate login. If Steam is unavailable, resolve the reported condition in the Steam client.

3. When the user's task includes publishing, update the existing item.

   ```sh
   python3 folder.py "/path/to/Workshop/ExampleMod" --publish --backend desktop
   ```

   Expect `Published content to existing Workshop item ...` only after Steam confirms that item. Check its update time and change notes. If submission times out or is interrupted, inspect the item before retrying.

For a plain content folder, supply the real application and existing item IDs explicitly. This works for other games with compatible Workshop publishing.

```sh
python3 folder.py "/path/to/content" --app-id 123456 --item-id 1234567890 --dry-run
python3 desktop.py probe --app-id 123456
python3 folder.py "/path/to/content" --app-id 123456 --item-id 1234567890 --publish --backend desktop
```

Replace both example IDs. `--notes-file /path/to/notes.txt` adds change notes to a folder upload. `--description-file /path/to/description.txt` replaces the item's description, for folder and release uploads alike; without it the description is kept. It takes UTF-8 text of at most 8000 bytes, with the same control-character rules as change notes, and Steam's BBCode. To change only an existing item's title, description, main preview image (`--preview`, at most 1 MB) or required items, use `python3 desktop.py listing` (see the [desktop guide](desktop.md)); it uploads no content. Package only the intended Workshop files; repository metadata, credentials, saves, and downloaded dependencies belong outside that folder.

Change notes must be valid UTF-8, at most 65,536 bytes before newline normalization, with no unsupported control characters (tabs and newlines are allowed). CRLF and CR line endings are normalized to LF after the size check. This is the publisher’s shared input contract for release and folder uploads, including explicitly selected SteamCMD uploads, not a claim about Steam API limits. Folder validation rejects invalid notes before creating or copying an upload snapshot.

Folder uploads wait up to 180 seconds for confirmation. Add `--timeout 600` when a longer wait is needed. If a backend attempt fails or is interrupted, the publisher retains a private content snapshot and prints its exact path. Keep those files until Steam's upload status is settled, and inspect the existing item before retrying. See [upload behavior and failures](desktop.md#upload-behavior-and-failures) for cleanup details.

## Keep desktop Steam as the local default

With no override, local uploads use `auto`, which tries the current desktop session and stops if it is unavailable. It never falls back to SteamCMD. An explicit `--backend` overrides `WORKSHOP_BACKEND`. The commands above pin `desktop` so an inherited environment setting cannot request a separate login.

Keep Steam running and signed in through its own UI. The publisher does not start Steam, switch accounts, or collect login credentials. A first-use dependency download is separate from authentication. For a pre-provisioned runtime, use `--runtime-dir` or `WORKSHOP_RUNTIME_DIR`, and add `--offline` to prevent runtime downloads. See [desktop publishing](desktop.md) for supported platforms and sandbox limits.

## Use checked GitHub releases when needed

Choose the release path when the mod already distributes versioned assets or needs cloud publishing. Follow [source configuration and release setup](setup.md#configure-a-mod-in-its-own-repository). Keep `workshop-publisher.json` in the mod's source repository; the shared publisher stays unchanged.

After the source release contains its archive, manifest, and notes, validate it and publish locally with the same desktop session.

```sh
python3 local.py owner/example-mod v1.2.3
python3 local.py owner/example-mod v1.2.3 --publish --backend desktop
```

Replace the source repository and tag. Validation reports the configured Steam app and item IDs without checking them with Steam. This route uses your existing GitHub CLI login. Local folder publishing does not need this setup.

The local release command also retains and reports its checked stage after an uncertain upload attempt. Keep that snapshot unchanged until Steam's upload status is settled. See [upload behavior and failures](desktop.md#upload-behavior-and-failures) for cleanup details.

GitHub-hosted publishing uses a separate SteamCMD session. Configure that path only when the user requests headless or cloud publishing, following [cloud setup](setup.md#enable-the-cloud-publisher). Public source repositories need no extra source token. Private sources need the documented cloud read credential. Neither path requires per-mod code in this publisher.

See [fresh agent handoff verification](handoff-verification.md) for the exercised workflows and their limits. The trials cover preparation without publishing; live item updates remain outside that verification scope.
