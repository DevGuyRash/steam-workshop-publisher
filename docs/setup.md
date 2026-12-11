# Set up local and GitHub Workshop publishing

Use this guide for an existing Steam Workshop item. Each mod owns its configuration and release assets. The shared publisher accepts a source repository and stable tag, so it needs no permanent mod registrations.

For the shortest local path or an agent handoff, follow the [agent quickstart](agent-quickstart.md). Use the release and cloud sections below when those distribution paths are needed.

## Publish a local content folder

1. Install Python 3.12+ and sign in through the desktop Steam client. Local folder publishing works on Windows x64, macOS Intel/Apple Silicon, and Linux x64/ARM64 with an accessible compatible Steam client. On Windows, replace `python3` with `python` or `py -3.12` in the commands below. `just` recipes are optional POSIX-shell shortcuts; direct Python commands are the portable interface.
2. Clone the shared publisher and enter its checkout.
3. Run `python3 folder.py /path/to/content --app-id <application-id> --item-id <existing-item-id>` to validate without uploading. For a Zomboid Workshop root containing `Contents` and `workshop.txt`, use `python3 folder.py /path/to/Workshop/ExampleMod` without either ID.
4. Optionally run `python3 desktop.py probe --app-id <application-id>` to detect a usable current login without uploading. First use downloads a hash-pinned Steamworks redistributable into the publisher's `.local/runtime` directory. It does not use a game's libraries or read account credential files.
5. Add `--publish` to the folder command. The default `auto` backend connects to the current Steam account. If it is unavailable, the command stops and explains what to do. It never starts a second login or silently selects SteamCMD. Check the existing item's update time and change notes after a successful upload.

No GitHub login is needed for folder publishing. Commands run in the foreground and install no service. `--backend desktop` explicitly selects the current session. `WORKSHOP_BACKEND` can set a default, overridden by the flag. `--runtime-dir` overrides `WORKSHOP_RUNTIME_DIR`; `--offline` prevents runtime downloads while still requiring Steam to be online. See [desktop publishing](desktop.md) for details.

For explicit local SteamCMD publishing on Linux, install its 32-bit runtime (Ubuntu `lib32gcc-s1`) and run `just login` in your own terminal. Enter your Steam account login username, then your Steam password and Steam Guard response directly into SteamCMD. GitHub credentials are not involved. Add `--backend steamcmd --publish` to the folder command. This separate login can replace another Steam session. The dedicated installation lives under `~/.local/share/steam-workshop-publisher/steamcmd`, with its isolated login state below `Steam/config/config.vdf`. Cloud restore uses that same layout. Keep it private and outside Git.

Desktop cancellation and timeouts terminate and reap only the publisher's native helper, leaving the existing Steam client running. The SteamCMD backend stops its owned process group on Ctrl+C, SIGTERM, or SIGHUP. Steam may already have received an upload before cancellation; inspect the existing item before retrying. Folder and local release uploads retain and report their checked snapshots after an uncertain upload attempt. See [upload behavior and failures](desktop.md#upload-behavior-and-failures) before removing those files. Authentication errors fail without exposing raw native logs.

## Configure a mod in its own repository

1. Create the initial Workshop item through the game's supported uploader. Record its existing positive item ID. Configure its listing, visibility, and required items there.
2. From the publisher checkout, run `just init /path/to/mod-repository ExampleMod <item-id>`. Append another game's application ID when needed; the default is Zomboid's `108600`.
3. Review and commit `workshop-publisher.json` to the mod repository's default branch. Keep this file in the mod repository, outside packaged content.

Initialization writes the complete file before installing it, and never replaces an existing configuration. If a first write fails, fix the reported filesystem problem and rerun the same command. If an existing file is invalid or belongs to another item, review it before retrying. On Linux and macOS, initialize in a checkout on a filesystem that supports hard links.

List each setting once. If repeated entries disagree, review the intended value before removing the other entry. The publisher does not choose between them.

The configuration has this shape.

```json
{
  "mod_id": "ExampleMod",
  "item_id": "1234567890",
  "app_id": "108600",
  "archive": "ExampleMod-{version}.zip"
}
```

