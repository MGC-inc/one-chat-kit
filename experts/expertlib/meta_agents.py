"""Main agents (メタ): the small opt-in set of personas a Claude/Codex chat loads and becomes.

A persona is a main agent only when its own agent.yaml carries an enabled ``meta:`` block.
This module holds everything shared by the CLI (`agent load`, `agent list --meta`,
`agent meta-index`, `agent validate`) and read by your own per-prompt lookup hook, if you have one:
the block's rules, the compiled index, the text a chat reads to become the agent, and the
per-session receipt that proves it did.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from . import settings
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_META = 20
MAX_LOAD_BYTES = 30_000
KINDS = ("craft", "project")
STATE_DIR = settings.EXPERT_DATA
INDEX_PATH = STATE_DIR / "meta-agents.json"
RECEIPT_DIR = STATE_DIR / "meta-load"


def meta_block(manifest: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The enabled meta block, or None. Absent, malformed and enabled: false all mean "not a main agent"."""
    block = manifest.get("meta")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return None
    return block


def load_files(block: Dict[str, Any]) -> List[str]:
    files = [str(item) for item in (block.get("load") or []) if item]
    return files or ["AGENT.md"]


def validate_meta(manifest: Dict[str, Any], dest: Path, files: Optional[Dict[str, Path]] = None) -> List[str]:
    """Problems with one persona's meta block. An absent or disabled block has none.

    `files` is an inheriting agent's resolved file map (relative path -> file, parent's or own)."""
    raw = manifest.get("meta")
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["meta: must be a mapping"]
    if raw.get("enabled") is not True:
        return []
    issues: List[str] = []
    if raw.get("kind") not in KINDS:
        issues.append(f"meta.kind must be one of {', '.join(KINDS)}")
    summary = str(raw.get("summary") or "").strip()
    if not summary:
        issues.append("meta.summary is empty (one line shown in the lookup hook's shortlist)")
    elif len(summary) > 80:
        issues.append(f"meta.summary is {len(summary)} characters; keep it to 80")
    total = 0
    for rel in load_files(raw):
        path = (files or {}).get(rel) or dest / rel
        if not path.is_file():
            issues.append(f"meta.load file missing: {rel}")
            continue
        total += path.stat().st_size
    if total > MAX_LOAD_BYTES:
        issues.append(
            f"meta.load set is {total} bytes; limit {MAX_LOAD_BYTES}. Load fewer files and let the chat "
            "read the rest by path"
        )
    for key in ("cwd", "uses", "load", "words"):
        if raw.get(key) is not None and not isinstance(raw.get(key), list):
            issues.append(f"meta.{key} must be a list")
    return issues


