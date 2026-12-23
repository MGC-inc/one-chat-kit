"""Inheriting agents: a child agent that is its parent plus client-specific material.

A child's agent.yaml says ``extends: <parent-slug>``. The child is a full agent of its own — you
``load`` or ``run`` it directly — but it carries everything the parent has:

- files: the parent's files first, then the child's; a child file at the same relative path
  replaces the parent's (references/, method/, call-types/, preferences, skills ...).
- AGENT.md: the parent's AGENT.md, followed by a "Client specialisation: <child>" section holding
  the child's AGENT.md. Parent rules are never dropped.
- agent.yaml: child scalars and mappings override the parent's (mappings merge key by key);
  the list keys in LIST_MERGE_KEYS are parent + child. OWN_ONLY_KEYS are never inherited.

Chains can be several levels deep; a cycle is an error. Created with
``expert.py child <parent> <client>``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LIST_MERGE_KEYS = ("aliases", "intent_keywords", "boundaries", "sources")
# Identity, lifecycle and live wiring belong to one agent. A child
# turning into a main agent because its parent is one, would be a surprise.
OWN_ONLY_KEYS = ("slug", "extends", "status", "channel", "renamed_from")
SKIP_DIRS = {".git", "runs", "logs", "artifacts", "__pycache__", "node_modules", ".venv", "venv", "state"}
MAX_DEPTH = 8


class InheritError(Exception):
    pass


@dataclass
class Resolved:
    slug: str
    chain: List[str]                      # root parent first, this agent last
    dirs: List[Path]                      # same order as chain
    manifest: Dict[str, Any]
    files: Dict[str, Path] = field(default_factory=dict)
    agent_md: str = ""

    @property
    def inherits(self) -> bool:
        return len(self.chain) > 1

    @property
    def parent(self) -> Optional[str]:
        return self.chain[-2] if self.inherits else None

    def path(self, rel: str) -> Path:
        """Where a relative file of the resolved agent lives (child first, then parents)."""
        return self.files.get(str(rel)) or self.dirs[-1] / rel


def extends_of(manifest: Dict[str, Any]) -> Optional[str]:
    value = manifest.get("extends")
    return str(value).strip() if value else None


def resolve_chain(slug: str, load_manifest: Callable[[str], Dict[str, Any]]) -> List[str]:
    """[root, ..., slug]. Raises InheritError on a cycle or a chain that is too deep."""
    seen: List[str] = []
    current: Optional[str] = slug
    while current:
        if current in seen:
            raise InheritError(f"extends cycle: {' -> '.join(seen + [current])}")
        if len(seen) >= MAX_DEPTH:
            raise InheritError(f"extends chain deeper than {MAX_DEPTH}: {' -> '.join(seen)}")
        seen.append(current)
        current = extends_of(load_manifest(current))
    return list(reversed(seen))


def _dedupe(items: List[Any]) -> List[Any]:
    out: List[Any] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _merge_dict(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_dict(merged[key], value)
        else:
            merged[key] = value
    return merged


def merge_manifests(manifests: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Root first. The last manifest is the agent being resolved."""
    merged: Dict[str, Any] = {}
    for manifest in manifests:
        for key, value in manifest.items():
            if key in LIST_MERGE_KEYS and isinstance(value, list) and isinstance(merged.get(key), list):
                merged[key] = _dedupe([*merged[key], *value])
            elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = _merge_dict(merged[key], value)
            else:
                merged[key] = value
    own = manifests[-1]
    for key in OWN_ONLY_KEYS:
        if key in own:
            merged[key] = own[key]
        else:
            merged.pop(key, None)
    # A child becomes a main agent only by switching meta on itself; it still gets the parent's
    # meta.load / meta.uses so `agent load <child>` reads the same files the parent's would.
    if isinstance(merged.get("meta"), dict):
        own_meta = own.get("meta") if isinstance(own.get("meta"), dict) else {}
        merged["meta"] = dict(merged["meta"], enabled=own_meta.get("enabled") is True)
    return merged


def collect_files(root: Path) -> Dict[str, Path]:
    """Every file of one agent folder by relative path, minus nested agents and run output."""
    found: Dict[str, Path] = {}
    if not root.is_dir():
        return found

    def walk(folder: Path) -> None:
        for path in sorted(folder.iterdir()):
            if path.is_dir():
                if path.name in SKIP_DIRS or path.name.startswith("."):
                    continue
                if (path / "agent.yaml").exists():  # a sub-agent inside this one is its own agent
                    continue
                walk(path)
            elif path.is_file() and path.name not in (".DS_Store", ".gitkeep"):
                found[str(path.relative_to(root))] = path

    walk(root)
    return found


def compose_agent_md(chain: List[str], dirs: List[Path]) -> str:
    parts: List[str] = []
    for index, (slug, folder) in enumerate(zip(chain, dirs)):
        path = folder / "AGENT.md"
        text = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if index == 0:
            parts.append(text)
        elif text:
            parts.append(f"# Client specialisation: {slug}\n\n"
                         f"(Everything above comes from {chain[index - 1]} and still applies; "
                         f"this section adds to it or overrides it for {slug}.)\n\n{text}")
    return "\n\n\n".join(part for part in parts if part)


def resolve(slug: str, load_manifest: Callable[[str], Dict[str, Any]],
            agent_dir: Callable[[str], Path]) -> Resolved:
    chain = resolve_chain(slug, load_manifest)
    dirs = [agent_dir(item) for item in chain]
    manifests = [load_manifest(item) for item in chain]
    files: Dict[str, Path] = {}
    if len(chain) > 1:
        for folder in dirs:
            files.update(collect_files(folder))
        files.pop("agent.yaml", None)
        files.pop("AGENT.md", None)
        agent_md = compose_agent_md(chain, dirs)
    else:
        agent_md_path = dirs[0] / "AGENT.md"
        agent_md = agent_md_path.read_text(encoding="utf-8").strip() if agent_md_path.is_file() else ""
    return Resolved(slug=slug, chain=chain, dirs=dirs, manifest=merge_manifests(manifests),
                    files=files, agent_md=agent_md)


CHILD_AGENT_MD = """\
This agent is `{parent}` specialised to {client}. It inherits everything `{parent}` has: its rules,
method, references and settings. Put here only what is different or extra for {client}. A file
with the same path as one of the parent's (for example references/x.md) replaces the parent's copy.

## Client
- Client: {client}
- Project: (fill in: what {client} uses this for)

## Client sources and repos
- (fill in: repos, folders, documents, workfiles that own {client}'s facts)

## Client agents and ids
- (fill in: agent ids, workflow ids, accounts used for {client})

## Client rulings
-
"""
