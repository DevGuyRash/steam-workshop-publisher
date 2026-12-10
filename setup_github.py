"""Configure the shared cloud publisher using an existing local gh login."""

import argparse
import json
import re
import subprocess
import webbrowser

from publisher import validate_source
from session import LOCAL_ROOT, STATE_TAG, login, publisher_repository, remove_legacy_username, steam_username, store_steam_username


def gh(*arguments: str) -> str:
    result = subprocess.run(["gh", *arguments], check=True, capture_output=True, text=True, timeout=60)
    return result.stdout.strip()


def inspect_setup(repository: str, sources: list[str]) -> tuple[list[str], set[str], set[str]]:
    sources = sorted(set(sources))
    fields = []
    for index, source in enumerate(sources):
        validate_source(source)
        owner, name = source.split("/")
        fields.append(f"r{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{isPrivate}}")
    response = json.loads(gh("api", "graphql", "-f", "query=query{" + " ".join(fields) + "}")) if sources else {"data": {}}
    private = []
    for index, source in enumerate(sources):
        details = response["data"].get(f"r{index}")
        if details is None:
            raise ValueError(f"Your local gh login cannot inspect registered source {source}")
        if details["isPrivate"]:
            private.append(source)
    secrets = set(gh("api", f"repos/{repository}/actions/secrets", "--paginate", "--jq", ".secrets[].name").splitlines())
    variables = set(gh("api", f"repos/{repository}/actions/variables", "--paginate", "--jq", ".variables[].name").splitlines())
    return private, secrets, variables


def inspect_steam_metadata(repository: str) -> str:
    unknown = "Could not verify the encrypted Steam session release metadata. Check GitHub access and try again."
    try:
        release = json.loads(gh("release", "view", STATE_TAG, "--repo", repository, "--json", "body,assets,isDraft"))
    except subprocess.CalledProcessError as error:
        if (error.stderr or "").strip() == "release not found":
            return ("The steam-session release is not available to this gh login. Check repository access; "
                    "if the release is missing, renew the encrypted session with just login --github.")
        return unknown
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return unknown
    if not isinstance(release, dict) or not isinstance(release.get("isDraft"), bool):
        return unknown
    if release["isDraft"]:
        return "Encrypted Steam session metadata is incomplete: the steam-session release is a draft, not published."
    body, assets = release.get("body"), release.get("assets")
    if not isinstance(body, str) or not isinstance(assets, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in assets
    ):
        return unknown

    try:
        pointer = json.loads(body)
    except (ValueError, RecursionError):
        pointer = None
    asset = pointer.get("asset") if isinstance(pointer, dict) else None
    renewal = " Renew the encrypted Steam session with just login --github."
    if not isinstance(asset, str) or not re.fullmatch(r"steam-session-[a-f0-9]{32}\.age", asset):
        return "Encrypted Steam session metadata is incomplete: no valid asset pointer." + renewal
    if not any(item["name"] == asset for item in assets):
        return "Encrypted Steam session metadata is incomplete: the referenced asset is not listed." + renewal
    return "Cloud Steam prerequisites are present: credential names and matching encrypted session metadata."


def setup(repository: str, sources: list[str], check: bool) -> None:
    private, secrets, variables = inspect_setup(repository, sources)
    source_missing = bool(private) and "SOURCE_RELEASES_TOKEN" not in secrets
    legacy_username = "STEAM_USERNAME" in variables
    username_secret = "STEAM_USERNAME" in secrets
    session_key = "STEAM_SESSION_KEY" in secrets
    reuse_steam_settings = session_key and (username_secret or legacy_username)
    print("Your existing local gh login is working. Local publishing reuses it; no extra GitHub token is needed locally.")
    print(f"This command configures publishing on GitHub's separate cloud worker in {repository}.")
    if private:
        print("Selected private source repositories:")
        for source in private:
            print(f"  {source}")
        if source_missing:
            print("Cloud source access is missing. The cloud worker cannot use the login stored on this computer.")
            print("It needs one shared read-only token covering those private repositories.")
        else:
            print("Cloud source access is already configured; keeping the existing SOURCE_RELEASES_TOKEN.")
    else:
        print("Selected sources are public or none were requested. No extra source access token is needed.")
    if check and session_key and username_secret:
        print("Cloud Steam credential names are present.")
        print(inspect_steam_metadata(repository))
    elif check and reuse_steam_settings:
        print("Cloud Steam settings are incomplete: the workflow requires STEAM_USERNAME as a masked secret.")
    elif reuse_steam_settings:
        print("Existing Cloud Steam settings will be kept; they do not verify a usable session.")
    else:
        print("Cloud Steam authentication needs a one-time SteamCMD sign-in.")
    if legacy_username:
        print("The older Steam account variable needs migration to a masked Actions secret. No new Steam sign-in is needed for that change.")
    if check:
        print("Steam authentication was not verified.")
        print("Status only. No browser opened, credentials requested, or settings changed.")
        return
    if source_missing:
        print("Create a fine-grained token for the listed private repositories with Contents: Read-only.")
        print("This grants the cloud worker access; it does not log you into gh again or copy your local login.")
        webbrowser.open("https://github.com/settings/personal-access-tokens/new")
        print(f"Paste that token into gh's hidden prompt to store it in {repository}.")
        subprocess.run(["gh", "secret", "set", "SOURCE_RELEASES_TOKEN", "--repo", repository], check=True)
    if legacy_username:
        if username_secret:
            remove_legacy_username(repository)
        else:
            username = steam_username(gh("api", f"repos/{repository}/actions/variables/STEAM_USERNAME", "--jq", ".value"))
            store_steam_username(repository, username)
        print("Steam account storage now uses a masked Actions secret; the old variable was removed.")
    if not reuse_steam_settings:
        login(LOCAL_ROOT, repository, github=True)
    else:
        print("Keeping the existing Steam session settings. To renew it, run just login --github.")
    print("Cloud setup complete. Validate a source release with just github <owner/repository> <tag>.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="Publisher repository owner/name; default is this checkout's GitHub remote")
    parser.add_argument("--source", action="append", default=[], help="Optional source owner/repository to inspect for private-release access")
    parser.add_argument("--check", action="store_true", help="Show required cloud setup without prompting or changing anything")
    args = parser.parse_args()
    try:
        setup(publisher_repository(args.repo), args.source, args.check)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Could not inspect or configure the cloud publisher ({type(error).__name__}). Check gh access to the publisher and selected sources.\n")


if __name__ == "__main__":
    main()
