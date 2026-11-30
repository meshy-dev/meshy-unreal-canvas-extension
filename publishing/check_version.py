"""Check that manifest.json's version, the newest CHANGELOG.md entry and a release tag agree.

Unreal Canvas installs a plugin from a git tag, so a release whose tag, manifest and changelog
disagree installs something other than what it says. Set RELEASE_TAG (vX.Y.Z) to check a tag too.
"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    version = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["version"]
    entry = re.search(r"^## \[([^\]]+)\]", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    problems = []
    if not entry or entry.group(1) != version:
        problems.append(f"CHANGELOG.md's newest entry is {entry.group(1) if entry else 'missing'}, "
                        f"manifest.json says {version}")
    tag = os.environ.get("RELEASE_TAG", "")
    if tag and tag != f"v{version}":
        problems.append(f"release tag {tag} is not v{version}")
    if tag and "Unreleased" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1].split("\n")[0]:
        problems.append("the released CHANGELOG entry is still marked Unreleased")
    for problem in problems:
        print("ERROR:", problem)
    if not problems:
        print(f"OK: version {version}" + (f", tag {tag}" if tag else ""))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
