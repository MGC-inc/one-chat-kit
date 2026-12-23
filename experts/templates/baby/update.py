#!/usr/bin/env python3
"""Pull an update published by the parent — and refuse one that isn't from the parent.

Living on its own doesn't mean never changing. The parent (`expert.py push <slug>`)
publishes a new prompt or runtime to this agent's git remote along with a signed manifest;
this pulls it, verifies every file against that manifest, and rolls back if anything fails.

    python3 bin/update.py --check     # is there an update waiting?
    python3 bin/update.py             # pull, verify, keep — or roll back

The signature is the point: a fast-forward from the remote is not by itself proof the change
came from the parent. runtime.json is signed with the same secret the home binding uses, so an
update that wasn't published by the parent fails verification and is reverted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

# Load the sibling home.py by path, not by name: `import home` would bind to whatever else
# is called "home" on sys.path, and the home binding is the one thing that must not be
# shadowable by an unrelated module in the operator's environment.
import importlib.util as _importlib_util

_spec = _importlib_util.spec_from_file_location(
    "agent_home", str(Path(__file__).resolve().parent / "home.py"))
home = _importlib_util.module_from_spec(_spec)
_spec.loader.exec_module(home)

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "runtime.json"


def git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=timeout)


def head() -> str:
    return git("rev-parse", "HEAD").stdout.strip()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_manifest() -> list:
    """Every file the manifest covers must match its recorded hash, and the manifest must be
    signed by the parent. Returns a list of problems — empty means the tree is authentic."""
    if not MANIFEST.exists():
        return ["runtime.json is missing — this tree carries no parent signature"]
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"runtime.json does not parse: {exc.__class__.__name__}"]
    payload = {k: manifest.get(k) for k in ("agent_id", "runtime_version", "issued_at", "files")}
    problems = []
    if not home.verify(payload, manifest.get("sig", "")):
        problems.append("runtime.json is not signed by this agent's parent")
    if payload.get("agent_id") != home.identity().get("agent_id"):
        problems.append("runtime.json belongs to a different agent")
    for rel, want in (payload.get("files") or {}).items():
        path = ROOT / rel
        if not path.exists():
            problems.append(f"{rel}: missing")
        elif sha256(path) != want:
            problems.append(f"{rel}: modified since the parent signed it")
    return problems


def pending() -> tuple:
    """(local_head, remote_head) after a fetch; equal means nothing to pull."""
    if git("rev-parse", "--is-inside-work-tree").returncode != 0:
        raise SystemExit("not a git repo — this agent updates by pulling from its parent's remote")
    if git("remote", "get-url", "origin").returncode != 0:
        raise SystemExit("no `origin` remote — nothing to pull from. Update this folder in place instead.")
    fetched = git("fetch", "-q", "origin")
    if fetched.returncode != 0:
        raise SystemExit(f"git fetch failed: {fetched.stderr.strip()[:300]}")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    return head(), git("rev-parse", f"origin/{branch}").stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull and verify a parent-published update")
    parser.add_argument("--check", action="store_true", help="Report whether an update is waiting; change nothing")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    local, remote = pending()
    if args.check or local == remote:
        state = "up to date" if local == remote else "update available"
        problems = verify_manifest()
        if args.json:
            print(json.dumps({"state": state, "local": local, "remote": remote, "issues": problems}, indent=2))
        else:
            print(f"{state} ({local[:8]} -> {remote[:8]})" if local != remote else f"{state} ({local[:8]})")
            for problem in problems:
                print(f"  ! {problem}")
        return 1 if problems else 0

    dirty = git("status", "--porcelain").stdout.strip()
    if dirty:
        raise SystemExit("local changes present — commit or stash them before updating:\n" + dirty[:500])

    before = local
    merged = git("merge", "--ff-only", remote)
    if merged.returncode != 0:
        raise SystemExit("cannot fast-forward — this agent's history has diverged from its parent's:\n"
                         + merged.stderr.strip()[:300])

    problems = verify_manifest()
    if problems:
        git("reset", "--hard", before)
        print("update REJECTED and rolled back:", file=sys.stderr)
        for problem in problems:
            print(f"  ! {problem}", file=sys.stderr)
        return 1

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    home.declare()      # tell the parent which runtime this agent is now on
    print(f"updated {before[:8]} -> {head()[:8]} (runtime {manifest.get('runtime_version')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
