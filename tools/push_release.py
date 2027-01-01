#!/usr/bin/env python3
"""One-click release push helper for the standalone TrustLogic repository.

Only operates inside trustlogic/.git (never touches the parent repository).
Usage:
  python tools/push_release.py                 # push current branch + tags if 'origin' exists
  python tools/push_release.py --add-remote URL # set/add 'origin' to URL, then push branch + tags
"""
from __future__ import annotations
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_git(*args: str) -> tuple[int, str]:
    p = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main() -> int:
    args = sys.argv[1:]
    if "--add-remote" in args:
        idx = args.index("--add-remote")
        if idx + 1 >= len(args):
            print("Usage: --add-remote <repo_url>")
            return 2
        url = args[idx + 1].strip()
        rc, out = run_git("remote", "get-url", "origin")
        if rc == 0:
            rc, out = run_git("remote", "set-url", "origin", url)
        else:
            rc, out = run_git("remote", "add", "origin", url)
        if rc != 0:
            print("Failed to set origin:", out.strip())
            return rc

    rc, out = run_git("remote", "get-url", "origin")
    if rc != 0:
        print("[push_release] No 'origin' remote configured yet.")
        print("  All local commits and tags are safely stored in:", ROOT / ".git")
        print("  To upload later: python tools/push_release.py --add-remote <your_github_or_gitee_repo_url>")
        _, tags = run_git("tag", "--sort=version:refname")
        print("  Local release tags:\n   " + "\n   ".join(tags.strip().splitlines()))
        return 0

    branch = run_git("rev-parse", "--abbrev-ref", "HEAD")[1].strip()
    rc1, o1 = run_git("push", "origin", branch, "--tags")
    print(o1.strip())
    if rc1 == 0:
        print(f"[push_release] Uploaded branch '{branch}' and all tags to origin.")
    else:
        print("[push_release] Push failed (check network/credentials above).")
    return rc1


if __name__ == "__main__":
    raise SystemExit(main())
