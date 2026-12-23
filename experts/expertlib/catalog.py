"""Catalog of installable agent personas.

The engine repo tracks this lightweight dictionary, not the agent working trees themselves.
Installed agents remain under people/<slug>/ and are ignored by the parent repo.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from . import settings, yamlite as yaml
from .agentpaths import AGENTS_DIR


ROOT = settings.KIT
CATALOG_FILE = Path(os.environ.get("ONE_CHAT_AGENT_CATALOG") or (settings.CONFIG / "agent-catalog.yaml"))

_CATALOG_HEADER = """\
# Experts that can be installed.
#
# This is the dictionary. Copy it to a fresh machine and it can discover
# what exists, but agent working trees are not tracked here. Install one on demand with:
#
#   expert.py install <slug>
#
# Entries with repo: "" are known local-only agents until they are published to their own repo.
agents:
"""


class AgentCatalogError(ValueError):
    """Catalog entry cannot be used for the requested operation."""


def _short_host(name: str) -> str:
    return name.split(".")[0].strip().lower()


def _this_host() -> str:
    try:
        return _short_host(socket.gethostname()) or _short_host(os.uname().nodename)
    except Exception:
        return "unknown"


def _git(path: Path, *args: str, timeout: int = 20) -> Optional[str]:
    try:
        done = subprocess.run(["git", "-C", str(path), *args],
                              capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _normal_remote(value: str) -> str:
    return value.strip().rstrip("/").removesuffix(".git")


def _same_remote(left: str, right: str) -> bool:
    return bool(left and right and _normal_remote(left) == _normal_remote(right))


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise AgentCatalogError(f"{path} must be a mapping with an `agents:` key")
    return data


def load_catalog(path: Path = CATALOG_FILE) -> Dict[str, Dict[str, Any]]:
    data = _read_yaml(path)
    agents = data.get("agents") or {}
    if not isinstance(agents, dict):
        raise AgentCatalogError(f"{path} must contain a mapping at `agents:`")
    out: Dict[str, Dict[str, Any]] = {}
    for slug, entry in agents.items():
        if isinstance(slug, str) and isinstance(entry, dict):
            out[slug] = entry
    return out


def save_catalog(agents: Dict[str, Dict[str, Any]], path: Path = CATALOG_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump({"agents": agents}, sort_keys=True, allow_unicode=True)
    # Drop yaml's top-level `agents:` because the hand-written header already carries it.
    body = body.removeprefix("agents:\n")
    path.write_text(_CATALOG_HEADER + body, encoding="utf-8")


def inspect_agent(slug: str, agent_dir: Path) -> Dict[str, Any]:
    manifest_path = agent_dir / "agent.yaml"
    manifest: Dict[str, Any] = {}
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict):
            manifest = raw
    except Exception:
        pass
    remote = _git(agent_dir, "config", "--get", "remote.origin.url") or ""
    engine_remote = _git(ROOT, "config", "--get", "remote.origin.url") or ""
    if _same_remote(remote, engine_remote):
        remote = ""
    repo_path = ""
    root_raw = _git(agent_dir, "rev-parse", "--show-toplevel") or ""
    if root_raw:
        try:
            rel = agent_dir.resolve().relative_to(Path(root_raw).resolve())
            repo_path = "" if str(rel) == "." else str(rel)
        except ValueError:
            repo_path = ""
    branch = _git(agent_dir, "rev-parse", "--abbrev-ref", "HEAD") or ""
    if branch == "HEAD":
        branch = ""
    commit = _git(agent_dir, "rev-parse", "--short", "HEAD") or ""
    return {
        "name": str(manifest.get("name") or slug),
        "purpose": str(manifest.get("purpose") or ""),
        "status": str(manifest.get("status") or ""),
        "default_mode": str(manifest.get("default_mode") or ""),
        "repo": remote,
        "branch": branch or "main",
        "repo_path": repo_path,
        "last_seen": {
            "host": _this_host(),
            "path": str(agent_dir),
            "commit": commit,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    }


def refresh_catalog(installed: Iterable[Tuple[str, Path]], path: Path = CATALOG_FILE) -> Dict[str, Dict[str, Any]]:
    catalog = load_catalog(path)
    engine_remote = _git(ROOT, "config", "--get", "remote.origin.url") or ""
    for slug, agent_dir in sorted(installed):
        if slug.startswith("_") or "/" in slug:
            continue
        entry = inspect_agent(slug, agent_dir)
        existing = catalog.get(slug) or {}
        # Keep an existing published repo if the local clone has no remote.
        if not entry.get("repo") and existing.get("repo") and not _same_remote(str(existing.get("repo")), engine_remote):
            entry["repo"] = existing["repo"]
        catalog[slug] = entry
    save_catalog(catalog, path)
    return catalog


def install_agent(slug: str, *, dest_root: Path = AGENTS_DIR, pull: bool = True,
                  force: bool = False, path: Path = CATALOG_FILE) -> Dict[str, Any]:
    catalog = load_catalog(path)
    entry = catalog.get(slug)
    if not entry:
        raise AgentCatalogError(f"{slug} is not in {path}")
    repo = str(entry.get("repo") or "").strip()
    if not repo:
        raise AgentCatalogError(f"{slug} has no repo in {path}; publish it before it can be installed elsewhere")
    repo_path = str(entry.get("repo_path") or "").strip()
    if repo_path:
        raise AgentCatalogError(
            f"{slug} lives at {repo_path} inside {repo}; publish it as an agent-root repo before catalog install"
        )

    dest = dest_root / slug
    if dest.exists():
        if not (dest / ".git").exists():
            if not force:
                raise AgentCatalogError(f"{dest} already exists and is not a git checkout")
        elif pull:
            done = subprocess.run(["git", "-C", str(dest), "pull", "--ff-only"],
                                  capture_output=True, text=True, timeout=180)
            if done.returncode != 0:
                raise AgentCatalogError(done.stderr.strip() or done.stdout.strip() or f"git pull failed in {dest}")
            return {"slug": slug, "dir": str(dest), "repo": repo, "action": "pulled"}
        return {"slug": slug, "dir": str(dest), "repo": repo, "action": "already-installed"}

    dest.parent.mkdir(parents=True, exist_ok=True)
    branch = str(entry.get("branch") or "main")
    done = subprocess.run(["git", "clone", "--branch", branch, repo, str(dest)],
                          capture_output=True, text=True, timeout=300)
    if done.returncode != 0 and branch != "main":
        done = subprocess.run(["git", "clone", repo, str(dest)],
                              capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise AgentCatalogError(done.stderr.strip() or done.stdout.strip() or f"git clone failed for {repo}")
    return {"slug": slug, "dir": str(dest), "repo": repo, "action": "cloned"}
