"""Refuse a commit when a script in this repository has no row in docs/scripts.md.

Why (Dan, 15 December 2026): "I want to make sure that every script we write is documented in a location so we know
what they are all, what they are used for, and when we should use them again so that we do not have to rediscover
that we need the same scripts more than once."

A script is any tracked or staged .py, .ps1 or .sh file outside tests/ and .githooks/, or a file that will be once
this commit is made. It counts as listed when docs/scripts.md names it in backticks (`tools/credits.py`). It runs
from .githooks/pre-commit after the leak check, and on its own: python tools/scripts_index.py
"""
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = "docs/scripts.md"
EXTS = (".py", ".ps1", ".sh")
SKIP = ("tests/", ".githooks/")


def scripts():
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return sorted(p for p in out.splitlines()
                  if p.endswith(EXTS) and not p.startswith(SKIP)
                  and os.path.exists(os.path.join(REPO, p)) and "site-packages" not in p)


def main():
    with open(os.path.join(REPO, INDEX), encoding="utf-8") as f:
        listed = set(re.findall(r"`([^`\s]+)`", f.read()))
    missing = [p for p in scripts() if p not in listed]
    if missing:
        print(f"scripts_index: these scripts have no row in {INDEX}. Add one (what it does, how it runs, when to "
              "use it again) in this commit:")
        for p in missing:
            print(f"  {p}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