`app_id` can be omitted from an existing config and defaults to Zomboid's `108600`. Initialization still writes it explicitly for new configs and leaves matching existing files unchanged.

The workflow input selects the source repository. Configuration cannot redirect that source. The default branch owns the current item mapping; release tags own the packaged content. The publisher rechecks the configuration and latest stable release before upload. It never creates another item when authentication or an update fails.

## Prepare a source release

1. Build and test the mod in its source repository. The publisher does not run build hooks or execute downloaded source code.
2. Select the exact Workshop content folder. For a Zomboid Workshop root with `workshop.txt` beside `Contents`, pass `Contents`, not the root. The files normally live under `mods/<mod_id>/...`; build-specific directories belong below that mod root.
3. Run `just package /path/to/Contents ExampleMod 1.2.3`. Add `--notes-file /path/to/notes.txt` for custom change notes.
4. Attach all three generated files from `.local/packages/ExampleMod-1.2.3` to published release `v1.2.3` in the source repository. The files are `ExampleMod-1.2.3.zip`, `manifest.json`, and `release-notes.txt`.
5. Run `just validate owner/example-mod v1.2.3` to download and check that release with your existing local `gh` login.

The output directory must be outside the selected content tree so later releases cannot include previous archives and manifests. If you run `package.py` from inside the content directory, use a new sibling destination, for example `python3 /path/to/package.py . ExampleMod 1.2.3 --out ../releases/ExampleMod-1.2.3`. Otherwise the default output would be inside the content and the command stops before writing anything. If an older version already wrote releases inside your content, move those generated release directories outside it before repackaging.

On `Ctrl-C`, `SIGTERM`, or `SIGHUP` (where supported and not ignored), packaging stops at a safe point between I/O buffers or build steps and exits with `128 + signal`. It tries to remove incomplete files it still owns and keeps an already complete package. If output remains after a force kill or filesystem interference, inspect it or retry with a fresh `--out`; the command never automatically deletes an earlier output.

The ZIP contains `Contents/<relative content path>`. The manifest records the mod ID, stable version, and SHA256 digests of the ZIP, its members, and the exact bytes of `release-notes.txt` (before any line-ending normalization). This catches a notes file accidentally attached from a different package. To change the notes, pass `--notes-file` when packaging, then attach the three matching files. Source repositories with an existing build can produce the same format directly.

```json
{
  "id": "ExampleMod",
  "version": "1.2.3",
  "archiveSha256": "<SHA256 of ExampleMod-1.2.3.zip>",
  "notesSha256": "<lowercase SHA256 of release-notes.txt>",
  "files": {
    "Contents/mods/ExampleMod/42/mod.info": "<SHA256 of that file>"
  }
}
```

Manifest JSON keys, including paths in `files`, must be unique. Manifests from older or external producers may omit `notesSha256`. They still validate, but cannot detect swapped notes on their own. An explicit `publisher.py prepare --notes-sha256 <digest>` always checks the downloaded notes; when the manifest also supplies a digest, both must match.

The packager accepts regular files and rejects symlinks, special files, Git, Mercurial, Subversion metadata, and environment files at every depth. It rejects invalid input before creating release assets. Keep game libraries, credentials, saves, and downloaded dependencies outside the chosen content directory. Drafts, prereleases, older tags, changed staged files, and mismatched hashes cannot upload through the release path.

Content also rejects Windows junctions/reparse points and names that cannot be represented portably, including drive or alternate-stream syntax, reserved Windows names, trailing dots/spaces, and case collisions. The same restrictions apply when extracting release assets on any platform.

Release validation reads and hashes each ZIP member in chunks while writing to a private temporary stage. It makes the prepared output available only after all checks pass. Failed validation discards the temporary stage. Chunking avoids holding a whole extracted member in the publisher's copy loop; it does not cap the process's memory, and the ZIP decoder may still buffer data.

## Enable the cloud publisher

