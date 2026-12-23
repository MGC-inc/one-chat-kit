"""Where an agent's folder actually lives.

By default an agent is `people/<slug>/` inside this repo. It does not have to be. An agent can
live anywhere on disk — most usefully in its own GitHub project, checked out wherever that project
belongs — and still be a first-class agent: `expert.py run`, `expert.py list` and the watcher
all resolve it through this module.

Two ways to attach an outside folder:

  links:  slug -> absolute path, one entry per agent          (~/.config/one-chat-kit/agent-links.yaml)
  roots:  a directory whose children are agent folders        (~/.config/one-chat-kit/agent-links.yaml, or
          ONE_CHAT_AGENT_ROOTS=/path/a:/path/b)

Precedence is link > root > people/. `agent link` refuses a slug that already exists as a real
folder under people/, so a slug never resolves two ways depending on who asked.

Only the repo's own people/ tree participates in linking: a caller that passes some other
agents_root (tests, a sandbox) gets plain `root / slug` and no link lookup.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import settings, yamlite as yaml


AGENTS_DIR = settings.people_dir()
LINKS_FILE = Path(os.environ.get("ONE_CHAT_AGENT_LINKS") or (settings.CONFIG / "agent-links.yaml"))
# Colon-separated extra roots, for a machine that wants external agents without editing the file.
ROOTS_ENV = "ONE_CHAT_AGENT_ROOTS"

_LINKS_HEADER = """\
# Agents that live outside this repo's people/ folder (see expertlib/agentpaths.py).
#
#   links: <slug> -> absolute path to the agent folder (the folder holding agent.yaml),
#                    or {path: /abs/path, host: this-host} for machine-local links
#   roots: directories whose immediate children are agent folders
#
# Managed by `expert.py link|unlink`; hand-editing is fine.
"""


class AgentLinkError(ValueError):
    """A link entry that cannot be honoured (bad path, duplicate slug)."""


def _expand(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw)))).resolve()


def _short_host(name: str) -> str:
    return name.split(".")[0].strip().lower()


def _this_host_names() -> set:
    names = {_short_host(socket.gethostname())}
    try:
        names.add(_short_host(os.uname().nodename))
    except Exception:
        pass
    return {n for n in names if n}


def _entry_path(raw: object) -> Optional[Path]:
    if isinstance(raw, str) and raw.strip():
        return _expand(raw)
    if isinstance(raw, dict):
        value = raw.get("path")
        if isinstance(value, str) and value.strip():
            return _expand(value)
    return None


def _entry_active_here(raw: object) -> bool:
    if not isinstance(raw, dict):
        return True
    hosts = raw.get("hosts", raw.get("host"))
    if not hosts:
        return True
    values = hosts if isinstance(hosts, list) else [hosts]
    wanted = {_short_host(str(h)) for h in values if str(h).strip()}
    return bool(wanted & _this_host_names())


_CACHE: Dict[str, object] = {}


def _read_links_file() -> Dict[str, object]:
    # Resolution runs once per agent per command (`agent list` alone: ~30 times), so the file is
    # parsed once per mtime rather than once per lookup.
    try:
        stamp = LINKS_FILE.stat()
    except OSError:
        return {}
    key = (str(LINKS_FILE), stamp.st_mtime_ns, stamp.st_size)
    if _CACHE.get("key") == key:
        return _CACHE["data"]  # type: ignore[return-value]
    data = yaml.safe_load(LINKS_FILE.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise AgentLinkError(f"{LINKS_FILE} must be a mapping with `links:` / `roots:` keys")
    _CACHE["key"], _CACHE["data"] = key, data
    return data


def load_links() -> Dict[str, Path]:
    """slug -> agent folder, for every explicitly linked agent. Bad entries are dropped, not fatal:
    one stale path must never take down `agent list` for the other two dozen agents."""
    raw = _read_links_file().get("links") or {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Path] = {}
    for slug, path in raw.items():
        resolved = _entry_path(path)
        if isinstance(slug, str) and slug.strip() and resolved and _entry_active_here(path):
            out[slug.strip()] = resolved
    return out


def load_roots() -> List[Path]:
    """Extra directories whose children are agent folders (file first, then ONE_CHAT_AGENT_ROOTS)."""
    roots: List[Path] = []
    raw = _read_links_file().get("roots") or []
    if isinstance(raw, list):
        roots.extend(_expand(r) for r in raw if isinstance(r, str) and r.strip())
    for part in (os.environ.get(ROOTS_ENV) or "").split(os.pathsep):
        if part.strip():
            roots.append(_expand(part))
    seen: List[Path] = []
    for r in roots:
        if r not in seen:
            seen.append(r)
    return seen


def save_links(links: Dict[str, Path], roots: List[Path]) -> None:
    existing = _read_links_file().get("links") or {}
    existing = existing if isinstance(existing, dict) else {}
    payload_links: Dict[str, object] = {}
    for slug, raw in sorted(existing.items()):
        if isinstance(slug, str) and slug not in links and not _entry_active_here(raw):
            payload_links[slug] = raw
    for slug, path in sorted(links.items()):
        old = existing.get(slug)
        if isinstance(old, dict):
            merged = dict(old)
            merged["path"] = str(path)
            payload_links[slug] = merged
        else:
            payload_links[slug] = str(path)
    payload = {
        "links": payload_links,
        "roots": [str(r) for r in roots],
    }
    LINKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CACHE.clear()   # a same-process write must be visible to the next lookup, mtime or not
    LINKS_FILE.write_text(
        _LINKS_HEADER + yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _linkable(agents_root: Optional[Path]) -> bool:
    return agents_root is None or Path(agents_root).resolve() == AGENTS_DIR.resolve()


def resolve_agent_dir(slug: str, agents_root: Optional[Path] = None) -> Path:
    """The folder for `slug`. Link > root > people/<slug>.

    Always returns a path even when nothing exists there — callers report "agent not found"
    against the default location, which is the one a human would expect to create.
    """
    base = Path(agents_root) if agents_root is not None else AGENTS_DIR
    if not _linkable(agents_root):
        if not (base / slug / "agent.yaml").exists():
            return renamed_agent_dir(slug, base) or base / slug
        return base / slug
    parent, _, child = slug.partition("/")
    links = load_links()
    if slug in links:
        return links[slug]
    if child and parent in links:            # sub-agent inside a linked parent
        return links[parent] / child
    for root in load_roots():
        candidate = root / slug
        if (candidate / "agent.yaml").exists():
            return candidate
    if not (base / slug / "agent.yaml").exists():
        return renamed_agent_dir(slug, base) or base / slug
    return base / slug


def renamed_agent_dir(old_slug: str, agents_root: Optional[Path] = None) -> Optional[Path]:
    """The folder of the agent that took over `old_slug`, or None.

    An agent that was renamed or merged into another lists the old slug(s) in `renamed_from:` in its
    agent.yaml; `agent load|run|show <old slug>` then resolves to it. Only consulted when no folder
    with that slug exists, so the old name never lists twice (no symlink folder) and a real agent
    always wins over a stale redirect."""
    for slug, path in iter_agent_dirs(agents_root):
        try:
            manifest = yaml.safe_load((path / "agent.yaml").read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        old = manifest.get("renamed_from") if isinstance(manifest, dict) else None
        if isinstance(old, str):
            old = [old]
        if isinstance(old, list) and old_slug in [str(item).strip() for item in old]:
            return path
    return None


def _responsive(path: Path, seconds: float = 2.0) -> bool:
    """False when listing an outside folder does not come back in time.

    A linked agent can sit behind a symlink into an external drive. that is unplugged or
    stuck, and listing it can block forever. Such a folder is skipped, with one
    line on stderr, instead of taking every other agent down."""
    result: List[bool] = []

    def probe() -> None:
        try:
            os.listdir(path)
            result.append(True)
        except OSError:
            result.append(False)

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(seconds)
    if not result:
        print(f"[expert] skipped agent folder that does not respond (external drive?): {path}", file=sys.stderr)
    return bool(result) and result[0]


def _sub_slugs(parent_slug: str, parent_dir: Path) -> List[Tuple[str, Path]]:
    out: List[Tuple[str, Path]] = []
    try:
        children = sorted(parent_dir.iterdir())
    except OSError:
        return out
    for sub in children:
        if sub.is_dir() and not sub.name.startswith("_") and (sub / "agent.yaml").exists():
            out.append((f"{parent_slug}/{sub.name}", sub))
    return out


def iter_agent_dirs(agents_root: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """(slug, folder) for every agent — in-repo, linked, and found under a registered root.

    One level of sub-agents is included, as `<parent>/<child>`, wherever the parent lives.
    """
    base = Path(agents_root) if agents_root is not None else AGENTS_DIR
    found: List[Tuple[str, Path]] = []
    seen: set = set()

    def add(slug: str, path: Path) -> None:
        if slug in seen:
            return
        seen.add(slug)
        found.append((slug, path))
        for sub_slug, sub_path in _sub_slugs(slug, path):
            if sub_slug not in seen:
                seen.add(sub_slug)
                found.append((sub_slug, sub_path))

    if base.exists():
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith("_"):
                continue
            if (child / "agent.yaml").exists():
                add(child.name, child)
            else:
                # A plain folder can still hold sub-agents (the pre-existing nesting rule).
                for sub_slug, sub_path in _sub_slugs(child.name, child):
                    if sub_slug not in seen:
                        seen.add(sub_slug)
                        found.append((sub_slug, sub_path))

    if not _linkable(agents_root):
        return found

    for slug, path in sorted(load_links().items()):
        if _responsive(path) and (path / "agent.yaml").exists():
            add(slug, path)
    for root in load_roots():
        if not root.exists() or not _responsive(root):
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and not child.name.startswith("_") and (child / "agent.yaml").exists():
                add(child.name, child)
    return found


def iter_agent_slugs(agents_root: Optional[Path] = None) -> List[str]:
    return [slug for slug, _ in iter_agent_dirs(agents_root)]


def link_agent(path: Path, slug: Optional[str] = None, *, force: bool = False) -> Tuple[str, Path]:
    """Register an outside folder as an agent. Returns (slug, resolved path)."""
    target = _expand(str(path))
    if not target.is_dir():
        raise AgentLinkError(f"not a directory: {target}")
    if not (target / "agent.yaml").exists():
        raise AgentLinkError(f"no agent.yaml in {target} — an agent folder must hold agent.yaml")
    if AGENTS_DIR.resolve() in target.parents:
        raise AgentLinkError(
            f"{target} is already inside people/ — it is discovered without a link. "
            "Linking is for agent folders that live outside this repo.")
    slug = (slug or "").strip()
    if not slug:
        manifest = yaml.safe_load((target / "agent.yaml").read_text(encoding="utf-8")) or {}
        slug = str(manifest.get("slug") or "").strip() if isinstance(manifest, dict) else ""
        slug = slug or target.name
    local = AGENTS_DIR / slug
    if local.is_dir() and not local.is_symlink() and local.resolve() != target and not force:
        raise AgentLinkError(
            f"people/{slug} already exists in this repo — pick another slug with --as, "
            f"move that folder out first, or pass --force to let the link win")
    links = load_links()
    existing = links.get(slug)
    if existing and existing != target and not force:
        raise AgentLinkError(f"{slug} is already linked to {existing} (pass --force to repoint)")
    links[slug] = target
    save_links(links, load_roots())
    return slug, target


# ---------------------------------------------------------------------------
# Staleness. A linked folder is owned by someone else — another repo, another checkout, possibly
# another machine's clone of it. It can move, be deleted, be renamed, or drift from its remote
# without anything here ever touching it, and the failure is silent: the agent simply stops working,
# or keeps working while its self-updates exist nowhere but this disk. So it is checked on a
# schedule and alerted on transition, the way a provider outage is.
# ---------------------------------------------------------------------------

OK = "ok"
WARN = "warn"          # it still runs, but something about it is unsafe to leave alone
BROKEN = "broken"      # it cannot run at all
_SEVERITY = {OK: 0, WARN: 1, BROKEN: 2}


def _git(path: Path, *args: str, timeout: int = 15) -> Optional[str]:
    """git stdout, or None when git failed / is absent / the path hung (dead network mount)."""
    try:
        done = subprocess.run(["git", "-C", str(path), *args],
                              capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _git_scoped_status(path: Path) -> Optional[str]:
    """Porcelain status for just this linked agent folder.

    A linked agent may live inside a larger project repo. Running plain `git status` from that
    nested directory reports the whole worktree, which makes unrelated app changes look like
    agent self-update drift.
    """
    root_raw = _git(path, "rev-parse", "--show-toplevel")
    if not root_raw:
        return None
    root = Path(root_raw).resolve()
    try:
        scope = str(path.resolve().relative_to(root)) or "."
    except ValueError:
        return _git(path, "status", "--porcelain")
    return _git(root, "status", "--porcelain", "--", scope)


def link_health(slug: str, path: Path) -> Dict[str, Any]:
    """Grade one linked agent folder. Pure inspection — never repairs, never unlinks."""
    reasons: List[str] = []
    state = OK

    def fail(reason: str) -> Dict[str, Any]:
        return {"slug": slug, "dir": str(path), "state": BROKEN, "reasons": [reason]}

    try:
        exists = path.is_dir()
    except OSError as exc:                       # unreadable mount, permissions
        return fail(f"folder is unreachable ({exc.__class__.__name__})")
    if not exists:
        return fail("folder is gone — moved, deleted, or on a volume that is not mounted")
    manifest_path = path / "agent.yaml"
    if not manifest_path.exists():
        return fail("agent.yaml is gone — the folder is no longer an agent")
    try:
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return fail(f"agent.yaml does not parse: {exc.__class__.__name__}")
    if not isinstance(manifest, dict):
        return fail("agent.yaml is not a mapping")
    if not (path / "AGENT.md").exists():
        return fail("AGENT.md is gone — the agent has no prompt to run")

    # Below here the agent still runs; what is at risk is its history, not its function.
    inside_work_tree = _git(path, "rev-parse", "--is-inside-work-tree")
    if inside_work_tree != "true":
        reasons.append("not a git repo — its self-updates are not reversible")
        state = WARN
    else:
        dirty = _git_scoped_status(path)
        if dirty:
            reasons.append(f"{len(dirty.splitlines())} uncommitted change(s) — self-updates not captured")
            state = WARN
        remotes = _git(path, "remote")
        upstream = _git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if remotes and not upstream:
            reasons.append("has a remote but no upstream branch — nothing is being pushed")
            state = WARN
        elif upstream:
            ahead = _git(path, "rev-list", "--count", f"{upstream}..HEAD")
            if ahead and ahead != "0":
                reasons.append(f"{ahead} commit(s) never pushed to {upstream}")
                state = WARN

    return {"slug": slug, "dir": str(path), "state": state, "reasons": reasons}


def check_links() -> List[Dict[str, Any]]:
    """Grade every linked agent. Root-discovered agents are not included: a root is a folder the
    user points at wholesale, so an agent vanishing from it is a removal, not a broken link."""
    return [link_health(slug, path) for slug, path in sorted(load_links().items())]


def worst_state(results: List[Dict[str, Any]]) -> str:
    return max((r["state"] for r in results), key=lambda s: _SEVERITY[s], default=OK)


def unlink_agent(slug: str) -> Path:
    """Forget a linked agent. The folder itself is never touched."""
    links = load_links()
    if slug not in links:
        raise AgentLinkError(f"{slug} is not linked (see {LINKS_FILE})")
    path = links.pop(slug)
    save_links(links, load_roots())
    return path
