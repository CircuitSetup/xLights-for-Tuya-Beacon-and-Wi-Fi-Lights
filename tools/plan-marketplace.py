"""Choose the oldest pending stable version and its exact commit on source main."""

import argparse
import json
import re
import subprocess


MANIFEST = "homeassistant/custom_components/xlights_beacon/manifest.json"
STABLE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def git(*args):
    return subprocess.check_output(["git", *args], encoding="utf-8").strip()


def number(version):
    if not isinstance(version, str) or not STABLE.fullmatch(version):
        raise ValueError("Expected a stable MAJOR.MINOR.PATCH version")
    return tuple(map(int, version.split(".")))


def next_release(published, requested):
    current = json.loads(git("show", f"HEAD:{MANIFEST}"))["version"]
    head = number(current)
    if not published:
        if requested != current:
            raise ValueError("The first release requires the current manifest version")
        return current, git("rev-parse", "HEAD")

    live = number(published)
    if requested == published:
        return None
    if head <= live:
        if requested:
            raise ValueError("No higher manifest version is available")
        return None

    # Follow only main's side of merges. For repeated edits at one version,
    # keep walking back to the commit that first introduced that version.
    pending = None
    for sha in git("log", "--first-parent", "--format=%H", "HEAD", "--", MANIFEST).splitlines():
        version = json.loads(git("show", f"{sha}:{MANIFEST}"))["version"]
        if not isinstance(version, str) or not STABLE.fullmatch(version):
            continue
        value = number(version)
        if value <= live:
            break
        if value > head:
            raise ValueError("Unpublished versions must increase on main")
        pending = version, sha
        head = value

    if pending is None or (requested and requested != pending[0]):
        raise ValueError("Requested version must match the next unpublished version on main")
    return pending


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", required=True)
    parser.add_argument("--version", default="")
    args = parser.parse_args()
    try:
        release = next_release(args.published, args.version)
    except (KeyError, ValueError) as error:
        parser.error(str(error))
    if release:
        print(f"version={release[0]}")
        print(f"sha={release[1]}")