SteamCMD signs in separately as the publishing account and can replace its existing Steam client or game session. Cached credentials remove the password prompt; they do not isolate the account session. Plan manual cloud uploads for times when this is acceptable. [Valve's session-response documentation](https://partner.steamgames.com/doc/api/steam_api#EAuthSessionResponse) describes these disconnections. Use this publisher locally with `--backend desktop` when you need to reuse the current Steam session.

1. Keep the shared publisher repository public to use free standard GitHub-hosted workers. Source repositories can be public or private.
2. Run `just setup-github --check --source owner/example-mod` to inspect missing cloud settings without prompts or changes. Local commands and workflow dispatch reuse your existing `gh` login.
3. Run `just setup-github --source owner/example-mod` in your own terminal. Public sources need no additional GitHub token. If a selected source is private and cloud source access is missing, the helper requests a fine-grained token with Contents read permission for selected private sources. It stores that token as `SOURCE_RELEASES_TOKEN` in the publisher repository. It does not copy your broad local login. Existing settings are kept.
4. Enter Steam authentication directly into SteamCMD when requested. Setup stores the age decryption key and Steam account name as masked Actions secrets `STEAM_SESSION_KEY` and `STEAM_USERNAME`. It uploads only encrypted session state to a `steam-session` prerelease in the publisher repository.
5. Request cloud validation with `just github owner/example-mod v1.2.3`. Wait for its successful result.
6. Request an upload with `just github-publish owner/example-mod v1.2.3`. Follow that run to completion and check the same Workshop item. The local machine can be off during the cloud run.

You can make the same requests under **Actions > Publish Workshop item > Run workflow**, using the source repository and stable tag. Upload defaults to false. From the publisher checkout, follow runs with `gh run list --workflow publish.yml` and `gh run watch <run-id>`.

The built-in cloud token belongs to the publisher repository and can save encrypted session assets there. Public source releases need no separate credential. Private source access uses the optional read-only token. All items must be updateable by the Steam account used for the shared session. Use a separate publisher instance for another owner.

If an older setup stored `STEAM_USERNAME` as a repository variable, run `just setup-github` to move it into a masked secret and remove the variable. The helper keeps the existing Steam session and does not request another Steam Guard approval for this migration. `just setup-github --check` reports the needed migration without changing settings.

Forks detect their own GitHub remote without code changes. Select another destination explicitly with `just setup-github --repo owner/publisher --source owner/example-mod` or `just login --github --repo owner/publisher`. Cloud jobs use `GITHUB_REPOSITORY` automatically.

## Renew Steam authentication

Run `just login --github` in your own terminal when Steam expires the session or requires Steam Guard again. Keep the same Workshop IDs. Do not run setup concurrently with a cloud upload.

Each successful session save creates a uniquely named encrypted asset and updates an active pointer after upload. Previous encrypted assets remain for recovery. The temporary plaintext archive is removed when the command exits. The local key stays at `~/.local/share/steam-workshop-publisher/steamcmd/github-session-key.txt` with mode 600 so failed setup can be retried without losing the key. Keep it private and outside Git.

A red cloud run does not by itself mean the upload failed. If the run summary says SteamCMD confirmed the update, **do not upload again**: the exact Workshop item was updated, even if saving the refreshed session or cleaning up the runner subsequently failed. Inspect the named failing step instead. If the upload was attempted but not confirmed, or cancellation left no summary, check the upload step and the existing item's update time and change notes before retrying. A skipped upload step did not send an update.

## Adjust limits or retire a previous runner

The default size limit is 1 GiB for both the expanded content and the release ZIP, with at most 10,000 content files. The packager checks the ZIP after compression, before creating the final release assets. If a ZIP exceeds the limit, reduce the package size or use the same higher `WORKSHOP_MAX_BYTES` in the local packaging environment and the release validator (a repository variable for the cloud workflow). Allow enough scratch disk for the staged archive and release files. With higher limits, packaging may also temporarily store a single uncompressed file to choose the correct ZIP header. Game and Steam limits still apply.

The generated manifest has a separate 2 MiB limit. Increasing `WORKSHOP_MAX_BYTES` does not change it. If the manifest is too large, select fewer files or shorter relative paths.

Verify a real cloud upload before claiming Steam authentication works. Local validation and fake SteamCMD tests do not establish live Steam access. Stop and unregister an obsolete dedicated runner and remove its service and installation when retiring it. Preserve unrelated or shared runners.
