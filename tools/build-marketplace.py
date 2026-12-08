"""Stage a Home Assistant Marketplace repository from the source checkout."""

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "xlights_beacon"
INTEGRATION = Path("homeassistant/custom_components") / DOMAIN


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="Release tag, matching the integration manifest")
    parser.add_argument("output", type=Path, help="New directory for the integration-only repository")
    args = parser.parse_args()

    manifest = json.loads((ROOT / INTEGRATION / "manifest.json").read_text(encoding="utf-8"))
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", args.version):
        parser.error("release tag must be a stable MAJOR.MINOR.PATCH version")
    if manifest.get("domain") != DOMAIN or manifest.get("version") != args.version:
        parser.error(f"release tag must match the {DOMAIN} manifest version ({manifest.get('version')})")
    if not all(manifest.get(key) for key in ("name", "documentation", "issue_tracker", "codeowners")):
        parser.error("the integration manifest is missing Marketplace information")

    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", INTEGRATION.as_posix()], cwd=ROOT)
    integration_files = [Path(name) for name in tracked.decode("utf-8").split("\0") if name]
    if not {"__init__.py", "manifest.json"} <= {path.relative_to(INTEGRATION).as_posix()
                                                  for path in integration_files}:
        parser.error("the integration package is missing tracked entry files")

    files = {Path("LICENSE"): Path("LICENSE"), Path("README.md"): Path("marketplace/README.md")}
    files.update({Path("custom_components") / DOMAIN / path.relative_to(INTEGRATION): path
                  for path in integration_files})
    for source in files.values():
        if not (ROOT / source).is_file() or (ROOT / source).is_symlink():
            parser.error(f"expected a regular package file at {source}")

    args.output.mkdir(parents=True)
    for destination, source in files.items():
        target = args.output / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / source, target)
    metadata = {"name": manifest["name"], "homeassistant": "2026.12.0"}
    (args.output / "hacs.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"Staged Marketplace release {args.version} in {args.output}")


if __name__ == "__main__":
    main()