def build_index(agents: Iterable[Tuple[str, Path, Dict[str, Any]]]) -> Dict[str, Any]:
    """Compile every enabled meta block into the small file the per-prompt hook reads."""
    rows: List[Dict[str, Any]] = []
    for slug, dest, manifest in agents:
        block = meta_block(manifest)
        if not block or manifest.get("status") == "archived":
            continue
        rows.append(
            {
                "slug": slug,
                "kind": block.get("kind"),
                "summary": str(block.get("summary") or manifest.get("name") or "").strip(),
                "cwd": [str(Path(str(item)).expanduser()) for item in (block.get("cwd") or [])],
                "words": routing_words(manifest, block),
                "uses": [str(item) for item in (block.get("uses") or [])],
                "manifest": str(dest / "agent.yaml"),
                "private": manifest.get("visibility") == "private",
            }
        )
    rows.sort(key=lambda row: row["slug"])
    return {"version": 1, "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "limit": MAX_META, "agents": rows}


def routing_words(manifest: Dict[str, Any], block: Dict[str, Any]) -> List[str]:
    """Words that make the lookup hook name this agent. meta.words, when given, is the whole list:
    naming an agent in a chat is a routing decision, and search aliases ("資料", "対応", "hook") are too
    common for it. Without meta.words the aliases and intent keywords are used."""
    chosen = block.get("words") or [*(manifest.get("aliases") or []), *(manifest.get("intent_keywords") or [])]
    return sorted({str(word).strip().lower() for word in chosen if str(word).strip()})


def index_issues(index: Dict[str, Any]) -> List[str]:
    count = len(index.get("agents") or [])
    if count > MAX_META:
        return [f"{count} main agents are enabled; the limit is {MAX_META}. Turn a flag off before adding one"]
    return []


def write_index(index: Dict[str, Any], path: Optional[Path] = None) -> Path:
    target = path or INDEX_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def compose_load(slug: str, manifest: Dict[str, Any], dest: Path, *, files: Optional[Dict[str, Path]] = None,
                 agent_md: Optional[str] = None, chain: Optional[List[str]] = None) -> str:
    """What a chat reads to become this agent: the load files in full, then pointers to the rest.

    For an inheriting agent (`extends:`) the caller passes the resolved view: `files` maps each
    relative path to the parent's or the child's file, `agent_md` is parent AGENT.md + the child's
    specialisation, and `chain` is root-first. A child that is not itself a main agent still loads
    the files its parent's meta block names."""
    block = meta_block(manifest) or {}
    if not block and files is not None and isinstance(manifest.get("meta"), dict):
        block = manifest["meta"]
    loaded = load_files(block)
    parts: List[str] = [
        f"# MAIN AGENT LOADED: {slug} — {manifest.get('name', '')}",
        "You are now this agent for the rest of this chat. Follow it as your own role and method; "
        "the user's own instructions in the chat still come first.",
    ]
    if chain and len(chain) > 1:
        parts.append(
            f"Inherits: {' -> '.join(chain)}. Everything the parent has applies; the "
            "\"Client specialisation\" section and the child's own files add to it or override it."
        )

    def locate(rel: str) -> Path:
        return (files or {}).get(rel) or dest / rel

    for rel in loaded:
        if rel == "AGENT.md" and agent_md is not None:
            parts.append(f"===== AGENT.md (resolved: {' + '.join(chain or [slug])}) =====\n\n{agent_md.strip()}")
            continue
        path = locate(rel)
        if path.is_file():
            parts.append(f"===== {rel} ({path}) =====\n\n{path.read_text(encoding='utf-8').strip()}")
    others: List[str] = []
    if files is not None:
        for rel, path in sorted(files.items()):
            if rel.split("/", 1)[0] in ("references", "policies") and rel not in loaded \
                    and path.suffix in {".md", ".json", ".txt", ".yaml"}:
                others.append(f"- {path}")
    else:
        for folder in ("references", "policies"):
            root = dest / folder
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*")):
                rel = str(path.relative_to(dest))
                if path.is_file() and rel not in loaded and path.suffix in {".md", ".json", ".txt", ".yaml"}:
                    others.append(f"- {path}")
    custom = locate("custom.md")
    if custom.is_file() and "custom.md" not in loaded:
        others.insert(0, f"- {custom}  (lessons learned; read before starting)")
    if others:
        parts.append("===== Not loaded: read the one that owns the fact when you need it =====\n" + "\n".join(others[:60]))
    uses = [str(item) for item in (block.get("uses") or [])]
    if uses:
        lines = [f'- {name}: expert.py run {name} "<task>"  (or: expert.py load {name})' for name in uses]
        parts.append("===== Agents this one hands parts to =====\n" + "\n".join(lines))
    body = "\n\n".join(parts) + "\n"
    # Chats were seen piping this through `head` and reading only the top. Keep a full
    # copy on disk and say so in the first lines, which survive any truncation.
    saved = save_load_text(slug, body)
    lines = body.count("\n")
    notice = (
        f"FULL TEXT IS {lines} LINES / {len(body.encode('utf-8'))} BYTES. You must read all of it. If your command "
        f"cut this output (head, cut, tail, a pipe), open the saved copy in full now: {saved}\n\n"
    )
    return notice + body


def save_load_text(slug: str, body: str) -> Path:
    target = RECEIPT_DIR / "text" / (slug.replace("/", "__") + ".md")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    except OSError:
        pass
    return target


def current_session() -> Optional[str]:
    """The calling chat's session id, when the command is run from inside a Claude or Codex chat."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or None


def receipt_path(session: str) -> Path:
    safe = "".join(ch for ch in session if ch.isalnum() or ch in "-_")
    return RECEIPT_DIR / f"{safe}.json"


def read_receipt(session: str) -> Dict[str, Any]:
    try:
        data = json.loads(receipt_path(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_receipt(session: str, slug: Optional[str], reason: str = "") -> Path:
    """Record that this chat loaded `slug`, or (slug None) looked and found that none fits."""
    data = read_receipt(session)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if slug:
        loaded = data.setdefault("loaded", {})
        loaded[slug] = stamp
        data.pop("none", None)
    else:
        data["none"] = {"at": stamp, "reason": reason}
    data["session"] = session
    path = receipt_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path
