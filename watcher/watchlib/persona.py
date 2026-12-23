"""The officer's living folder.

watcher/personas/ in the kit is the starting text. What the officer learns about you (its wiki, the session briefings)
must not land in the kit's folder, so the persona is copied to your own data folder on first use and works there.
A later `git pull` of the kit refreshes the files you have not changed yourself.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from expertlib import agentpaths, settings

TEMPLATES = settings.KIT / "watcher" / "personas"
HOME = settings.DATA / "watcher" / "personas"
NUDGE = HOME / "nudge"


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=nudge", "-c", "user.email=nudge@localhost", *args],
                   capture_output=True, timeout=60)


def sync(slug: str = "nudge") -> Path:
    """Copy new and changed template files into the living folder; a file you edited there is left alone."""
    source, target = TEMPLATES / slug, HOME / slug
    if not source.is_dir():
        return target
    target.mkdir(parents=True, exist_ok=True)
    note = target / ".from-kit.json"
    try:
        given = json.loads(note.read_text())
    except (OSError, ValueError):
        given = {}
    changed = False
    for file in sorted(p for p in source.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        name = str(file.relative_to(source))
        mine, new = target / name, _hash(file)
        if given.get(name) == new:
            continue
        if not mine.exists() or _hash(mine) == given.get(name):
            mine.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, mine)
            changed = True
        given[name] = new
    if changed:
        note.write_text(json.dumps(given, indent=1))
    if not (target / ".git").exists() and shutil.which("git"):
        _git(target, "init", "-q")
        changed = True
    if changed:
        _git(target, "add", "-A")
        _git(target, "commit", "-q", "-m", "persona files from the kit")
    return target


def use_persona(slug: str = "nudge") -> Path:
    """Make the living folder findable for expert.py, in this process and in every run it starts."""
    folder = sync(slug)
    roots = [r for r in os.environ.get(agentpaths.ROOTS_ENV, "").split(os.pathsep) if r]
    if str(HOME) not in roots:
        os.environ[agentpaths.ROOTS_ENV] = os.pathsep.join([str(HOME), *roots])
    return folder
