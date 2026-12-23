"""`expert.py ref <ref>...`: open a reference a persona cited, whatever kind it is.

A nudge (or any persona) cites what it found as short refs instead of pasting it. The agent opens each one with a single command:
    wiki:<slug>/<page>[#<fact id>]   a wiki page, or one fact on it
    wiki:<page>[#<fact id>]          same, persona from ONE_CHAT_AGENT_SLUG or 'nudge'
    entry:<id>                       one chat-history entry with context (recall/recall.py show)
    session:<id>                     where a past chat lives, its first asks
    <path> or <url>                  printed as-is
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from . import settings

REF_RE = re.compile(r"\b(?:wiki:[\w./-]+(?:#[0-9a-f]{6,12})?|entry:\d+|session:[0-9a-f][0-9a-f-]{7,})")


def find_refs(text: str) -> list[str]:
    return list(dict.fromkeys(REF_RE.findall(text)))


def _wiki(ref: str, agent_dir: Callable[[str], Path], load_manifest: Callable[[str], dict]) -> str:
    from .wiki import Wiki
    body = ref[len("wiki:"):]
    body, _, fact = body.partition("#")
    slug, _, page = body.rpartition("/")
    slug = slug or os.environ.get("ONE_CHAT_AGENT_SLUG") or "nudge"
    spec = (load_manifest(slug) or {}).get("wiki") or {}
    w = Wiki(agent_dir(slug), os.environ.get("AGENT", "ref"), spec=spec if isinstance(spec, dict) else {})
    pf = w.pages / f"{page}.md"
    if not pf.exists():
        cands = [f for f in w.pages.glob(f"{page}*.md")] or [f for f in w.pages.glob("*.md") if page.startswith(f.stem)]
        if len(cands) == 1:
            page = cands[0].stem
    facts, _ = w.facts_of(page, include_retired=True)
    if fact:
        hit = [f for f in facts if str(f.get("id", "")).startswith(fact)]
        if hit:
            w.touch_usage([page])
            return f"[{ref}] {hit[0]['text']}"
    pfile = w.pages / f"{page}.md"
    if not pfile.exists():  # a model often shortens a long slug: accept one unambiguous prefix match
        cands = [f for f in w.pages.glob(f"{page}*.md")] or [f for f in w.pages.glob("*.md") if page.startswith(f.stem)]
        if len(cands) == 1:
            pfile, page = cands[0], cands[0].stem
    if not pfile.exists():
        near = w.similar_pages(page)
        return f"[{ref}] no such page" + (f"; similar: {', '.join(near)}" if near else "")
    w.touch_usage([page])
    return f"[{ref}]\n{pfile.read_text()[:6000]}"


def _entry(ref: str) -> str:
    eid = ref.split(":", 1)[1]
    res = subprocess.run([sys.executable, str(settings.KIT / "recall" / "recall.py"), "show", eid],
                         capture_output=True, text=True, timeout=120)
    return f"[{ref}]\n" + (res.stdout.strip() or res.stderr.strip())[:8000]


def _session(ref: str) -> str:
    sid = ref.split(":", 1)[1]
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    paths = list(claude.glob(f"*/{sid}*.jsonl")) + list(codex.rglob(f"rollout-*{sid}*.jsonl"))
    if not paths:
        return f"[{ref}] no transcript on this machine; try: recall.py search \"<topic>\" (results show session ids)"
    p = paths[0]
    asks = []
    for line in p.read_text(errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        m = r.get("message") or {}
        if r.get("type") == "user" and isinstance(m.get("content"), str) and not m["content"].startswith("<"):
            asks.append(m["content"].strip().replace("\n", " ")[:300])
        pl = r.get("payload") or {}
        if pl.get("type") == "message" and pl.get("role") == "user":
            t = " ".join(c.get("text", "") for c in pl.get("content") or [] if isinstance(c, dict))
            if t and not t.startswith("<"):
                asks.append(t.strip().replace("\n", " ")[:300])
        if len(asks) >= 6:
            break
    return f"[{ref}] {p}\n" + "\n".join(f"- {a}" for a in asks)


def resolve(ref: str, agent_dir: Callable[[str], Path], load_manifest: Callable[[str], dict]) -> str:
    try:
        if ref.startswith("wiki:"):
            return _wiki(ref, agent_dir, load_manifest)
        if ref.startswith("entry:"):
            return _entry(ref)
        if ref.startswith("session:"):
            return _session(ref)
    except Exception as exc:  # one bad ref must not hide the others
        return f"[{ref}] could not open: {exc}"
    return f"[{ref}]"


def register_parser(sub: Any) -> None:
    r = sub.add_parser("ref", help="Open references a persona cited: wiki:<slug>/<page>#<id>, entry:<id>, session:<id>")
    r.add_argument("refs", nargs="+")


def run_command(args: Any, *, agent_dir: Callable[[str], Path], load_manifest: Callable[[str], dict]) -> int:
    refs = [x for a in args.refs for x in (find_refs(a) or [a])]
    print("\n\n".join(resolve(x, agent_dir, load_manifest) for x in refs))
    return 0
