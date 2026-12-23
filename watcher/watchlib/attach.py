"""Attach an agent persona to a live Claude Code or Codex session, and talk to it.

    watcher.py attach <slug> [--focus TEXT]   start (or reuse) one detached watcher for THIS session
    watcher.py tell <slug> "message"          main agent -> attached persona (answer comes back the same way)
    watcher.py attached                       list attachments and whether their watcher is alive
    watcher.py detach <slug>                  stop the watcher for this session
    watcher.py pause <slug> / play <slug>     silence the persona without detaching / resume it

The watcher reads the host's own transcript (Claude: ~/.claude/projects/*/<id>.jsonl, Codex:
~/.codex/sessions/**/rollout-*-<id>.jsonl). On each trigger it runs the persona over a digest of
the session (`expert.py run <slug>`), and delivers anything the persona wants said:

  * Claude: sent straight into the chat as a cross-session message (claude_peer_send); only when that
    fails is it appended to <state>/<slug>/<host>-<id>.out.log for `watcher.py listen`.
  * Codex: appended to out.log and pushed into the live thread through the local app-server daemon
    (turn/steer while a turn runs, turn/start when idle).
  * every delivered message (incl. PARKED / DETACHED notices) is also recorded in <host>-<id>.sent.log.

Triggers: a finished turn, a turn gone quiet mid-task (stall), a `tell` from the main agent, and
(with `greet: true`) one up-front ATTACH_BRIEF right after attaching.

Per-persona tuning lives in agent.yaml (all optional):

    attach:
      prefer: {claude: claude:sonnet, codex: codex:default}  # same family as the host session
      stall_minutes: 10        # 0 disables the stall trigger
      silent_when: ["VERDICT: ON_TRACK"]   # persona output starting with one of these is not delivered
      speak_when: ["\nNEXT:"]              # ...unless it contains one of these (it still has orders)
      max_unanswered: 3        # stop speaking after this many deliveries with no new user message (0 = never)
      write: true              # give the persona a shell (needed for recall.py search etc.)
      timeout: 300
      greet: false             # once per attachment, after the context brief: brief the agent up front (never silent)
      context:                 # once per attachment: ask another persona what this chat's work is part of
        agent: my-projects     # one of your own experts; its answer is fed to every review
        ask: "..."             # extra instruction for it (optional)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import shlex
import uuid
from hashlib import sha256
import subprocess
import sys
import threading
import time
import fcntl
import tempfile
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from expertlib import settings

from . import mission, handover, attach_consent, nudge_restore, transcript_cache, typed_ledger
from .attach_jobs import ChildProcesses, CancelledReview

HOME = Path.home()
STATE_ROOT = settings.DATA / "watcher" / "attach"
EXPERT_CMD = [sys.executable, str(settings.EXPERTS / "expert.py")]            # runs the persona
WATCHER_CMD = [sys.executable, str(settings.KIT / "watcher" / "watcher.py")]  # this tool itself
CLAUDE_ROOT = HOME / ".claude" / "projects"
# With CODEX_HOME set, the transcripts are there. Reading only ~/.codex would make an explicit /nudge
# in such a chat invisible to the consent checks.
CODEX_ROOT = Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser() / "sessions"
CODEX_SOCK = HOME / ".codex" / "app-server-control" / "app-server-control.sock"
CODEX_IPC_SOCK = HOME / ".codex" / "ipc" / "ipc.sock"
CODEX_BIN = os.environ.get("ONE_CHAT_CODEX_BIN") or __import__("shutil").which("codex") or "/opt/homebrew/bin/codex"  # headless fallback: codex exec resume
CODEX_OPEN_THREAD = ["open", "-g"]  # + codex://threads/<id>: opens a thread in the app without raising it

POLL_S = 4
SETTLE_S = 6
TRANSCRIPT_RESOLVE_S = 60  # re-find the transcript this often (or when it vanishes), not every poll
SCREEN_REFRESH_S = 60      # re-read the Orca screen this often while the transcript is unchanged
HANDOVER_REFRESH_S = 300   # re-prepare an unchanged handover this often (project docs are not fingerprinted)
HANDOVER_PREPARE_TRIGGER = (
    "HANDOVER_PREPARE: Before the main session can work, read candidate-sources.md "
    "and project-context.json. Use registered workfiles/runbooks and the matching persona "
    "to establish the actual machine, network and account/tool route. Project matches "
    "are candidates: exclude quoted examples, cancelled work and unrelated environments. "
    "Read the complete request, research any missing relevant practices, and WRITE "
    "supplement.md with a '## Planned activities' section mapping EVERY planned "
    "activity to applicable practices and source references. Give work order and "
    "review changed requests/context/sources: update practices or append a review "
    "explaining why the existing practices still cover the changes. "
    "label unknowns. Exclude unrelated visual/client rules. Creating a placeholder "
    "or asking the main agent to author your handover is insufficient. Your reply goes to the main agent "
    "like any review: VERDICT: ON_TRACK if you have nothing for it.")
ORCA_REFUSED_RETRY_S = 3
ORCA_DRAFT_IDLE_S = 20  # unchanged this long means the text is just sitting there, not being typed
ORCA_CLEAR_KEYS = "\x05\x0b\x15\x7f"  # end of line, kill forward, kill back, join with the line above
ORCA_RESTORE_TRIES = 8
ORCA_RESTORE_PIECE = 100
ORCA_CHIP = re.compile(r"\[(?:Pasted|Image)[^\]]*\]")  # its content is not on screen, so it could not be put back
GREET_WAIT_S = 600  # a greeting waits for the context brief at most this long
GREET_DEADLINE_S = 300  # after this, a chat with no greeting gets a plain notice: Nudge never stays silent after /nudge
GREET_MAX_ATTEMPTS = 2  # persona runs spent on one greeting before the plain notice takes over
# these are someone waiting for an answer. A sign-off that cannot be
# accepted yet must not eat the message; only unsolicited reviews may end quietly.
DIRECT_TRIGGERS = ("ATTACH_BRIEF", "ASK", "MESSAGE FROM USER", "REATTACHED", "USER_RESET")
HANDOVER_PREPARE_GAP_S = 300  # at most one briefing preparation per session this often
GREET_TRIGGER = ("ATTACH_BRIEF (you were just attached: brief the main agent up front on the standard practices "
                 "for this work and how to proceed; don't wait for a mistake)")
REATTACH_TRIGGER = ("REATTACHED (the user ran /{slug} again on this chat while you were {when}. That is the user telling "
                    "you that you have been too soft: the work is not really finished or not pushed hard enough. Review "
                    "now, find what is still missing or unproven, and push it; do not accept 'finished' without real "
                    "evidence. Store the lesson in nudge-corrections: what you accepted that you shouldn't have)")
USER_MESSAGE_TRIGGER = ("MESSAGE FROM USER (they typed `/{slug} <text>` on this chat): \"{text}\". It is addressed to "
                        "you, the officer: something to do, or to keep in mind from now on. Act on it now in this review "
                        "(push the agent accordingly). If it is a lasting rule, preference or lesson beyond this one chat, "
                        "save it in your wiki first")
GREET_MESSAGE = (" the user's words when attaching you: \"{text}\". Take them into the brief; if they are a lasting rule or "
                 "lesson beyond this chat, save them in your wiki (expert.py wiki {slug} add <page> \"...\").")
IDLE_EXIT_S = 12 * 3600  # legacy ceiling; per-persona attach.idle_hours (default 3) is what applies
DEFAULTS = {
    "prefer": {"claude": "claude:sonnet", "codex": "codex:default"},
    "stall_minutes": 10,
    "silent_when": ["SILENT"],  # personas declare their own (nudge: "VERDICT: ON_TRACK")
    "speak_when": [],          # substrings that force delivery even under a silent_when verdict
    "max_unanswered": 3,
    "write": True,
    "timeout": 300,
    "require_handover": False, # main session reads the versioned practices wiki before implementation
    "require_explicit_attach": False, # direct user opt-in in the exact target session
    "greet": False,            # once per attachment: brief the main agent up front (ATTACH_BRIEF), never silent
    # Lifecycle
    "visuals": False,          # list the session's newest images (inline screenshots saved to files) in each brief
    "visuals_limit": 6,
    "mission_check": False,    # persistent full-request PM scope + per-item evidence before sign-off
    "done_check": False,       # hold the first DONE: deliver the persona's CHECK question; the next turn must prove it works
    "done_signoff": "",        # appended to the persona's DONE message (it is delivered, then the watcher exits)
    "detach_when": [],         # persona output starting with one of these = mission done -> detach and exit
    "idle_hours": 3,           # exit when the session transcript hasn't changed for this long
    "park_after_idle": 2,      # stop delivering after N deliveries that produced zero agent work (no tool calls)
    "max_per_hour": 8,         # stop delivering past N deliveries/hour with no user message (runaway loop)
    "followup_minutes": [4, 15, 60],
    # What the session is waiting on, read from the persona's `WAITING:` line ("none" | "<kind>: <what>").
    "waiting_line": "WAITING:",
    "notify": None,            # e.g. {cmd: [notifyme, send, nudge], kinds: [user], after_minutes: 10}  # after a finished turn with no activity since: look again after each of these minutes
    "claude_direct": True,     # Claude host: deliver via SendMessage (cross-session message); out.log is the record
    "wiki_brief": True,        # put the persona's own wiki brief (for this chat's project) into every review
    "internal_lines": [],      # persona bookkeeping line prefixes stripped before delivery (kept in sent.log)
    "lean": True,              # child runs without host CLAUDE.md / memory / MCP / skills / hooks / AGENTS.md
    "lean_tools": ["Bash", "Read"],  # Claude tools the persona keeps when lean (shell for lookups)
    "keep_transcripts": True,  # keep every review like any chat (recall.py search indexes them)
    "transcripts_max_mb": 300,  # cap on the persona's own transcript folder; oldest deleted first
    # A delivered review must start with one of these (else it is logged, not delivered; ASK replies and
    # the greeting are exempt).
    "headers": ["VERDICT:", "REPLY"],
    # Re-run once when a review learned nothing (empty wiki, no history hit, WIKI none), or accepted a
    # push-back without storing the correction. Off by default; personas with a wiki turn it on.
    "enforce_learning": False,
    "enforce_on": ["VERDICT: NUDGE"],  # outputs whose head starts with these get the empty-wiki check
}
NOISE_PREFIXES = (
    "<environment_context>", "<user_instructions>", "# AGENTS.md", "<system-reminder>",
    "<command-name>", "<local-command-stdout>", "<permissions instructions>", "Caveat:",
    "<task-notification>", "<command-message>", "<local-command-caveat>", "Base directory for this skill",
    "[Request interrupted", "[Image:",
)


# ---------------------------------------------------------------- session discovery + digest

def detect_host(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return "claude"


def _claude_format(host: str) -> bool:
    return host == "claude"


def session_from_env(host: str) -> Optional[str]:
    return os.environ.get({"codex": "CODEX_THREAD_ID"}.get(host, "CLAUDE_CODE_SESSION_ID"))


def claude_homes() -> list[Path]:
    """Every Claude Code config dir live sessions may run under: $CLAUDE_CONFIG_DIR, ~/.claude, and any folder
    listed in settings.json `claude_homes` (for people who keep more than one account)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    homes: list[Path] = []
    for h in ([Path(env)] if env else []) + [HOME / ".claude"] + [Path(h).expanduser() for h in settings.get("claude_homes") or []]:
        if h.is_dir() and h not in homes:
            homes.append(h)
    return homes


def claude_registry(session: str) -> tuple[Optional[dict], Optional[Path]]:
    """(registry entry, config dir it lives in) for a Claude session, preferring an entry whose pid is alive."""
    found: tuple[Optional[dict], Optional[Path]] = (None, None)
    for h in claude_homes():
        reg = h / "sessions"
        for f in reg.glob("*.json") if reg.is_dir() else []:
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if d.get("sessionId") != session:
                continue
            try:
                os.kill(int(d.get("pid") or 0), 0)
                return d, h
            except (OSError, ValueError):
                found = found if found[0] else (d, h)
    return found


def claude_transcripts(pattern: str) -> list[Path]:
    """Transcripts matching `pattern` under projects/ in every Claude config dir, ~/.claude first. Profiles
    usually symlink projects/ to ~/.claude/projects, so a resolved dir is searched once."""
    roots = [CLAUDE_ROOT] + [h / "projects" for h in claude_homes() if h != HOME / ".claude"]
    seen: set[Path] = set()
    out: list[Path] = []
    for r in roots:
        d = r.resolve()
        if d in seen or not d.is_dir():
            continue
        seen.add(d)
        out += r.glob(pattern)
    return out


def claude_home_of(session: str) -> Optional[Path]:
    """The config dir a Claude session runs under (registry first, then wherever its transcript is)."""
    _, home = claude_registry(session)
    if home:
        return home
    hits = claude_transcripts(f"*/{session}.jsonl")
    return hits[0].parent.parent.parent if hits else None


def claude_env(home: Optional[Path], drop: Iterable[str] = ()) -> dict:
    """os.environ for a `claude` child that must run under `home`, so SendMessage sees that home's peers."""
    env = {k: v for k, v in os.environ.items() if k not in drop}
    if home and home != HOME / ".claude":
        env["CLAUDE_CONFIG_DIR"] = str(home)
    elif home:
        env.pop("CLAUDE_CONFIG_DIR", None)
    return env


def claude_cmd() -> list[str]:
    return [CLAUDE_BIN]


def _newest(paths: Iterable[Path]) -> Optional[Path]:
    files = [p for p in paths if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def find_transcript(host: str, session: Optional[str], cwd: str) -> Optional[Path]:
    if host == "codex":
        if session:  # a named session never falls back to some other chat's transcript
            return _newest(CODEX_ROOT.glob(f"*/*/*/rollout-*{session}.jsonl"))
        recent = sorted(CODEX_ROOT.glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:40]
        for path in recent:
            try:
                with path.open() as fh:
                    if json.loads(fh.readline()).get("payload", {}).get("cwd") == cwd:
                        return path
            except (OSError, ValueError):
                continue
        return None
    if session:
        return _newest(claude_transcripts(f"*/{session}.jsonl"))
    slug = "-" + cwd.strip("/").replace("/", "-").replace(".", "-")
    return _newest(claude_transcripts(f"{slug}/*.jsonl"))


def _clip(text: Any, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _is_noise(text: str) -> bool:
    return not text.strip() or text.lstrip().startswith(NOISE_PREFIXES)


def _records(path: Path) -> Iterable[tuple[int, dict]]:
    with path.open(errors="replace") as fh:
        for n, line in enumerate(fh):
            try:
                yield n, json.loads(line)
            except ValueError:
                continue


IMAGE_PATH_RE = re.compile(r"(?<![\w/])(/[\w.\-/~@%+()\u3000-\u9fff]{1,400}?\.(?:png|jpe?g|webp|gif))\b", re.I)
_IMG_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


def _inline_images(obj: Any) -> Iterable[tuple[str, str]]:
    """(media_type, base64) for every image inside one transcript record: Claude content blocks
    ({"type": "image", "source": {"type": "base64", ...}}) and Codex data URLs ({"type": "input_image"})."""
    if isinstance(obj, dict):
        src = obj.get("source")
        if obj.get("type") == "image" and isinstance(src, dict) and src.get("data"):
            yield src.get("media_type") or "image/png", src["data"]
            return
        url = obj.get("image_url")
        if obj.get("type") == "input_image" and isinstance(url, str) and url.startswith("data:image/"):
            head, _, data = url.partition(",")
            yield head[5:].split(";", 1)[0], data
            return
        for v in obj.values():
            yield from _inline_images(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _inline_images(v)


def _plain_strings(obj: Any) -> Iterable[str]:
    """Every short string in a record, skipping image payloads (base64 would swamp a path search)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("data", "base64", "image_url", "source") and not isinstance(v, (dict, list)):
                continue
            if k == "source" and isinstance(v, dict) and v.get("type") == "base64":
                continue
            yield from _plain_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _plain_strings(v)
    elif isinstance(obj, str) and len(obj) < 20000:
        yield obj


def session_images(host: str, path: Path, dest: Path, limit: int = 6) -> list[str]:
    """The newest images the session looked at or made, as files the persona can hand to a vision
    agent: inline screenshots are written to `dest` (named by their order in the session, so
    iterations compare), image paths named in tool calls are listed if they exist. Newest last."""
    import base64
    import hashlib
    found: list[tuple[int, str]] = []  # (order, path)
    seen: set[str] = set()
    order = 0
    for n, rec in _records(path):
        if rec.get("isSidechain"):
            continue
        body = rec.get("message") if _claude_format(host) else rec.get("payload")
        for media, data in _inline_images(body):
            order += 1
            key = hashlib.sha1(data[:4096].encode()).hexdigest()[:12]
            if key in seen:
                continue
            seen.add(key)
            found.append((order, f"inline:{media}:{key}:{n}"))
        for m in (x for t in _plain_strings(body) if "." in t for x in IMAGE_PATH_RE.findall(t)):
            if m not in seen and not m.startswith(str(dest)) and "/Documents/Private/" not in m:  # never hand IDs/signatures out
                order += 1
                seen.add(m)
                found.append((order, m))
    out: list[str] = []
    for order, ref in found:
        if ref.startswith("inline:"):
            out.append(ref)
        elif Path(ref).is_file():
            out.append(ref)
    out = out[-limit:]
    if not out:
        return []
    dest.mkdir(parents=True, exist_ok=True)
    wanted = {r for r in out if r.startswith("inline:")}
    files: dict[str, str] = {}
    if wanted:
        for n, rec in _records(path):
            body = rec.get("message") if _claude_format(host) else rec.get("payload")
            for media, data in _inline_images(body):
                key = hashlib.sha1(data[:4096].encode()).hexdigest()[:12]
                ref = f"inline:{media}:{key}:{n}"
                if ref in wanted and ref not in files:
                    f = dest / f"line{n:06d}-{key}.{_IMG_EXT.get(media, 'png')}"
                    if not f.exists():
                        try:
                            f.write_bytes(base64.b64decode(data))
                        except (ValueError, OSError):
                            continue
                    files[ref] = str(f)
    return [files.get(r, r) for r in out if not r.startswith("inline:") or r in files]


def _claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return " ".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")


def iter_events(host: str, path: Path, result_chars: int = 240) -> Iterable[tuple[str, str]]:
    """(role, text) for USER / AGENT / TOOL / RESULT, oldest first. Parsed once per transcript version
    (transcript_cache): digest, mission archive and tool_count re-read it on idle passes."""
    return iter(transcript_cache.cached(path, "iter_events", (host, result_chars),
                                        lambda: tuple(_iter_events(host, path, result_chars)), mutable=False))


def _iter_events(host: str, path: Path, result_chars: int = 240) -> Iterable[tuple[str, str]]:
    for _, rec in _records(path):
        if _claude_format(host):
            att_rec = rec.get("attachment") if rec.get("type") == "attachment" else None
            if isinstance(att_rec, dict) and att_rec.get("type") == "queued_command" and att_rec.get("prompt"):
                # A message the user typed while the agent was mid-turn (absorbed into the running turn).
                text = str(att_rec["prompt"])
                if not _is_noise(text):
                    yield ("USER", "(mid-turn) " + text)
                continue
            if rec.get("type") not in ("user", "assistant") or rec.get("isSidechain"):
                continue
            content = (rec.get("message") or {}).get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for block in content or []:
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text", "")
                    if rec["type"] == "user" and _is_noise(text):
                        continue
                    yield ("USER" if rec["type"] == "user" else "AGENT", text)
                elif btype == "tool_use":
                    yield ("TOOL", f"{block.get('name')}({_clip(json.dumps(block.get('input', {}), ensure_ascii=False), 220)})")
                elif btype == "tool_result":
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                    yield ("RESULT", ("[error] " if block.get("is_error") else "") + _clip(body or "", result_chars))
        else:
            if rec.get("type") != "response_item":
                continue
            p = rec.get("payload") or {}
            ptype = p.get("type")
            if ptype == "message" and p.get("role") in ("user", "assistant"):
                text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
                if p["role"] == "user" and _is_noise(text):
                    continue
                yield ("USER" if p["role"] == "user" else "AGENT", text)
            elif ptype in ("function_call", "custom_tool_call"):
                yield ("TOOL", f"{p.get('name')}({_clip(p.get('arguments') or p.get('input') or '', 220)})")
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                out = p.get("output")
                if isinstance(out, dict):
                    out = out.get("content") or json.dumps(out, ensure_ascii=False)
                yield ("RESULT", _clip(out or "", result_chars))


def digest(host: str, path: Path, max_chars: int = 24000, own_prefix: str = "", own: frozenset = frozenset()) -> str:
    """Every real user message (the mission), then the tail of the session within budget."""
    limits = {"USER": 1500, "AGENT": 900}
    events = mark_own(iter_events(host, path), own_prefix, own) if own else list(iter_events(host, path))
    asks = [_clip(t, 400) for r, t in events if r == "USER" and not typed_ledger.is_own(t, own_prefix, own)]
    ask_block, used_asks = [], 0
    for a in reversed(asks):  # keep the newest asks if there are very many
        if used_asks + len(a) > max_chars // 4:
            ask_block.append("… (older asks omitted)")
            break
        ask_block.append(f"{len(asks) - len(ask_block)}. {a}")
        used_asks += len(a)
    ask_block.reverse()
    lines = [f"[{role}] {_clip(text, limits.get(role, 400))}" for role, text in events]
    kept, used = [], used_asks
    for line in reversed(lines):
        if used + len(line) > max_chars:
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    out = [f"# host={host} transcript={path.name} events={len(lines)} shown={len(kept)}",
           "## EVERY MESSAGE THE USER TYPED (oldest first) = the mission", *ask_block,
           "## SESSION TAIL"]
    if len(kept) < len(lines):
        out.append("[… earlier turns omitted …]")
    return "\n".join(out + kept)


def mission_archive(host: str, path: Path, archive: Path, prefix: str, extras=(), own: frozenset = frozenset()) -> str:
    """Keep complete asks even when later transcript compaction removes the beginning."""
    with open(str(archive) + ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = json.loads(archive.read_text()) if archive.exists() else []
        for role, text in list(iter_events(host, path)) + [("USER", t) for t in extras if t]:
            if role == "USER" and not typed_ledger.is_own(text, prefix, own, anywhere=False) and text not in saved:
                saved.append(text)
        content = json.dumps(saved, ensure_ascii=False, indent=2) + "\n"
        if archive.exists() and archive.read_text() == content:
            return content
        fd, name = tempfile.mkstemp(prefix=archive.name, suffix=".tmp", dir=archive.parent)
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        os.replace(name, archive)
        return content


def prepare_handover(att, agent_dir, cfg, path, focus=""):
    archive = att.dir / f"{att.host}-{att.session}.requests.json"
    att.dir.mkdir(parents=True, exist_ok=True)
    extras = [focus] if focus else []
    if att.user_inbox.exists():
        for line in att.user_inbox.read_text().splitlines():
            try:
                message = json.loads(line).get("text")
                if message:
                    extras.append(message)
            except (ValueError, AttributeError):
                continue
    # The archive keeps what it ever saved, so a message saved before the ledger could read it is skipped here too.
    requests = [r for r in json.loads(mission_archive(att.host, path, archive, att.prefix, extras, own=att.own_typed()))
                if not typed_ledger.is_own(r, "", att.own_typed(), anywhere=False)]
    context = att.dir / f"{att.host}-{att.session}.context.md"
    project = None
    if att.slug == "nudge":
        from .project_context import discover_project_context
        project = discover_project_context(handover.briefing_requests(requests, att.slug), cwd=att.load().get("cwd"))
    return handover.prepare(agent_dir, att.slug, att.host, att.session, requests,
                            context.read_text() if context.exists() else "", cfg.get("_wiki_spec") or {},
                            cfg.get("handover_pages") or [], project_context=project)


def normalize_output(out: str) -> str:
    """Strip a code fence a model wrapped its whole reply in, and any narration before the verdict
    line ("Wiki already holds the answer."), so the verdict line is the first line. A preamble made the
    watcher treat a real nudge as headerless and drop it."""
    lines = out.strip().splitlines()
    first = next((i for i, l in enumerate(lines) if l.strip().upper().startswith("VERDICT:")), None)
    if first:
        lines = lines[first:]
    while lines and (not lines[0].strip() or lines[0].strip().startswith("```")):
        lines.pop(0)
    while lines and (not lines[-1].strip() or lines[-1].strip() == "```"):
        lines.pop()
    return "\n".join(lines)


def session_name(host: str, session: str, cwd: str) -> str:
    """A human name for the chat: Claude's own session title if it has one, else the folder name."""
    if host == "claude":
        d, _ = claude_registry(session)
        if d and d.get("name"):
            return str(d["name"])
    return Path(cwd).name or session[:8]


CLAUDE_BIN = os.environ.get("ONE_CHAT_CLAUDE_BIN") or "claude"


def claude_peer_name(session: str) -> Optional[str]:
    """The name other Claude sessions use to message this one (its title in <config dir>/sessions)."""
    d, _ = claude_registry(session)
    return str(d["name"]) if d and d.get("name") else None


def claude_peer_send(session: str, message: str, timeout: int = 150) -> str:
    """Deliver straight into a live Claude Code session, the way one Claude session messages another:
    a lean headless Haiku run whose only tool is SendMessage. Returns 'sent' or raises."""
    name = claude_peer_name(session)
    if not name:
        raise RuntimeError("session has no peer name in any Claude config dir's sessions/")
    prompt = ("Use the SendMessage tool exactly once, then stop. to = " + json.dumps(name) + ". message = the text "
              "between <msg> and </msg>, copied VERBATIM (every line, nothing added or removed).\n<msg>\n"
              + message + "\n</msg>\nAfter the call, print only the word SENT if it succeeded, otherwise the error.")
    home = claude_home_of(session)
    res = subprocess.run(claude_cmd() + ["-p", prompt, "--model", "haiku", "--tools", "SendMessage",
                          "--permission-mode", "bypassPermissions", "--strict-mcp-config", "--setting-sources", "",
                          "--disable-slash-commands", "--no-session-persistence",
                          "--system-prompt", "You deliver one message verbatim with SendMessage and nothing else."],
                         capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                         env=claude_env(home, drop=("CLAUDE_CODE_SESSION_ID",)))
    if res.returncode != 0 or res.stdout.strip().upper() != "SENT":
        raise RuntimeError((res.stdout or res.stderr).strip()[-200:] or f"exit {res.returncode}")
    return "sent"


def parse_waiting(out: str, marker: str) -> tuple[str, str]:
    """('user', 'merge PR #3') from 'WAITING: user: merge PR #3'; ('', '') for none / missing."""
    for line in out.splitlines():
        if line.strip().upper().startswith(marker.upper()):
            body = line.strip()[len(marker):].strip()
            if not body or body.lower().startswith("none"):
                return "", ""
            kind, _, what = body.partition(":")
            return kind.strip().lower(), what.strip() or body
    return "", ""


NOW_MAX = 140
POINT_MAX = 80
PROJECT_MAX = 160
STATUS_VALUES = ("working", "needs_user", "waiting", "done", "idle")
STATUS_REASON_MAX = 80
JA = "natural Japanese (日本語; keep proper nouns, product names and titles verbatim)"  # what show-plan and attached print
NOW_REQUEST = ("\nNOW LINE: requested (add the NOW: line per your output contract: ONE short sentence, ≤ 90 "
               "characters, on what the main session is doing right now, in " + JA + ")\n")
POINT_REQUEST = ("\nPOINT LINE: requested (add the POINT: line per your output contract: the whole session's point "
                 "in one very plain sentence, ≤ 60 characters, in " + JA + "; keep it the same as last time unless "
                 "the session's purpose truly changed)\n")
PROJECT_MARKER = "\nPROJECT LINE: requested"


def known_projects(agent_dir: Optional[Path] = None, slug: str = "nudge", spec: Optional[dict] = None) -> list:
    """Your project list, from the command in settings.json `projects_cmd`. No command = the PROJECT line is not asked for."""
    if agent_dir is None or not ((spec or {}).get("projects_cmd") or settings.get("projects_cmd")):
        return []
    from expertlib.wiki import Wiki
    return [{"id": str(p["id"]), "name": str(p["name"])} for p in Wiki(agent_dir, slug, spec=spec or {}).projects()
            if p.get("id") and p.get("name")]


def project_request(state: Optional[dict], projects: list) -> str:
    """PROJECT request with the exact choices."""
    cur = (state or {}).get("project") or {}
    rejected = (state or {}).get("project_rejected")
    return (PROJECT_MARKER + " (add the PROJECT: line per your output contract, choosing from the projects "
            "below. Write `PROJECT: <exact title> | <id> | <optional sub-part>` — title and id copied exactly from the "
            "list — or `PROJECT: Private` for personal/non-work. Use a broad umbrella project only when the "
            "session truly spans several of its projects. A sub-area goes ONLY in the sub-part, never in the title; "
            "give a sub-part only when the session clearly works on a named "
            "sub-area, and keep the same project and sub-part unless the work moves.)\n"
            + (f"YOUR LAST PROJECT LINE WAS REJECTED ({rejected}): pick an exact title and id from the list.\n"
               if rejected else "")
            + (f"CURRENT PROJECT: {cur.get('title')} | {cur.get('id')} | {cur.get('sub') or ''}\n"
               if cur.get("id") else "")
            + "PROJECTS (title | id):\n" + "\n".join(f"- {p['name']} | {p['id']}" for p in projects) + "\n")


def _pnorm(text: str) -> str:
    import unicodedata
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split()).strip().lower()


def parse_project(out: str, projects: list, previous: Optional[dict] = None, fallback: bool = False) -> tuple:
    """('ok', project) | ('invalid', why) | (None, None) from `PROJECT: <title> | <id> | <sub>` or `PROJECT: Private`.
    The id wins when it matches; then the exact (normalized) title. With fallback=True an unknown title takes the
    closest project title instead (used after one rejected re-ask)."""
    line = next((l.strip()[len("PROJECT:"):].strip() for l in out.splitlines() if l.strip().startswith("PROJECT:")), None)
    if line is None:
        return None, None
    line = line.strip("`\"'“” ")
    if not line or line.startswith("<"):
        return None, None
    if _pnorm(line) in ("private", "プライベート", "個人"):
        return "ok", {"title": "Private", "id": None, "sub": "", "text": "Private"}
    cells = [c.strip() for c in line.split("|")]
    title = re.sub(r"\s*[（(]推定[)）]\s*$", "", cells[0]).strip()
    pid = re.sub(r"[^0-9a-f]", "", cells[1].lower()) if len(cells) > 1 else ""
    sub = " ".join(" | ".join(cells[2:]).split()) if len(cells) > 2 else ""
    if not pid and "›" in title:  # older free-text form: title › sub
        title, _, legacy = title.partition("›")
        title, sub = title.strip(), sub or legacy.strip()
    found = next((p for p in projects if pid and len(pid) >= 8 and p["id"].replace("-", "").startswith(pid)), None) \
        or next((p for p in projects if _pnorm(p["name"]) == _pnorm(title)), None)
    if not found and fallback and title:
        import difflib
        names = {_pnorm(p["name"]): p for p in projects}
        close = difflib.get_close_matches(_pnorm(title), list(names), n=1, cutoff=0.4)
        found = names[close[0]] if close else None
    if not found:
        return "invalid", f"unknown project {title[:60]!r}"
    if not sub and previous and previous.get("id") == found["id"]:
        sub = previous.get("sub") or ""  # stable per session: a blank sub-part keeps the one already set
    sub = fit_card_text(sub, 60) if sub else ""
    # text is the same `title | id | sub` line the persona writes, so any reader can resolve it by id
    return "ok", {"title": found["name"], "id": found["id"], "sub": sub,
                  "text": f"{found['name']} | {found['id']}" + (f" | {sub}" if sub else "")}
STATUS_REQUEST = ("\nSTATUS LINE: requested (add the STATUS: line per your output contract: exactly one of working | "
                  "needs_user <what they must do> | waiting <on what> | done | idle, reason ≤ 60 characters in " + JA + " (the keyword stays English); needs_user only for "
                  "what only the user can give (incl. when the agent's last message asks them for it), never for a "
                  "question with a sensible default)\n")


CARD_HARD_MAX = 240
_CLAUSE_END = re.compile(r"[。．！？!?;；、，,]|\.(?=\s|$)")


def fit_card_text(text: str, limit: int) -> str:
    """Never a mid-word cut or an ellipsis: over `limit`, end at the last sentence or
    clause boundary inside it; with none, keep the full text up to CARD_HARD_MAX, then the last boundary or
    space inside that."""
    if len(text) <= limit:
        return text
    for cap in (limit, CARD_HARD_MAX):
        if cap == CARD_HARD_MAX and len(text) <= cap:
            return text
        ends = [m.start() for m in _CLAUSE_END.finditer(text[:cap + 1]) if m.start() >= cap // 3]
        if ends:
            cut = text[:ends[-1] + 1]
            return cut.rstrip("、，,;； ") if cut[-1] in "、，,;；" else cut
    space = text.rfind(" ", 0, CARD_HARD_MAX + 1)
    return text[:space].rstrip(" ,;、") if space > CARD_HARD_MAX // 3 else text[:CARD_HARD_MAX]


def parse_now(out: str, marker: str = "NOW:", limit: int = NOW_MAX) -> str:
    """The persona's one-sentence 'what the session is doing right now' line (or, with marker
    'POINT:', the session's overall point), cleaned;
    '' when missing, none or an unfilled <placeholder>."""
    for line in out.splitlines():
        if line.strip().startswith(marker):  # case-sensitive: "Now: run tests" is advice
            body = " ".join(line.strip()[len(marker):].split()).strip("`\"'“” ")
            if not body or body.startswith("<") or body.lower().rstrip(".") in ("none", "n/a", "unknown"):
                return ""
            return fit_card_text(body, limit)
    return ""


def parse_status(out: str, marker: str = "STATUS:") -> Optional[dict]:
    """{'value': 'needs_user', 'reason': 'approve the deploy'} from 'STATUS: needs_user approve the deploy';
    None when missing or the keyword is not one of STATUS_VALUES."""
    for line in out.splitlines():
        if line.strip().startswith(marker):  # case-sensitive, like NOW
            body = " ".join(line.strip()[len(marker):].split()).strip("`\"'“” ")
            word, _, reason = body.partition(" ")
            word = word.strip(":,.-—").lower()
            if word not in STATUS_VALUES:
                return None
            reason = reason.strip(" :-—")
            if reason[:1] in "(（" and reason[-1:] in ")）":  # unwrap only a wholly bracketed reason
                reason = reason[1:-1].strip()
            reason = fit_card_text(reason, STATUS_REASON_MAX)
            return {"value": word, "reason": reason}
    return None


MAP_STATES = ("done", "doing", "todo", "blocked", "needs_user")
MAP_MAX_TASKS = 30          # hard ceiling; the guideline is "one task per distinct request"
MAP_MAX_ACTIVE_DEPTH = 3    # columns holding any unfinished task; finished columns do not count
MAP_TITLE_MAX = 40
MAP_NOTE_MAX = 120
_MAP_ROW = re.compile(r"^\s*(?:[-*]\s*)?(T\d+)\s*\|")
MAP_REQUEST = (
    "\nMAP LINE: requested (add the MAP: block per your output contract: the tasks that together achieve the "
    "session's objective, from what it is actually doing/planning. EACH distinct user request or feature is its own "
    "task — never bundle them (not 'ボード要望10件' but one task per request); where a request has both a design "
    "and a build step, they are two tasks (設計 then 構築). One row each: "
    "`T<n> | <title ≤24 chars, in " + JA + "> | done|doing|todo|blocked|needs_user | <dep ids, comma-separated, or empty> | "
    "<note: ONE plain present-state sentence ≤ 90 chars, in " + JA + ", what this task is / where it stands now, "
    "e.g. '完了: APIがセッションと計画を10ms以内に返す。' or 'ユーザーのpush承認待ち。'>`. "
    "Always fill the note; no filler. Deps only for real ordering; independent tasks have none (parallel). Columns "
    "follow the deps; done work may be any depth, but the "
    "columns holding unfinished tasks must span at most 3 (otherwise the map is rejected): plan the remaining work "
    "as ≤ 3 waves. At most 30 tasks. needs_user only when a task genuinely needs the user. Keep the ids of "
    "the CURRENT MAP below for the same tasks (renaming is fine); new tasks take the next free id. Update states "
    "as soon as work finishes. If nothing changed (notes included) write `MAP: same`.)\n")


def parse_map(out: str, marker: str = "MAP:") -> tuple:
    """('same', None) | ('map', tasks) | ('invalid', why) | (None, None) from the persona's MAP block:
    the task breakdown toward the session's objective. A map is valid only with unique
    T<n> ids, known states, deps on listed ids, no cycle, at most MAP_MAX_TASKS tasks, and unfinished tasks
    spread over at most MAP_MAX_ACTIVE_DEPTH columns (column = longest dep chain to the task)."""
    lines = out.splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip().startswith(marker)), None)
    if start is None:
        return None, None
    head = lines[start].strip()[len(marker):].strip()
    if head.lower().rstrip(".") == "same":
        return "same", None
    rows = [head] if _MAP_ROW.match(head) else []
    for line in lines[start + 1:]:
        if not _MAP_ROW.match(line):
            break
        rows.append(line)
    if not rows:
        return "invalid", "no task rows"
    tasks, ids = [], set()
    for row in rows:
        cells = [c.strip() for c in row.strip().lstrip("-* ").split("|")]
        if len(cells) < 3:
            return "invalid", f"bad row {row.strip()[:40]!r}"
        tid, title, st = cells[0], cells[1].strip("`\"'“” "), cells[2].lower()
        deps = [d.strip() for d in (cells[3] if len(cells) > 3 else "").replace("、", ",").split(",") if d.strip()]
        if tid in ids:
            return "invalid", f"duplicate id {tid}"
        if st not in MAP_STATES:
            return "invalid", f"{tid}: unknown state {st!r}"
        if not title:
            return "invalid", f"{tid}: empty title"
        ids.add(tid)
        note = " ".join(" | ".join(cells[4:]).split()).strip("`\"'“” ") if len(cells) > 4 else ""
        tasks.append({"id": tid, "title": fit_card_text(title, MAP_TITLE_MAX), "state": st, "deps": deps,
                      "note": fit_card_text(note, MAP_NOTE_MAX) if note and not note.startswith("<") else ""})
    if len(tasks) > MAP_MAX_TASKS:
        return "invalid", f"too many tasks ({len(tasks)}, max {MAP_MAX_TASKS})"
    by_id = {x["id"]: x for x in tasks}
    for x in tasks:
        bad = [d for d in x["deps"] if d not in by_id or d == x["id"]]
        if bad:
            return "invalid", f"{x['id']}: unknown dep {bad[0]}"
    depth: dict = {}
    def chain(tid: str, seen: tuple) -> int:
        if tid in seen:
            raise ValueError(f"cycle through {tid}")
        if tid not in depth:
            depth[tid] = 1 + max((chain(d, seen + (tid,)) for d in by_id[tid]["deps"]), default=0)
        return depth[tid]
    try:
        for x in tasks:
            chain(x["id"], ())
    except ValueError as exc:
        return "invalid", str(exc)
    active = [depth[x["id"]] for x in tasks if x["state"] != "done"]
    if active and max(active) - min(active) + 1 > MAP_MAX_ACTIVE_DEPTH:
        return "invalid", (f"unfinished tasks span {max(active) - min(active) + 1} columns "
                           f"(max {MAP_MAX_ACTIVE_DEPTH}): plan the remaining work as at most 3 waves")
    for x in tasks:
        x["column"] = depth[x["id"]]
    return "map", tasks


def queued_block(state_path) -> str:
    """The user's queued items for this chat, if some other tool writes them next to the watcher state as
    <stem>.queued.json: that tool types each one into the chat once its `after` tasks are done. The persona plans around them but never
    sends, does or reorders them."""
    try:
        items = json.loads(Path(str(state_path)[:-5] + ".queued.json").read_text()).get("items") or []
    except (OSError, ValueError, AttributeError):
        return ""
    if not items:
        return ""
    return ("QUEUED BY USER (another tool sends each to the chat itself once its 'after' tasks are done; keep those task ids "
            "stable and mark them done promptly; do not add these as MAP rows, do not do or send them yourself):\n"
            + "\n".join(f"- after {', '.join(x.get('after') or []) or 'the current work'}: "
                        f"{' '.join(str(x.get('text') or '').split())[:200]}" for x in items[:10]) + "\n")


def map_block(current: Optional[dict], rejected: str = "", state_path=None) -> str:
    """The map the persona must keep ids stable against, plus why its last MAP was refused (no extra call)."""
    tasks = (current or {}).get("tasks") or []
    why = (f"YOUR LAST MAP WAS REJECTED ({rejected}): emit a corrected full MAP block, not `MAP: same`.\n"
           if rejected else "") + (queued_block(state_path) if state_path else "")
    if not tasks:
        return why + "CURRENT MAP: none yet (emit the full MAP block)\n"
    if len(tasks) > MAP_MAX_TASKS:
        why += (f"CURRENT MAP HAS {len(tasks)} TASKS (max {MAP_MAX_TASKS}): emit a full MAP within the limit, "
                "not `MAP: same`.\n")
    if any(not x.get("note") for x in tasks):
        why += "NOTES MISSING below: emit the full MAP block with every row's note filled, not `MAP: same`.\n"
    return why + "CURRENT MAP (keep these ids):\n" + "\n".join(
        f"{x['id']} | {x['title']} | {x['state']} | {', '.join(x['deps'])} | {x.get('note') or ''}" for x in tasks) + "\n"


MAP_REFRESH_S = 180  # at most one map-only refresh per session per 3 minutes


def git_head(cwd: Optional[str]) -> Optional[str]:
    """The session's current commit, or None (not a repo). Read from .git files: no subprocess per poll."""
    if not cwd:
        return None
    try:
        d = Path(cwd).resolve()
        for folder in [d, *d.parents]:
            dot = folder / ".git"
            if dot.is_file():  # worktree / submodule: "gitdir: <path>"
                gitdir = Path(dot.read_text().split("gitdir:", 1)[1].strip())
                gitdir = gitdir if gitdir.is_absolute() else (folder / gitdir).resolve()
            elif dot.is_dir():
                gitdir = dot
            else:
                continue
            head = (gitdir / "HEAD").read_text().strip()
            if not head.startswith("ref:"):
                return head or None
            ref = head[4:].strip()
            common = gitdir
            if (gitdir / "commondir").exists():
                common = (gitdir / (gitdir / "commondir").read_text().strip()).resolve()
            for base in (gitdir, common):
                if (base / ref).exists():
                    return (base / ref).read_text().strip() or None
            packed = common / "packed-refs"
            if packed.exists():
                for line in packed.read_text().splitlines():
                    if line.endswith(" " + ref):
                        return line.split()[0]
            return None
    except (OSError, IndexError, ValueError):
        return None
    return None


def map_refresh_flag(att: "Attachment") -> Path:
    """Touched by `one-chat-kit watch decide` on a task_done event: the map should be refreshed now."""
    return att.dir / f"{att.host}-{att.session}.map-refresh"


def map_refresh_due(state: dict, head: Optional[str], flagged: bool, now: float) -> Optional[str]:
    """Why the map should be refreshed mid-turn ('' none yet), throttled to MAP_REFRESH_S. The first HEAD seen is a
    baseline, not a change."""
    if head and state.get("map_head") is None:
        state["map_head"] = head
    reason = "new commit" if head and head != state.get("map_head") else ("task done" if flagged else "")
    if not reason or now - float(state.get("map_refresh_at") or 0) < MAP_REFRESH_S:
        return None
    return reason


def drop_now(out: str, markers: tuple = ("NOW:", "POINT:", "PROJECT:", "STATUS:")) -> str:
    """NOW/POINT/PROJECT/STATUS lines and the MAP block are bookkeeping: never part of what is
    judged or delivered."""
    keep, in_map = [], False
    for line in out.splitlines():
        if line.strip().startswith("MAP:"):
            in_map = True
            continue
        if in_map and _MAP_ROW.match(line):
            continue
        in_map = False
        if not line.strip().startswith(markers):
            keep.append(line)
    return "\n".join(keep)


# Phone pushes carry only the plain ask: internal notes the persona writes for itself or the agent go.
_PAREN_RE = re.compile(r"\s*[(（][^()（）]*[)）]")
_AGENT_NOTE_RE = re.compile(
    r"wake-?up armed|\bnudge (it|the agent|them)\b|\b(the )?agent (should|must|has|hasn't|has not|needs|is|will|did)\b"
    r"|^\s*(job|note|internal)\s*:", re.I)


def clean_ask(what: str) -> str:
    """The user-facing part of a WAITING ask: no parenthetical notes ("(wake-up armed: no)", "(job: …)"),
    no sentence addressed to the agent ("nudge it to arm one")."""
    text = what
    while True:  # nested / repeated parentheticals
        new = _PAREN_RE.sub("", text)
        if new == text:
            break
        text = new
    parts = re.split(r"(?<=[.。!?！？])\s+|\s+[—–]\s+|;\s*", text)
    kept = [p.strip() for p in parts if p.strip() and not _AGENT_NOTE_RE.search(p)]
    out = " ".join(kept).strip(" .;—–")
    return re.sub(r"\s+([.,。、])", r"\1", out) or what.strip()


def _ask_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9#]+|[^\x00-\x7f\s]+", clean_ask(text).lower()))


def same_wait(a: str, b: str, overlap: float = 0.5) -> bool:
    """Is the waited-on thing the same, just reworded? Token overlap coefficient of the cleaned asks."""
    ta, tb = _ask_tokens(a), _ask_tokens(b)
    if not ta or not tb:
        return ta == tb
    return len(ta & tb) / min(len(ta), len(tb)) >= overlap


# ---- enforce-learning checks (read the persona's LOOKUP / WIKI lines; see attach.enforce_learning)

_EMPTY_RESULT_RE = re.compile(r"^(nothing|none|no\b|not\b|n/?a\b|empty|skipped|-+$|—)", re.I)


def lookup_parts(out: str) -> dict[str, Optional[str]]:
    """{'wiki': result, 'history': result, 'memory': result} from the LOOKUP: line (None = not on the line;
    {} when there is no LOOKUP line). Result is the text after '->', or what follows the quoted query."""
    line = next((l.strip()[len("LOOKUP:"):] for l in out.splitlines() if l.strip().upper().startswith("LOOKUP:")), None)
    if line is None:
        return {}
    parts: dict[str, Optional[str]] = {"wiki": None, "history": None, "memory": None}
    for seg in re.split(r"\s*[|;]\s*", line):
        m = re.match(r"\s*(wiki|history|memory)\b(?:\s+lookup\b)?(.*)$", seg, re.I | re.S)
        if not m:
            continue
        rest = m.group(2)
        if "->" in rest:
            result = rest.split("->", 1)[1]
        else:
            result = re.sub(r'^\s*("[^"]*"|“[^”]*”|`[^`]*`)', "", rest)
        parts[m.group(1).lower()] = result.strip()
    return parts


def _empty_result(result: Optional[str]) -> bool:
    if result is None:
        return True
    r = result.strip().strip("()[]\"'`.").strip()
    return not r or bool(_EMPTY_RESULT_RE.match(r))


def wiki_lookup_empty(out: str) -> bool:
    """The wiki lookup found nothing (or there is no LOOKUP line at all, i.e. nothing was looked up)."""
    return _empty_result(lookup_parts(out).get("wiki"))


def has_history_hit(out: str) -> bool:
    """The LOOKUP line shows a history search that found something."""
    return not _empty_result(lookup_parts(out).get("history"))


def wiki_wrote_none(out: str) -> bool:
    """The persona's 'WIKI:' note says it stored nothing (or it has no WIKI: note)."""
    m = None
    for m in re.finditer(r"\bWIKI:\s*([^;\n]*)", out):
        pass
    return m is None or _empty_result(m.group(1))


def needs_wiki_enforcement(out: str) -> bool:
    """A nudge made from nothing: wiki empty, no history hit, and nothing learned into the wiki."""
    return wiki_lookup_empty(out) and not has_history_hit(out) and wiki_wrote_none(out)


ENFORCE_WIKI = ("ENFORCEMENT: your wiki had nothing for this. Before answering, search the user's history "
                "(recall.py search) and any memory notes, and store what you learn with `expert.py wiki {slug} add ...` "
                "(never a guess). Then give your final answer in the same format.")
ENFORCE_REPEAT = ("ENFORCEMENT: your answer repeats a push you already sent (see YOUR EARLIER MESSAGES). Repeating "
                  "doesn't work. Either convince: name the agent's objection, answer it, and bring a NEW reason (the user's "
                  "own words as an entry:/session: ref, a wiki: ref, the concrete cost). If it has refused twice, say plainly that "
                  "this is the user's order and that a refusal needs the user's own words, a reserved action, or a fact you got wrong. "
                  "If the agent's reason was valid, accept it (ON_TRACK) and store the correction.")
ENFORCE_PUSHBACK = ("ENFORCEMENT: the agent or user pushed back on your last message and you accepted it. Store the "
                    "correction in the wiki page nudge-corrections (expert.py wiki {slug} add nudge-corrections ...) "
                    "before answering.")
LAST_MESSAGE_MARK = "=== YOUR LAST MESSAGE TO THE AGENT"
ENFORCE_LENGTH = ("ENFORCEMENT: your TO THE AGENT has {n} sentences; the user's limit (R07) is a short opener (5 words "
                  "or fewer) plus at most 2 short sentences. Give the same review again with only TO THE AGENT shortened, "
                  "still written as the user; move any extra step into NEXT and keep every other line as it was.")


def directive_overflow(out: str) -> int:
    """Sentences in a NUDGE's TO THE AGENT when over R07 (a 5-word-or-shorter opener plus 2), else 0. Counted the way
    a reader would, code left out."""
    if not out.lstrip().upper().startswith("VERDICT: NUDGE"):
        return 0
    m = re.search(r"^TO THE AGENT:(.*?)(?=^[A-Z][A-Z _]+:|\Z)", out, re.M | re.S)
    text = m.group(1).strip() if m else ""
    opener = re.match(r"\s*([^.?!]*)[?.!]\s+", text)
    if opener and len(opener.group(1).split()) <= 5:
        text = text[opener.end():]
    text = re.sub(r"`[^`]*`", "x", text)
    text = re.sub(r"\b(e\.g|i\.e|etc|vs)\.", "x", text, flags=re.I)
    text = re.sub(r"\.{2,}|…", ",", text)
    n = len([x for x in re.split(r"(?<=[.!?])\s+", text.strip()) if x.strip()])
    return n if n > 2 else 0
ENFORCE_CHECK = ("ENFORCEMENT: you called the mission DONE but wrote no CHECK block (including an informal sign-off in a REPLY). "
                 "Re-read the full request, corrections and sources. If any content or visual requirement is unmet, "
                 "answer VERDICT: NUDGE with the concrete correction. Otherwise the agent "
                 "must prove the work actually works. Answer with VERDICT: DONE and a CHECK: block: your question to "
                 "the agent about THIS work, naming the real thing it must have run end to end (the actual flow, inputs, "
                 "page, data) and the evidence to show you. For visual work check both the source-backed content and "
                 "the actual rendered output against the full ask. Specific to what this session built, never generic.")
DONE_CHECK_FALLBACK = ("Before Nudge signs off: did you run what you built end to end on real inputs, the way I will use it? "
                       "Run it now if not, and answer with what you saw.")


def extract_block(text: str, header: str) -> str:
    """The body of one 'HEADER:' block (inline text plus following lines up to the next header)."""
    lines, body, inside = text.splitlines(), [], False
    for line in lines:
        if line.strip().upper().startswith(header.upper()):
            inside = True
            body.append(line.strip()[len(header):].strip())
            continue
        if inside:
            if re.match(r"^[A-Z][A-Z _]{1,20}:", line.strip()):
                break
            body.append(line.rstrip())
    return "\n".join(body).strip()


def strip_internal(text: str, prefixes: list[str]) -> str:
    """Drop the persona's bookkeeping blocks (e.g. RULES:/LOOKUP:/EVIDENCE:/WAITING:) from what the
    session sees; a block runs until the next line that starts with a known header."""
    if not prefixes:
        return text
    pre = [p.upper() for p in prefixes]
    keep, skipping = [], False
    for line in text.splitlines():
        head = line.strip().upper()
        if any(head.startswith(p) for p in pre):
            skipping = True
            continue
        if skipping and re.match(r"^[A-Z][A-Z _]{1,20}:", line.strip()):
            skipping = False
        if not skipping:
            keep.append(line)
    return "\n".join(keep).rstrip()


_LABEL_RE = re.compile(r"^(\s*(?:[-*]\s+)?)(?:TO THE AGENT|NEXT|KEEP GOING|REPLY|Changed|Why it matters now|Do instead)\s*:\s*", re.I)


def plain_message(out: str, internal: list) -> str:
    """What reaches the chat, for every kind and route: just what the officer wants the session to do
. No `[slug] KIND` heading, Request/ack line, "(ask me anything...)" footer,
    VERDICT line or section labels. The persona's labelled output stays intact for the watcher's own
    parsing; only the delivered copy is plain. A typed message's receipt in the transcript is its proof."""
    lines = [line for line in strip_internal(out, internal).splitlines()
             if not re.match(r"^\s*VERDICT\s*:", line, re.I)]
    lines = [_LABEL_RE.sub(r"\1", line) for line in lines]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in lines)).strip()


def mark_own(events: Iterable[tuple[str, str]], prefix: str, own: frozenset) -> list:
    """Show the officer its own typed messages as it used to see them (`[USER] [nudge] ...`), so the
    persona never mistakes its words for the user's."""
    return [(r, f"{prefix} {t}" if r == "USER" and own and prefix not in t and typed_ledger.is_own(t, "", own) else t)
            for r, t in events]


def tool_count(host: str, path: Path) -> int:
    """How much the main agent has actually done: number of tool calls in the transcript."""
    return sum(1 for role, _ in iter_events(host, path) if role == "TOOL")


def claude_session_alive(session: str) -> Optional[bool]:
    """True/False if Claude Code's session registry knows this session, None if it can't tell."""
    if not any((h / "sessions").is_dir() for h in claude_homes()):
        return None
    d, _ = claude_registry(session)
    if not d:
        return None
    try:
        os.kill(int(d.get("pid") or 0), 0)
        return True
    except (OSError, ValueError):
        return False


@transcript_cache.per_file(1, mutable=False)
def scan(host: str, path: Path, own_prefix: str, own: frozenset = frozenset()) -> tuple[Optional[str], int]:
    """(id of the latest finished turn or None while the agent is still working, user-message count)."""
    last_end, users, end_at, active_at = None, 0, -1, -1
    for n, rec in _records(path):
        if _claude_format(host):
            if rec.get("isSidechain"):
                continue
            msg = rec.get("message") or {}
            if rec.get("type") == "assistant":
                if msg.get("stop_reason") == "end_turn":
                    last_end, end_at = rec.get("uuid") or str(n), n
                else:
                    active_at = n
            elif rec.get("type") == "user":
                active_at = n
                text = _claude_text(msg.get("content"))
                if text.strip() and not _is_noise(text) and not typed_ledger.is_own(text, own_prefix, own):
                    users += 1
            elif rec.get("type") == "attachment" and isinstance(rec.get("attachment"), dict) \
                    and rec["attachment"].get("type") == "queued_command":
                active_at = n  # the user spoke mid-turn: counts as a user message
                if not typed_ledger.is_own(str(rec["attachment"].get("prompt", "")), own_prefix, own):
                    users += 1
        else:
            p = rec.get("payload") or {}
            if rec.get("type") == "event_msg" and p.get("type") == "task_complete":
                last_end, end_at = p.get("turn_id") or str(n), n
            elif rec.get("type") == "event_msg" and p.get("type") == "task_started":
                active_at = n
            elif rec.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user":
                text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
                if text.strip() and not _is_noise(text) and not typed_ledger.is_own(text, own_prefix, own):
                    users += 1
    return (last_end if end_at > active_at else None), users


# ---------------------------------------------------------------- state

class Attachment:
    def __init__(self, slug: str, host: str, session: str):
        self.slug, self.host, self.session = slug, host, session
        self.dir = STATE_ROOT / slug.replace("/", "__")
        stem = f"{host}-{session}"
        self.state_path = self.dir / f"{stem}.json"
        self.out_log = self.dir / f"{stem}.out.log"      # listen fallback: written only when direct delivery fails
        self.sent_log = self.dir / f"{stem}.sent.log"    # local record of every delivered message, any channel
        self.inbox = self.dir / f"{stem}.inbox.md"       # what the main agent tells the persona
        self.user_inbox = self.dir / f"{stem}.from-user.jsonl"  # /<slug> again: a message or a push-harder signal
        self.watch_log = self.dir / f"{stem}.watch.log"  # watcher diagnostics
        self.pause_flag = self.dir / f"{stem}.paused"    # present = paused by the user (a file, so the watcher's saves can't clobber it)
        # present = watch-only Nudge: it reviews and keeps the
        # card, MAP, STATUS and NOW current, but never writes anything into the chat
        self.observe_flag = self.dir / f"{stem}.observe"
        self.observed_log = self.dir / f"{stem}.observed.jsonl"  # what it would have said, for the record
        self.consent_revoked = self.dir / f"{stem}.revoked"  # late watcher saves cannot undo user revocation
        self.held_message = self.dir / f"{stem}.held.json"  # written, but a draft held the box; goes out once it sits idle
        self.typed_log = self.dir / f"{stem}.typed.jsonl"  # hashes of what the officer typed into the chat

    @property
    def prefix(self) -> str:
        return f"[{self.slug}]"

    def own_typed(self) -> frozenset:
        """Hashes of the plain texts this officer typed into the chat (typed_ledger)."""
        return typed_ledger.keys(self.typed_log)

    def load(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def save(self, state: dict) -> None:
        # A failed save (disk full) must not kill the watcher: a full disk once crashed one.
        # The in-memory state carries on and the next save retries.
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            handover.write_json(self.state_path, state)
        except OSError as exc:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} state save failed: {exc}", file=sys.stderr, flush=True)

    def alive_pid(self) -> Optional[int]:
        pid = self.load().get("pid")
        if not pid:
            return None
        try:
            os.kill(int(pid), 0)
        except (OSError, ValueError):
            return None
        # A watcher that detached days ago leaves its pid behind, and macOS reuses pids: once
        # `attached` showed a Codex watcher "up" that was the ChatGPT app's node process. Trust the pid
        # only while it is still this session's watcher (or this process, which runs it in-process).
        if int(pid) == os.getpid():
            return int(pid)
        try:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return int(pid)
        return int(pid) if not cmd.strip() or self.session in cmd else None

    def monitor_command(self) -> str:
        return f"tail -n 0 -F {self.out_log}"


# ---------------------------------------------------------------- delivery

class CodexIpc:
    """The Codex desktop app's own channel between its windows and clients (~/.codex/ipc/ipc.sock,
    frames = uint32 LE length + JSON). The app runs its app-server inside itself, so the old daemon
    socket is gone whenever the app is open. A
    thread open in the app is owned by its window; `thread-follower-*` requests are how a second
    client asks that window to steer or start a turn, so the message shows up live in the chat."""

    VERSIONS = {"thread-owner-discovery": 1, "thread-follower-start-turn": 2, "thread-follower-steer-turn": 1,
                "thread-follower-interrupt-turn": 3}  # 3 = interrupt without an expectedTurnId

    def __init__(self, timeout: float = 30, connect_timeout: float = 5):
        import socket
        self.sock = socket.socket(socket.AF_UNIX)
        # A hung app router must cost seconds, not minutes.
        self.sock.settimeout(connect_timeout)
        self.sock.connect(str(CODEX_IPC_SOCK))
        self.buf = b""
        self.client_id = "initializing-client"
        self.client_id = self.request("initialize", {"clientType": "one-chat-kit"})["clientId"]
        self.sock.settimeout(timeout)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _send(self, obj: dict) -> None:
        import struct
        data = json.dumps(obj).encode()
        self.sock.sendall(struct.pack("<I", len(data)) + data)

    def _recv(self) -> dict:
        import struct
        while True:
            if len(self.buf) >= 4:
                n = struct.unpack("<I", self.buf[:4])[0]
                if len(self.buf) >= 4 + n:
                    msg, self.buf = json.loads(self.buf[4:4 + n]), self.buf[4 + n:]
                    return msg
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("codex ipc closed")
            self.buf += chunk

    def request(self, method: str, params: dict, timeout_ms: int = 20000) -> Any:
        import uuid
        rid = str(uuid.uuid4())
        self._send({"type": "request", "requestId": rid, "sourceClientId": self.client_id,
                    "version": self.VERSIONS.get(method, 0), "method": method, "params": params, "timeoutMs": timeout_ms})
        while True:
            msg = self._recv()
            if msg.get("type") == "client-discovery-request":  # the router asks every client; we handle nothing
                self._send({"type": "client-discovery-response", "requestId": msg.get("requestId"),
                            "response": {"canHandle": False}})
            elif msg.get("type") == "response" and msg.get("requestId") == rid:
                if msg.get("resultType") != "success":
                    raise RuntimeError(f"{method}: {msg.get('error')}")
                return msg.get("result")


def _codex_thread_owned(ipc: CodexIpc, thread_id: str) -> bool:
    try:
        ipc.request("thread-owner-discovery", {"hostId": "local", "conversationId": thread_id})
        return True
    except RuntimeError as exc:
        if "no-client-found" in str(exc):
            return False
        raise


def _codex_desktop_push(thread_id: str, cwd: str, text: str) -> Optional[str]:
    """Deliver into a thread open in the Codex desktop app. None = no window has it open."""
    import uuid
    if not CODEX_IPC_SOCK.exists():
        return None
    ipc = CodexIpc()
    try:
        if not _codex_thread_owned(ipc, thread_id):
            # Not open in a window, e.g. the user is driving it from a phone. Opening it in
            # the background makes a window own it (and keep owning it), so the message lands live.
            subprocess.run([*CODEX_OPEN_THREAD, f"codex://threads/{thread_id}"], capture_output=True, timeout=15)
            for _ in range(20):
                time.sleep(0.5)
                if _codex_thread_owned(ipc, thread_id):
                    break
            else:
                return None
        payload = [{"type": "text", "text": text, "text_elements": []}]
        mid = str(uuid.uuid4())
        try:  # mid-turn: steer, the same as typing while it works
            ipc.request("thread-follower-steer-turn", {
                "conversationId": thread_id, "clientUserMessageId": mid, "input": payload, "attachments": [],
                "restoreMessage": {"id": mid, "text": text, "cwd": cwd, "context": {"workspaceRoots": [cwd]}}})
            return "steered (desktop)"
        except RuntimeError as steer_exc:
            try:
                ipc.request("thread-follower-start-turn", {
                    "conversationId": thread_id,
                    "turnStart": {"request": {"threadId": thread_id, "input": payload, "cwd": cwd,
                                              "clientUserMessageId": mid},
                                  "context": {"workspaceRoots": [cwd]}}}, timeout_ms=60000)
                return "started (desktop)"
            except RuntimeError as start_exc:
                raise RuntimeError(f"desktop steer: {steer_exc}; start: {start_exc}") from None
    finally:
        ipc.close()


class OrcaDraftBusy(RuntimeError):
    """Keyboard delivery is deferred; never clear or submit an unverified draft."""


class OrcaRefused(RuntimeError):
    """Orca answered that it did not take the input, so nothing reached the composer: another route is safe."""


class OrcaAmbiguous(RuntimeError):
    """Input may have reached the chat but its receipt is unproven: never resend it by another route."""


def _orca_composer_text(terminal: str) -> Optional[str]:
    """Read only the current rendered composer, never accumulated PTY fragments."""
    try:
        result = subprocess.run(["orca", "terminal", "read", "--terminal", terminal,
                                 "--screen", "--json"], capture_output=True, text=True, timeout=10)
        reply = json.loads(result.stdout)
        frame = reply.get("result", {}).get("terminal", {})
        if result.returncode or not reply.get("ok") or frame.get("source") != "screen":
            return None
        if isinstance(frame.get("draft"), str) and frame["draft"].strip():
            return frame["draft"]
        rows = frame.get("tail") or []
        prompts = [(i, re.match(r"^\s*[›❯»](?:\s?(.*))?$", row))
                   for i, row in enumerate(rows) if isinstance(row, str)]
        prompts = [(i, m) for i, m in prompts if m]
        if not prompts:
            return None
        start, prompt = prompts[-1]
        # Codex ends its composer at the model footer; Claude Code draws its ❯ prompt between two ─ rules.
        footer = next((i for i in range(start + 1, len(rows))
                       if re.match(r"^\s*(?:GPT|gpt|Claude|claude|Codex|codex).*·", rows[i])
                       or re.match(r"^\s*[─━]{8,}\s*$", rows[i])), None)
        if footer is None:
            return None
        text = "\n".join([prompt.group(1) or "", *rows[start + 1:footer]]).strip()
        return "" if text == "Ask Codex to do anything" else text
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return None


def _orca_composer_matches(terminal: str, expected: str = "") -> bool:
    return _orca_draft_matches(_orca_composer_text(terminal), expected)


def _orca_draft_matches(draft: Optional[str], expected: str) -> bool:
    if draft is None:
        return False
    normalized = lambda value: re.sub(r"\s+", " ", value).strip()
    if normalized(draft) == normalized(expected):
        return True
    # Codex may collapse our multiline bracketed paste into a single rendered chip.
    # Anything typed beside that chip is rejected; a chip was never empty pre-paste.
    return bool(expected and re.fullmatch(
        r"\[(?:Pasted (?:text|content)(?: #\d+)?(?: \+\d+ lines| \d+ chars)?|Pasted Content \d+ chars|Pasted ~\d+ lines)\]",
        normalized(draft)))


def _orca_wait_paste(terminal: str, expected: str, still_current) -> bool:
    """Wait through stale/partial render frames, without repasting or pressing keys.

    The initial size-based delay is a minimum, not proof the TUI rendered the
    paste. A single stale snapshot used to strand our own draft indefinitely.
    Any recognizable conflicting draft or new user event cancels submission.
    """
    normalized = lambda value: re.sub(r"\s+", " ", value).strip()
    wanted = normalized(expected)
    deadline = time.monotonic() + 8.0
    for attempt in range(33):
        if not still_current():
            return False
        draft = _orca_composer_text(terminal)
        if _orca_draft_matches(draft, expected):
            return still_current()
        # Empty/unreadable snapshots and a prefix can be intermediate renders.
        # A different draft belongs to the user; never wait for it to disappear.
        if draft and not wanted.startswith(normalized(draft)):
            return False
        if attempt == 32 or time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    return False


def _orca_wait_empty(terminal: str) -> bool:
    if not _orca_composer_matches(terminal):
        return False
    time.sleep(1.0)  # give a human starting to type a chance to claim the prompt
    return _orca_composer_matches(terminal)


def _settle_held_message(att: "Attachment", state: dict, ledger, log, held: dict, transport: str) -> None:
    """A held message went out: record it as delivered, so it is neither re-reviewed nor resent."""
    att.held_message.unlink(missing_ok=True)
    if held.get("row"):
        ledger.mark_sent(held["row"], transport=transport)
        ledger.acknowledge(held["row"])
    message = held.get("message") or ""
    now = time.time()
    state["last_delivery"] = {"text": message, "at": now, "window": held.get("window"), "users": held.get("users"),
                              "request_id": held.get("row")}
    state["deliveries"] = ([*(state.get("deliveries") or []), {"at": now, "text": message}])[-4:]
    mark_greeted_after_delivery(att.slug, state, now)
    state["inbox_seen"] = max(state.get("inbox_seen", 0), held.get("inbox_seen", 0))
    state["judged_turn"] = held.get("judged_turn")
    for key in ("orca_draft_waiting", "pending_review", "listener_pending_id"):
        state.pop(key, None)
    att.save(state)
    with att.sent_log.open("a") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {held.get('kind')} via {transport}\n{message}\n\n")
    log(f"held message delivered over an idle draft ({transport})")


def _orca_transcript_terminal(thread_id: str, cwd: str) -> Optional[dict]:
    """Prove a local CLI owner from its writable transcript and live process env.

    Never infer identity from cwd, titles, or inherited handles. A parent also
    opens its subagents' transcripts, so only a main CLI transcript qualifies.
    Process environments stay private; only the terminal/pane binding escapes.
    """
    try:
        path = find_transcript("codex", thread_id, cwd)
        if not path:
            return None
        with path.open() as stream:
            record = json.loads(stream.readline())
        meta = record.get("payload") or {}
        if (record.get("type") != "session_meta" or meta.get("id") != thread_id
                or meta.get("source") != "cli"):
            return None
        result = subprocess.run(["lsof", "-Fpcfa", "--", str(path)],
                                capture_output=True, text=True, timeout=10)
        if result.returncode:
            return None
        owners = []
        pid = command = None
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                pid, command = line[1:], None
            elif line.startswith("c"):
                command = line[1:]
            elif line.startswith("a") and command == "codex" and line[1:] in ("w", "u"):
                if pid and pid.isdigit():
                    owners.append(pid)
        bindings = []
        for pid in set(owners):
            result = subprocess.run(["ps", "eww", "-p", pid, "-o", "command="],
                                    capture_output=True, text=True, timeout=10)
            if result.returncode:
                return None
            values = {}
            for key in ("ORCA_TERMINAL_HANDLE", "ORCA_AGENT_PANE"):
                hits = re.findall(r"(?:^|\s)" + key + r"=([^\s]+)", result.stdout)
                if len(hits) != 1:
                    return None
                values[key] = hits[0]
            bindings.append({"handle": values["ORCA_TERMINAL_HANDLE"],
                             "pane": values["ORCA_AGENT_PANE"]})
        return bindings[0] if len(bindings) == 1 else None
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return None


def _claude_orca_binding(session: str) -> Optional[dict]:
    """Prove which Orca pane runs a Claude session: its live registry pid's own ORCA_AGENT_PANE, matched
    to exactly one connected Orca terminal Orca itself labels `claude`. Claude processes carry no
    ORCA_TERMINAL_HANDLE and Orca records no threadId for them, so the pane is the
    identity; titles, cwd and inherited handles never are."""
    try:
        entry, _ = claude_registry(session)
        pid = int((entry or {}).get("pid") or 0)
        if not entry or entry.get("sessionId") != session or not pid:
            return None
        os.kill(pid, 0)
        result = subprocess.run(["ps", "eww", "-p", str(pid), "-o", "command="],
                                capture_output=True, text=True, timeout=10)
        panes = re.findall(r"(?:^|\s)ORCA_AGENT_PANE=([^\s]+)", result.stdout)
        if result.returncode or len(panes) != 1:
            return None
        listed = subprocess.run(["orca", "terminal", "list", "--json"], capture_output=True, text=True, timeout=10)
        terminals = json.loads(listed.stdout).get("result", {}).get("terminals") or []
        hits = [t for t in terminals if isinstance(t, dict) and f"{t.get('tabId')}:{t.get('leafId')}" == panes[0]]
        if listed.returncode or len(hits) != 1 or hits[0].get("agentIdentity") != "claude":
            return None
        return {"handle": hits[0].get("handle"), "pane": panes[0], "pid": pid}
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return None


def _orca_delivery_terminal(thread_id: str, cwd: str, host: str = "codex") -> Optional[str]:
    if host == "claude":
        binding = _claude_orca_binding(thread_id)
        return binding["handle"] if binding else None
    # Replacements may have inherited another session's environment. Resolve
    # that case from the actual owner, never from the restarting process.
    binding = _orca_transcript_terminal(thread_id, cwd)
    if binding:
        return binding["handle"]
    if os.environ.get("CODEX_THREAD_ID") == thread_id and os.environ.get("ORCA_TERMINAL_HANDLE"):
        return os.environ["ORCA_TERMINAL_HANDLE"]
    return None


def _claude_orca_verified(terminal: str, session: str) -> bool:
    """Re-prove the Claude pane right before each keystroke: same live pid, same pane, still writable."""
    try:
        binding = _claude_orca_binding(session)
        result = subprocess.run(["orca", "terminal", "show", "--terminal", terminal, "--json"],
                                capture_output=True, text=True, timeout=10)
        reply = json.loads(result.stdout)
        frame = reply.get("result", {}).get("terminal", {})
        return bool(binding and binding["handle"] == terminal and not result.returncode and reply.get("ok")
                    and frame.get("handle") == terminal
                    and f"{frame.get('tabId')}:{frame.get('leafId')}" == binding["pane"]
                    and frame.get("threadId") in (None, "", session)
                    and frame.get("connected") and frame.get("writable") and not frame.get("orphaned")
                    and frame.get("agentIdentity") == "claude")
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return False


def _orca_target_verified(terminal: str, thread_id: str, cwd: str, host: str = "codex") -> bool:
    """Inherited handles are hints, not live session identity (they survive restarts).

    Older Orca versions are verified against the exact transcript's live writer.
    An explicit mismatched thread identity is never overridden.
    """
    from .orca_session_context import workspace_verified

    if host == "claude":
        return _claude_orca_verified(terminal, thread_id)
    try:
        result = subprocess.run(["orca", "terminal", "show", "--terminal", terminal, "--json"],
                                capture_output=True, text=True, timeout=10)
        reply = json.loads(result.stdout)
        frame = reply.get("result", {}).get("terminal", {})
        if frame.get("threadId") and frame.get("threadId") != thread_id:
            return False
        binding = None
        if (not frame.get("threadId")
                or Path(frame.get("worktreePath") or "").resolve() != Path(cwd).resolve()):
            binding = _orca_transcript_terminal(thread_id, cwd)
        identity = (frame.get("threadId") == thread_id if frame.get("threadId") else
                    bool(binding and binding["handle"] == terminal
                         and binding["pane"] == f"{frame.get('tabId')}:{frame.get('leafId')}"))
        return bool(not result.returncode and reply.get("ok")
                    and frame.get("handle") == terminal
                    and frame.get("connected") and frame.get("writable")
                    and not frame.get("orphaned")
                    and frame.get("agentIdentity") == "codex"
                    and identity
                    and workspace_verified(frame, thread_id, cwd, binding,
                                           lambda: find_transcript("codex", thread_id, cwd)))
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return False


def _orca_user_texts(host: str, lines: list) -> list:
    """User-typed texts in raw transcript lines: Codex user items; Claude user records, plus a message
    typed while Claude was busy, which it records as a queued_command attachment."""
    texts = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if _claude_format(host):
            if record.get("isSidechain"):
                continue
            queued = record.get("attachment") if record.get("type") == "attachment" else None
            if isinstance(queued, dict) and queued.get("type") == "queued_command":
                texts.append(str(queued.get("prompt") or ""))
            elif record.get("type") == "queue-operation" and record.get("operation") == "enqueue":
                # A busy chat writes only this at once; the queued_command row comes when the turn picks it up,
                # minutes later.
                texts.append(str(record.get("content") or ""))
            elif record.get("type") == "user":
                texts.append(_claude_text((record.get("message") or {}).get("content")))
            continue
        payload = record.get("payload") or {}
        if record.get("type") == "response_item" and payload.get("role") == "user":
            texts.append("\n".join(c.get("text", "") for c in payload.get("content", []) if isinstance(c, dict)))
    return texts


def _codex_orca_push(thread_id: str, cwd: str, text: str) -> Optional[str]:
    return _orca_push("codex", thread_id, cwd, text)


def claude_orca_push(session: str, cwd: str, text: str) -> Optional[str]:
    """Type into the Claude chat itself, the way Codex delivery works. None = no proven Orca pane; use the relay."""
    return _orca_push("claude", session, cwd, text)


def _orca_input(terminal: str, text: str) -> None:
    """Send raw keys. RuntimeError with Orca's answer unless Orca says it took them."""
    result = subprocess.run(["orca", "terminal", "send", "--terminal", terminal, "--text", text, "--json"],
                            capture_output=True, text=True, timeout=20)
    if result.returncode or '"accepted": true' not in result.stdout:
        raise RuntimeError("Orca did not accept input: " + (result.stdout + result.stderr).strip()[:300])


def _orca_lift_draft(terminal: str, draft: str, thread_id: str) -> Path:
    """Clear an idle draft, keeping a copy on disk first. OrcaDraftBusy with the box as it was if it cannot be done."""
    if ORCA_CHIP.search(draft):
        raise OrcaDraftBusy("the box holds a paste or image whose content cannot be put back")
    backup = STATE_ROOT / "draft-backups" / f"{thread_id}-{time.time_ns()}.txt"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(draft)
    try:
        for _ in range(draft.count("\n") + 4):
            current = _orca_composer_text(terminal)
            if current == "":
                return backup
            if current != draft and _ == 0:
                raise OrcaDraftBusy("the text changed just before lifting it")
            _orca_input(terminal, ORCA_CLEAR_KEYS)
            time.sleep(0.4)
        if _orca_composer_text(terminal) == "":
            return backup
    except RuntimeError as exc:
        if not isinstance(exc, OrcaDraftBusy) and _orca_composer_text(terminal) == draft:
            raise OrcaDraftBusy(f"could not lift the draft: {exc}") from None
        if isinstance(exc, OrcaDraftBusy):
            raise
    _orca_put_back_draft(terminal, draft, backup)
    raise OrcaDraftBusy("the box did not clear; draft put back")


def _orca_put_back_draft(terminal: str, draft: str, backup: Path) -> bool:
    """Type the draft back without Enter, retrying through refusals. The copy is deleted only when the box shows it."""
    restored = re.sub(r"\s*\n\s*", " ", draft).strip()  # screen rows, so a line break here is usually only wrapping
    # In small pieces, like typing: one big send collapses into a "[Pasted text]" chip that can no longer be edited.
    pieces = [restored[i:i + ORCA_RESTORE_PIECE] for i in range(0, len(restored), ORCA_RESTORE_PIECE)]
    refusals = 0
    while pieces and refusals < ORCA_RESTORE_TRIES:
        try:
            _orca_input(terminal, pieces[0])
            pieces.pop(0)
            time.sleep(0.12)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            refusals += 1
            time.sleep(2)
    if pieces:
        return False
    if _orca_wait_paste(terminal, restored, lambda: True):
        backup.unlink(missing_ok=True)
        return True
    return False


def _orca_push(host: str, thread_id: str, cwd: str, text: str, swap_draft: Optional[str] = None) -> Optional[str]:
    """Use only the exact session's proven Orca terminal, never a cwd guess.

    Orca can acknowledge terminal input before the provider receives it. Require
    a new user event in the target transcript; ambiguous sends must not be resent.
    """
    hk = {"host": host} if host != "codex" else {}  # Codex call shapes stay as they were (tests pin them)
    terminal = _orca_delivery_terminal(thread_id, cwd, **hk)
    if not terminal:
        return None
    if not _orca_target_verified(terminal, thread_id, cwd, **hk):
        return None  # never type into an unproven terminal; use exact-session IPC instead
    path = find_transcript(host, thread_id, cwd)
    if not path:
        raise RuntimeError("Orca target transcript unavailable; no input sent")
    start = path.stat().st_size
    if "\x1b" in text or "\x00" in text:
        raise RuntimeError("Orca message contains terminal control characters; no input sent")

    def send(*args: str) -> None:
        if not _orca_target_verified(terminal, thread_id, cwd, **hk):
            raise RuntimeError("Orca target identity changed; no further input sent")
        result = subprocess.run(["orca", "terminal", "send", "--terminal", terminal,
                                 *args, "--json"],
                                capture_output=True, text=True, timeout=20)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            raise RuntimeError("Orca send outcome unknown; inspect target before retrying") from None
        if result.returncode or not reply.get("ok") or not reply.get("result", {}).get("send", {}).get("accepted"):
            # A clear answer from Orca means no input landed. Say what it answered: the log used to hide the reason.
            raise OrcaRefused("Orca did not accept input: " + ((result.stdout or "") + (getattr(result, "stderr", "") or "")).strip()[:300])

    users_before = scan(host, path, "")[1]
    # Keep keyboard delivery, but let the user's unsubmitted draft own the composer.
    if swap_draft is None:
        if not _orca_wait_empty(terminal):
            raise OrcaDraftBusy("Orca composer is occupied or unreadable; waiting without typing")
        if scan(host, path, "")[1] != users_before:
            raise OrcaDraftBusy("A new user message arrived; re-review before pasting")
        return _orca_type_and_enter(host, path, terminal, text, send, start, users_before)
    backup = _orca_lift_draft(terminal, swap_draft, thread_id)
    try:
        return _orca_type_and_enter(host, path, terminal, text, send, start, users_before)
    finally:
        if not _orca_put_back_draft(terminal, swap_draft, backup):
            print(f"DRAFT NOT PUT BACK; copy at {backup}", file=sys.stderr, flush=True)


def _orca_type_and_enter(host: str, path: Path, terminal: str, text: str, send, start: int, users_before: int) -> str:
    try:
        try:
            send("--text", "\x1b[200~" + text + "\x1b[201~")
        except OrcaRefused:
            time.sleep(ORCA_REFUSED_RETRY_S)
            send("--text", "\x1b[200~" + text + "\x1b[201~")
    except OrcaDraftBusy:
        raise
    except OrcaRefused:
        raise  # nothing typed, so the caller may use the relay
    except RuntimeError as exc:
        if "no further input sent" in str(exc):
            raise
        raise OrcaAmbiguous(str(exc)) from None  # the paste may be in the composer
    time.sleep(1.2 + len(text.encode("utf-8")) / 64_000)
    if not _orca_wait_paste(terminal, text,
                            lambda: scan(host, path, "")[1] == users_before):
        raise OrcaDraftBusy("Orca composer/session changed after paste; Enter held, user text left untouched")
    try:
        send("--enter")
    except RuntimeError as exc:
        raise OrcaAmbiguous(f"after paste: {exc}") from None
    wanted = typed_ledger.normalize(text)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with path.open("rb") as stream:
            stream.seek(start)
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
        for content in _orca_user_texts(host, lines):
            if text.strip() in content or (wanted and wanted in typed_ledger.normalize(content)):
                return "steered (Orca; transcript verified)" if host == "codex" else "typed (Orca; transcript verified)"
        time.sleep(0.2)
    raise OrcaAmbiguous("Orca accepted input but target receipt is unconfirmed; do not resend")


def codex_deliver(thread_id: str, cwd: str, text: str, fallback_text: Optional[str] = None) -> str:
    """Desktop window first (live in the chat), then the standalone app-server daemon. Raises when
    nothing could take it, so the caller never counts an undelivered message as said. `text` is what
    is typed into a proven Orca terminal; the other routes send `fallback_text` (with the heading)."""
    # An Orca send can be accepted but ambiguous: never start another writer.
    how = _codex_orca_push(thread_id, cwd, text)
    if how:
        return how
    text = fallback_text or text
    errors = []
    try:
        how = _codex_desktop_push(thread_id, cwd, text)
        if how:
            return how
        errors.append("desktop: thread not open in the Codex app")
    except Exception as exc:
        errors.append(f"desktop: {exc}")
    if CODEX_SOCK.exists():
        try:
            return f"{asyncio.run(_codex_push(thread_id, text))} (daemon)"
        except Exception as exc:
            errors.append(f"daemon: {exc}")
    else:
        errors.append("daemon: socket absent")
    try:
        return _codex_exec_resume(thread_id, cwd, text)
    except Exception as exc:
        errors.append(f"exec resume: {exc}")
    raise RuntimeError("; ".join(errors))


def _codex_turn_running(path: Path) -> bool:
    started = completed = 0
    with path.open(errors="replace") as fh:
        for line in fh:
            if '"type":"task_started"' in line:
                started += 1
            elif '"type":"task_complete"' in line or '"type":"turn_aborted"' in line:
                completed += 1
    return started > completed


def codex_looks_frozen(path: Optional[Path], quiet_minutes: float = 10) -> Optional[str]:
    """A turn marked running whose transcript has been silent this long: the app froze, and
    the app's window stopped answering its engine and the chat showed 'running' for 40 minutes."""
    if not path or not _codex_turn_running(path):
        return None
    quiet = (time.time() - path.stat().st_mtime) / 60
    if quiet < quiet_minutes:
        return None
    return (f"this chat shows a turn running but nothing has been written for {int(quiet)} min: the Codex app "
            f"may be frozen (quit and reopen the ChatGPT app)")


def _codex_exec_resume(thread_id: str, cwd: str, text: str, wait_s: float = 45) -> str:
    """Last resort when the app can't take it: run the turn headless with `codex exec resume`, the same
    thread and transcript. Only on an idle thread (never a second writer on a running turn), and only
    counted as delivered once the message is in the thread's own transcript."""
    path = find_transcript("codex", thread_id, cwd)
    if not path:
        raise RuntimeError("no transcript for the thread")
    if _codex_turn_running(path):
        raise RuntimeError("a turn is running in the app; not starting a second one")
    log_path = STATE_ROOT / "codex-exec-resume.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as log_fh:
        log_fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {thread_id}\n")
        log_fh.flush()
        start = path.stat().st_size  # only text written after this point counts as delivered
        proc = subprocess.Popen([CODEX_BIN, "exec", "resume", "--skip-git-repo-check", thread_id, "-"], stdin=subprocess.PIPE,
                                stdout=log_fh, stderr=log_fh, cwd=cwd if os.path.isdir(cwd) else str(HOME),
                                start_new_session=True, text=True)
    proc.stdin.write(text)
    proc.stdin.close()
    # the most distinctive line, JSON-escaped the way the transcript stores it (a header like "[nudge] NUDGE"
    # is in every earlier message too: it once made a refused send look delivered)
    probe = json.dumps(max(text.splitlines(), key=len).strip()[:80], ensure_ascii=False)[1:-1]
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(2)
        with path.open("rb") as fh:
            fh.seek(start)
            new_text = fh.read().decode("utf-8", errors="replace")
        if probe and probe in new_text:
            return f"resumed headless (codex exec pid {proc.pid})"
        if proc.poll() is not None:
            raise RuntimeError(f"codex exec exited {proc.returncode} (see {log_path})")
    raise RuntimeError(f"message not in the transcript after {int(wait_s)} s (codex exec pid {proc.pid}, {log_path})")


async def _codex_push(thread_id: str, text: str) -> str:
    import websockets

    async with websockets.unix_connect(str(CODEX_SOCK), uri="ws://localhost/", max_size=None) as ws:
        counter = [0]

        async def call(method: str, params: dict) -> dict:
            counter[0] += 1
            rid = counter[0]
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 30))
                if msg.get("id") == rid:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg["result"]

        await call("initialize", {"clientInfo": {"name": "one_chat_watcher", "title": "watcher.py attach", "version": "1"},
                                  "capabilities": {}})
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "initialized"}))
        if thread_id not in (await call("thread/loaded/list", {})).get("data", []):
            await call("thread/resume", {"threadId": thread_id})
        thread = (await call("thread/read", {"threadId": thread_id, "includeTurns": True}))["thread"]
        running = [t for t in thread.get("turns") or [] if t.get("status") == "inProgress"]
        payload = [{"type": "text", "text": text}]
        if running:
            try:
                await call("turn/steer", {"threadId": thread_id, "expectedTurnId": running[-1]["id"], "input": payload})
                return "steered"
            except RuntimeError:
                pass
        await call("turn/start", {"threadId": thread_id, "input": payload})
        return "started"


# ---------------------------------------------------------------- watcher

def pin_officer_route(prefer: str) -> str:
    """An attached officer never runs on Fable, even when its partner chat does.

    A Claude route that names Fable, or names no model (`claude`, `claude:default`), would make the
    Claude CLI use the default model of your login. Those routes are rewritten to Opus, keeping any @effort.
    """
    out = []
    for item in str(prefer).split(","):
        item = item.strip()
        if not item:
            continue
        route, _, effort = item.partition("@")
        provider, _, model = route.partition(":")
        if provider == "claude" and (not model or model == "default" or "fable" in model.lower()):
            item = "claude:opus" + (f"@{effort}" if effort else "")
        out.append(item)
    return ",".join(out)


def attach_config(manifest: dict) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (manifest.get("attach") or {}).items() if v is not None})
    cfg["prefer"] = {**DEFAULTS["prefer"], **((manifest.get("attach") or {}).get("prefer") or {})}
    cfg["prefer"] = {host: pin_officer_route(route) for host, route in cfg["prefer"].items()}
    ctx = cfg.get("context")
    if isinstance(ctx, dict) and ctx.get("prefer"):
        cfg["context"] = {**ctx, "prefer": {h: pin_officer_route(r) for h, r in ctx["prefer"].items()}}
    return cfg


def reviewer_env(base: dict, cfg: dict, host: str) -> dict:
    """Pin the attached supervisor's effort without changing other one-chat-kit callers."""
    env = dict(base)
    effort = cfg.get("reasoning_effort")
    if effort and str(cfg["prefer"][host]).startswith("codex:"):
        if effort not in {"low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ValueError(f"Invalid attach.reasoning_effort: {effort}")
        env["ONE_CHAT_CODEX_REASONING_EFFORT"] = effort
    return env


def review_budget(state: dict, cfg: dict, now: float, *, reserve: bool = False) -> bool:
    """One rolling-hour budget for every attempt, regardless of its verdict or delivery."""
    recent = [at for at in state.get("review_attempts", []) if now - at < 3600]
    limit = int(cfg.get("max_per_hour") or 0)
    if limit and len(recent) >= limit:
        return False
    if reserve:
        state["review_attempts"] = recent + [now]
    return True


def review_key(progress: tuple) -> str:
    return json.dumps(progress, separators=(",", ":"))


def completion_claim(out: str, cfg: dict) -> bool:
    """A sign-off in a REPLY/BRIEF is still a sign-off; ignore quoted lookup history."""
    head = out.lstrip().splitlines()[0].strip().upper() if out.strip() else ""
    if any(head.startswith(d.upper()) for d in cfg.get("detach_when") or []):
        return True
    if not (cfg.get("done_check") or cfg.get("mission_check")):
        return False
    text = "\n".join(extract_block(out, key) for key in ("TO THE AGENT:", "NEXT:", "KEEP GOING:"))
    if not text.strip():
        text = strip_internal(out, cfg.get("internal_lines") or ["LOOKUP:", "EVIDENCE:", "WIKI:"])
    # Only affirmative, unambiguous stop instructions. A completed subtask is not a sign-off.
    # A warning/conditional/quoted earlier approval must not become a new approval.
    clauses = re.split(r"[.!?\n;]+", text)
    claim = re.compile(
        r"\b(?:all done|you(?:'|’| a)re (?:done|finished)|no (?:further|more) (?:action|work)(?: is)? (?:needed|required)|"
        r"no further action\b|nothing (?:else |more )?(?:left )?to do|"
        r"(?:the (?:whole )?(?:work|task|mission)|everything) is (?:done|complete|finished))\b", re.I)
    for clause in clauses:
        for match in claim.finditer(clause):
            # Negation/reporting must introduce the claim. A following instruction such as
            # "you're done, don't change anything else" does not negate the sign-off.
            prefix = clause[:match.start()]
            if not re.search(r"\b(?:if|unless|until|before|don['’]t|do not|never|not|said|says|wrote|claimed)\b", prefix, re.I):
                return True
    return False


def _push_tokens(text: str) -> set:
    """Tokens of what a message actually asks for (bookkeeping and the VERDICT line dropped)."""
    from expertlib.wiki import _tokens
    keep = [l for l in text.splitlines()
            if l.strip() and not re.match(r"^(VERDICT|RULES|LOOKUP|EVIDENCE|WAITING|WIKI|REFS):", l.strip())
            and not l.startswith("[")]
    return set(_tokens("\n".join(keep)))


def repeats_earlier(out: str, earlier: list[str], threshold: float = 0.7) -> bool:
    """True when `out` is the same push as one already sent (reworded or not)."""
    mine = _push_tokens(out)
    for e in earlier:
        theirs = _push_tokens(e)
        # share of the NEW message that is old content: a new argument that reuses the same command passes
        if len(mine) >= 10 and len(theirs) >= 5 and len(mine & theirs) / len(mine) >= threshold:
            return True
    return False


STALL_WINDOW_S = 30 * 60   # watch-only: a stalled chat gets at most one NUDGE per this long
DUPLICATE_WINDOW_S = 60 * 60  # the same typed text is never typed into one session twice within this long
_PEER_MARKERS = ("[peer]", "Another Claude session sent a message", "<cross-session-message", "<task-notification")


def mark_nudge(message: str, prefix: str = "[nudge]") -> str:
    """Typed delivery arrives as pasted text; the leading marker is how the main agent tells it from the user."""
    return message if message.lstrip().lower().startswith(prefix.lower()) else f"{prefix} {message.lstrip()}"


def recent_duplicate(state: dict, message: str, now: float, window: float = DUPLICATE_WINDOW_S) -> bool:
    k = typed_ledger.key(message)
    recent = {a: t for a, t in (state.get("typed_recent") or {}).items() if now - float(t) < window}
    state["typed_recent"] = recent
    return k in recent


def remember_typed(state: dict, message: str, now: float) -> None:
    state.setdefault("typed_recent", {})[typed_ledger.key(message)] = now


def _ts(rec: dict) -> Optional[float]:
    raw = rec.get("timestamp")
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _user_item(ts: Optional[float], text: str) -> Optional[tuple]:
    if text.lstrip().startswith(_PEER_MARKERS):
        return (ts, "PEER", text)
    return None if _is_noise(text) else (ts, "USER", text)


def _stall_items(host: str, path: Path) -> list[tuple[Optional[float], str, str]]:
    """(timestamp, role, text) with role AGENT, TOOL, USER or PEER, oldest first."""
    items = []
    for _, rec in _records(path):
        ts = _ts(rec)
        if _claude_format(host):
            if rec.get("isSidechain"):
                continue
            msg = rec.get("message") or {}
            if rec.get("type") == "assistant":
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                        items.append((ts, "AGENT", b["text"]))
                    elif isinstance(b, dict) and b.get("type") == "tool_use":
                        items.append((ts, "TOOL", b.get("name", "")))
            elif rec.get("type") == "user":
                it = _user_item(ts, _claude_text(msg.get("content")))
                if it:
                    items.append(it)
        else:
            p = rec.get("payload") or {}
            if rec.get("type") != "response_item":
                continue
            if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
                it = (ts, "AGENT", text) if p["role"] == "assistant" else _user_item(ts, text)
                if it:
                    items.append(it)
            elif str(p.get("type", "")).endswith("_call"):
                items.append((ts, "TOOL", str(p.get("name", ""))))
    return items


def watch_only_stall(host: str, path: Path, now: float, window: float = STALL_WINDOW_S) -> Optional[str]:
    """Why a watched chat counts as stalled, or None. (a) its last 3 assistant turns repeat each other;
    (b) for `window` seconds it only answered peer/system messages or waited, with no tool call or real user message."""
    items = _stall_items(host, path)
    turns = [t for _, r, t in items if r == "AGENT"]
    if len(turns) >= 3:
        a, b, c = (typed_ledger.normalize(t) for t in turns[-3:])
        if (a == b == c and a) or (repeats_earlier(b, [a]) and repeats_earlier(c, [a, b])):
            return "last 3 turns repeat each other"
    last_active = max((i for i, (_, r, _t) in enumerate(items) if r in ("TOOL", "USER")), default=-1)
    after = items[last_active + 1:]
    if len([x for x in after if x[1] == "AGENT"]) >= 2:
        start = items[last_active][0] if last_active >= 0 else after[0][0]
        if start is not None and now - start >= window:
            return f"{int((now - start) // 60)} min with only replies to peer/system messages or waiting, no tool activity"
    return None


def unread_user_signals(att: "Attachment", state: dict) -> bool:
    """True when the user wrote to the persona (`/<slug> <text>` or a bare `/<slug>`) and the watcher
    hasn't picked it up yet, or picked it up and hasn't acted on it."""
    if state.get("user_message") or state.get("reattach_pending"):
        return True
    try:
        return len(att.user_inbox.read_text().splitlines()) > state.get("user_inbox_seen", 0)
    except OSError:
        return False


def wiki_context_text(agent_dir: Path, slug: str, spec: dict, task: str, host: str, path: Optional[Path],
                      focus: str = "", wiki_root: Optional[Path] = None) -> str:
    """Wiki brief for the chat's project + the top facts for the live situation. Shared by the watcher
    and the regression harness so tests see exactly what a live review sees."""
    from expertlib.wiki import Wiki
    w = Wiki(agent_dir, slug, root=wiki_root, spec=spec)
    proj = w.resolve_project(task[:200]) if task else None
    name = proj["name"] if proj else None
    text = w.brief(name, limit=8)
    query = situation_query(host, path, focus) if path else ""
    rows = w.lookup(query, project=name, limit=8) if query else []
    hits = "".join(f"- [{r['page']}#{r['id']}] ({r['scope']}) {r['text'][:380]}\n" for r in rows)
    return (f"=== YOUR WIKI BRIEF ({name or '共通'}) ===\n{text[:4000]}\n=== END WIKI BRIEF ===\n\n"
            + (f"=== WIKI HITS FOR THIS SITUATION (looked up for you from the live situation; cite as "
               f"wiki:<page>#<id>; for more: `expert.py wiki {slug} lookup \"<words>\"`, full text: "
               f"`expert.py ref wiki:<page>#<id>`) ===\n{hits}=== END WIKI HITS ===\n\n" if hits else ""))


def situation_query(host: str, path: Path, focus: str = "") -> str:
    """The live situation as one lookup query: the user's latest asks plus the agent's latest message.
    A whole situation retrieves better than typed keywords."""
    users, agent = [], ""
    for role, text in iter_events(host, path):
        if role == "USER":
            users.append(text)
        elif role == "AGENT":
            agent = text
    parts = [focus] if focus else []
    parts += [u[:300] for u in users[-2:]] + [agent[:500]]
    return " ".join(p for p in parts if p).strip()[:1200]


def claude_project_dir(cwd: Path, home: Optional[Path] = None) -> Path:
    """Where Claude Code (config dir `home`, default ~/.claude) keeps transcripts of runs started in `cwd`."""
    return (home or Path.home() / ".claude") / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def prune_transcripts(cwd: Path, max_mb: float) -> int:
    """Keep the persona's own transcript folder under max_mb by deleting the oldest files. Their text
    stays searchable: recall.py search has already indexed them."""
    d = claude_project_dir(cwd)
    if not d.is_dir():
        return 0
    files = sorted((f for f in d.glob("*.jsonl")), key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    removed = 0
    while files and total > max_mb * 1024 * 1024:
        f = files.pop(0)
        total -= f.stat().st_size
        f.unlink(missing_ok=True)
        removed += 1
    return removed


def corrections_text(agent_dir: Path, slug: str, spec: dict, page: Optional[str], session: str,
                     wiki_root: Optional[Path] = None) -> str:
    """Pushes this persona got wrong before (attach.corrections_page in its wiki), this session's own
    first, newest first. Recording a correction is useless if the next review doesn't read it: nudge
    repeated the same refused push five times in one chat."""
    if not page:
        return ""
    from expertlib.wiki import Wiki
    facts, _ = Wiki(agent_dir, slug, root=wiki_root, spec=spec).facts_of(page)
    rows_in = []
    for f in facts:  # a compiled page (wiki-maintainer compact) holds many corrections as bullets
        parts = [l[2:] for l in f.get("text", "").splitlines() if l.startswith("- ")] if f.get("type") == "compiled" else [f.get("text", "")]
        rows_in += [dict(f, text=t) for t in parts if t and "Page purpose:" not in t]
    facts = rows_in
    if not facts:
        return ""
    short = session[:8]
    mine = [f for f in facts if short and (short in f.get("text", "") or any(short in e for e in f.get("evidence") or []))]
    rest = [f for f in facts if f not in mine]
    rows = [f"- THIS CHAT: {f['text']}" for f in reversed(mine)] + [f"- {f['text']}" for f in reversed(rest)][:20]
    return ("=== PUSHES YOU GOT WRONG BEFORE (never repeat one of these, or a reworded version, in a matching "
            "situation; if the only push you have left is one of these, stay quiet) ===\n"
            + "\n".join(rows)[:6000] + "\n=== END ===\n\n")


def review_prompt(brief: Path) -> str:
    who = settings.get("user_name")
    return (f"ATTACHED REVIEW. Read {brief} in full first: it holds the trigger, the "
            f"user's focus and the live session digest. Then respond per your output contract. "
            f"Commands: run expert.py, recall.py and watcher.py as `python3 {settings.EXPERTS / 'expert.py'}`, "
            f"`python3 {settings.KIT / 'recall' / 'recall.py'}` and `python3 {WATCHER_CMD[1]}`."
            + (f" The user's name is {who}." if who else ""))


def claude_peer_info(session: str) -> dict:
    """The live session's registry entry (name, messagingSocketPath) plus its current permission mode
    (latest `permissionMode` in its transcript): a relay must run in the same mode, or Claude Code holds
    the messages between them for approval."""
    info: dict = {}
    d, home = claude_registry(session)
    if d:
        info = {"name": d.get("name"), "socket": d.get("messagingSocketPath"), "home": str(home)}
    for p in claude_transcripts(f"*/{session}.jsonl"):
        try:
            with p.open("rb") as fh:
                fh.seek(max(0, p.stat().st_size - 2_000_000))
                modes = re.findall(rb'"permissionMode":"([A-Za-z]+)"', fh.read())
            if modes:
                info["mode"] = modes[-1].decode()
        except OSError:
            pass
        break
    return info


RELAY_SYSTEM = ("You are a message relay for an officer agent. When a message from another session arrives, "
                "do nothing: call no tool and answer with the single word OK. When the user asks you to send a "
                "message, call SendMessage exactly once with the given recipient and the text copied verbatim, "
                "then answer SENT or the error.")
CROSS_RE = re.compile(r'<cross-session-message\b([^>]*)>\n?(.*?)\n?</cross-session-message>', re.S)


class ClaudeRelay:
    """The persona's own address in Claude Code's messaging between agents. A real headless Claude
    session, named so the attached agent can SendMessage it. It sends the persona's messages with
    SendMessage, and every message the agent sends back lands in the relay's transcript, where the watcher
    reads it. Only messages from the attached session's own socket are accepted."""

    def __init__(self, name: str, mode: str, cwd: Path, log: Callable[[str], None], home: Optional[Path] = None):
        self.name, self.mode, self.cwd, self.log = name, mode, cwd, log
        self.home = home  # the attached session's Claude config dir: the relay must share it to see that peer
        self.proc: Optional[subprocess.Popen] = None
        self.session_id: Optional[str] = None
        self.offset = 0
        self._results: list[str] = []
        self._lock = threading.Lock()

    def start(self) -> None:
        self.cwd.mkdir(parents=True, exist_ok=True)
        cmd = claude_cmd() + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--name", self.name, "--model", "haiku", "--tools", "SendMessage", "--permission-mode", self.mode,
               "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands", "--system-prompt", RELAY_SYSTEM]
        env = claude_env(self.home, drop=("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, cwd=str(self.cwd), env=env)
        threading.Thread(target=self._read, daemon=True).start()
        for _ in range(60):  # the session id arrives with the first system event
            if self.session_id:
                break
            time.sleep(0.5)
        self.log(f"relay {self.name!r} up (pid {self.proc.pid}, mode {self.mode}, session {self.session_id})")

    def _read(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("session_id") and not self.session_id:
                self.session_id = ev["session_id"]
            if ev.get("type") == "result":
                with self._lock:
                    self._results.append(str(ev.get("result") or ""))

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def send(self, to: str, message: str, timeout: int = 150) -> str:
        if not self.alive() or not self.proc or not self.proc.stdin:
            raise RuntimeError("relay is not running")
        with self._lock:
            before = len(self._results)
        prompt = ("Use the SendMessage tool exactly once, then stop. to = " + json.dumps(to) + ". message = the text "
                  "between <msg> and </msg>, copied VERBATIM (every line, nothing added or removed).\n<msg>\n"
                  + message + "\n</msg>")
        self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
        self.proc.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            with self._lock:
                if len(self._results) > before:
                    out = self._results[-1]
                    break
            time.sleep(0.5)
        else:
            raise RuntimeError("relay timed out")
        if out.strip().upper() != "SENT":
            raise RuntimeError(out.strip()[-200:] or "relay did not confirm")
        return "sent"

    def transcript(self) -> Optional[Path]:
        if not self.session_id:
            return None
        p = claude_project_dir(self.cwd, self.home) / f"{self.session_id}.jsonl"
        if not p.exists():  # macOS resolves /tmp -> /private/tmp; match by session id anywhere
            hits = claude_transcripts(f"*/{self.session_id}.jsonl")
            p = hits[0] if hits else p
        return p if p.exists() else None

    def inbound(self) -> list[dict]:
        """New messages other sessions sent to this relay: [{'from': 'uds:...', 'name': ..., 'text': ...}]."""
        p = self.transcript()
        if not p:
            return []
        out = []
        with p.open() as fh:
            fh.seek(self.offset)
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("type") != "queue-operation" or r.get("operation") != "enqueue":
                    continue
                for attrs, body in CROSS_RE.findall(str(r.get("content") or "")):
                    a = dict(re.findall(r'([\w-]+)="([^"]*)"', attrs))
                    out.append({"from": a.get("from", ""), "name": a.get("from-name", ""), "text": body.strip()})
            self.offset = fh.tell()
        return out


def _watch_log(att: Attachment, msg: str) -> None:
    att.dir.mkdir(parents=True, exist_ok=True)
    with att.watch_log.open("a") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


_FIND = object()


def observe_since(att) -> Optional[float]:
    """When watch-only mode was turned on for this chat, or None when it is not watch-only."""
    try:
        return float(json.loads(att.observe_flag.read_text()).get("at") or 0)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        return 0.0


def authorized_attachment(att, cwd, cfg, state, path=_FIND):
    if not cfg.get("require_explicit_attach"):
        return True
    # Watch-only never writes into the chat, so it needs no /nudge in it; a detach after it was turned on still ends it.
    since = observe_since(att)
    if since is not None:
        revoked = max(float(state.get("consent_revoked_at") or 0), float(att.load().get("consent_revoked_at") or 0))
        if att.consent_revoked.exists():
            try:
                revoked = max(revoked, float(att.consent_revoked.read_text()))
            except ValueError:
                pass
        if since > revoked:
            return True
    # Read revocation from disk too: detach may happen during a slow persona run.
    latest = att.load()
    state["consent_revoked_at"] = max(state.get("consent_revoked_at", 0), latest.get("consent_revoked_at", 0))
    if att.consent_revoked.exists():
        state["consent_revoked_at"] = max(state["consent_revoked_at"], float(att.consent_revoked.read_text()))
    if path is _FIND:  # the watch loop passes its already-resolved transcript
        path = find_transcript(att.host, att.session, cwd)
    receipt = attach_consent.authorize(path, att.host, att.session, att.slug, state)
    if not receipt:
        return False
    if state.get("attach_consent") != receipt:
        state["attach_consent"] = receipt
        att.save(state)
    return True


def _mark_stopped(att: Attachment, reason: str) -> None:
    """Record why the watcher ended unless something (detach, the loop itself) already said why."""
    st = att.load()
    if st.get("pid") not in (None, os.getpid()):
        return  # a replacement already owns the state
    if not st.get("detached_reason"):
        st["detached_reason"], st["detached_at"] = reason, time.time()
        att.save(st)


_RELAYS: list = []  # relays this watcher started; stopped when it exits, however it exits


def exclusive_watcher(fn):
    @wraps(fn)
    def guarded(att, **kw):
        att.dir.mkdir(parents=True, exist_ok=True)
        with open(str(att.state_path) + ".watcher.lock", "a+") as lock:
            deadline = time.monotonic() + (10 if kw.pop("replacing", False) else 0)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        _watch_log(att, "watcher already owns session; duplicate exits")
                        return 0
                    time.sleep(0.05)  # replacement worker waits, never the caller
            return fn(att, **kw)
    return guarded


@exclusive_watcher
def watch(att: Attachment, **kw: Any) -> int:
    """Run the watcher; a SIGTERM or an uncaught crash is logged and recorded, never a silent death."""
    def on_term(signum: int, frame: Any) -> None:
        _watch_log(att, "stopped by SIGTERM")
        _mark_stopped(att, "stopped (SIGTERM)")
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, on_term)
    except ValueError:  # not the main thread (tests): no handler
        pass
    children = ChildProcesses()
    try:
        return _watch(att, children=children, **kw)
    except Exception as exc:
        import traceback
        last = traceback.format_exc().strip().splitlines()[-1]
        _watch_log(att, f"crashed: {last}")
        _mark_stopped(att, f"crashed: {_clip(last, 200)}")
        return 1
    finally:
        children.close()
        for r in _RELAYS:  # never leave a relay session running after the watcher is gone
            r.stop()


def wait_for_reset(att: Attachment, pid: int, started: float, timeout: float = 15) -> bool:
    """Wait for the replacement's lock-protected reset receipt, not process launch."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = att.load()
        if state.get("pid") == pid and float(state.get("reset_at") or 0) >= started:
            return True
        time.sleep(0.1)
    return False


def reset_runtime_state(att: Attachment, state: dict) -> dict:
    """Reset session-local scheduling under the exclusive watcher lock.

    Keep the mission, learning, inbox and delivery ledger. Snapshot before any
    change; ambiguous delivery receipts remain evidence, never mark them sent.
    """
    snapshot_dir = att.dir / "resets"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot = snapshot_dir / f"{att.host}-{att.session}-{time.time_ns()}.json"
    snapshot.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    for key in ("greeted", "greeting_failed", "greet_attempts", "greet_notice_sent", "greet_failure", "greeted_delivery_at", "judged_turn", "persona_retry", "model_recovery",
                "waiting", "parked", "orca_draft_waiting", "reattach_pending", "user_message",
                "done_check_asked", "done_check_turn", "done_check_token", "handover_prepare_attempt",
                "handover_prepare_count", "handover_prepare_at", "catchup_window_logged",
                "undelivered_alert_at", "detached_reason", "detached_at"):
        state.pop(key, None)
    state.update(unanswered=0, idle_deliveries=0, recent=[], pending_review=True,
                 reset_at=time.time(), user_signal_at=time.time(), reset_snapshot=str(snapshot),
                 reset_review_pending=True)
    # Keep inbox cursors: re-read unanswered questions without replaying answered ones.
    state.setdefault("inbox_seen", 0)
    att.held_message.unlink(missing_ok=True)  # the reset's review replaces any message still held for a draft
    att.pause_flag.unlink(missing_ok=True)
    att.save(state)
    _watch_log(att, "runtime reset: preserved mission, inbox, delivery receipts and learning")
    return state


def _watch(att: Attachment, *, children: ChildProcesses, cwd: str, focus: str, cfg: dict, agent_dir: Path,
           context_dir: Optional[Path] = None, reset_runtime: bool = False) -> int:
    def log(msg: str) -> None:
        _watch_log(att, msg)

    att.dir.mkdir(parents=True, exist_ok=True)
    state = att.load()
    ledger = delivery_ledger(att)
    from .delivery_status import review_context
    from .delivery_window import latest_completed_window, catchup_active
    if att.slug == "nudge":
        # Transport/acknowledgement now have explicit states. Old lack-of-reply
        # counters cannot establish that the main session has ignored advice.
        state.update(unanswered=0, idle_deliveries=0)
        state.pop("tools_at_delivery", None)
    if not authorized_attachment(att, cwd, cfg, state):
        _mark_stopped(att, "no explicit user attachment for this session")
        return 0
    if reset_runtime:
        state = reset_runtime_state(att, state)
    if focus:
        state["focus"] = focus
    first = find_transcript(att.host, att.session, cwd)
    if "judged_turn" not in state:  # turns that finished before attaching are not judged
        state["judged_turn"] = scan(att.host, first, att.prefix, att.own_typed())[0] if first else None
    att.out_log.touch()
    att.inbox.touch()
    state.setdefault("inbox_seen", len(att.inbox.read_text().splitlines()))
    state.update(slug=att.slug, host=att.host, session=att.session, cwd=cwd, pid=os.getpid(),
                 attached_at=state.get("attached_at") or time.time())
    att.save(state)
    log(f"attached {att.slug} to {att.host} session {att.session}")
    if att.slug == "nudge":
        log("local capacity recovery enabled for main session and reviewer; backoff 8/16/32/60s")
    stall_s = int(cfg.get("stall_minutes") or 0) * 60
    context_file = att.dir / f"{att.host}-{att.session}.context.md"
    child_env = {k: v for k, v in os.environ.items() if k not in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")}
    child_env["ONE_CHAT_AGENT_SLUG"] = att.slug
    child_env["ONE_CHAT_WATCHING"] = "1"  # the officer's own runs are never watched
    if cfg.get("keep_transcripts", True):
        # Every review is kept where Claude/Codex keep any chat, so recall.py search indexes it (and keeps
        # its text after the file is gone). The persona's own folder is capped below.
        child_env["ONE_CHAT_KEEP_SESSION"] = "1"
        prune_transcripts(agent_dir, float(cfg.get("transcripts_max_mb") or 300))
    # Lean by default: a reviewer needs its persona prompt and the brief, not the host's CLAUDE.md,
    # memory index, MCP servers, skills and hooks.
    if cfg.get("lean", True):
        child_env["ONE_CHAT_LEAN"] = "1"
        if cfg.get("lean_tools"):
            child_env["ONE_CHAT_LEAN_TOOLS"] = " ".join(cfg["lean_tools"])

    # Two-way: the persona's own address in Claude Code's messaging between agents (ClaudeRelay).
    relay_box: dict = {"relay": None, "peer": {}, "checked": 0.0}

    def relay_name(peer: dict) -> str:
        base = re.sub(r"[^a-z0-9]+", "-", (peer.get("name") or att.session[:8]).lower()).strip("-")
        return f"{att.slug}-for-{base}"[:60]

    def ensure_relay(force: bool = False) -> Optional[ClaudeRelay]:
        if att.host != "claude" or not cfg.get("relay", True):
            return None
        if not force and time.time() - relay_box["checked"] < 30 and relay_box["relay"] and relay_box["relay"].alive():
            return relay_box["relay"]
        relay_box["checked"] = time.time()
        peer = claude_peer_info(att.session)
        if not peer.get("name"):
            return relay_box["relay"]
        relay_box["peer"] = peer
        mode = peer.get("mode") or "default"
        r = relay_box["relay"]
        home = Path(peer["home"]) if peer.get("home") else None
        if r and r.alive() and r.mode == mode and r.home == home:
            return r
        if r:
            log(f"relay restart (mode {r.mode} -> {mode}, home {r.home} -> {home}, alive={r.alive()})")
            r.stop()
        try:
            r = ClaudeRelay(relay_name(peer), mode, att.dir / "relay", log, home=home)
            r.start()
            _RELAYS.append(r)
            relay_box["relay"] = r
            state["relay"] = {"name": r.name, "pid": r.proc.pid if r.proc else None}
            att.save(state)
        except Exception as exc:
            log(f"relay start failed: {exc}")
            relay_box["relay"] = None
        return relay_box["relay"]

    def relay_inbound() -> None:
        r = relay_box["relay"]
        if not r:
            return
        try:
            msgs = r.inbound()
        except OSError as exc:
            log(f"relay read failed: {exc}")
            return
        for m in msgs:
            if relay_box["peer"].get("socket") and m["from"] != f"uds:{relay_box['peer']['socket']}":
                log(f"relay: ignored a message from {m['name'] or m['from']} (not the attached chat)")
                continue
            with att.inbox.open("a") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} | " + m["text"].replace("\n", " / ") + "\n")
            log(f"relay: message from the agent: {m['text'][:120]!r}")

    def gather_context() -> None:
        """Once per attachment: ask the configured context agent what this chat's work is part of."""
        ctx = cfg.get("context") or {}
        if not ctx.get("agent") or context_file.exists():
            return
        path = find_transcript(att.host, att.session, cwd)
        if not path:
            return
        ask_file = att.dir / f"{att.host}-{att.session}.context-ask.md"
        ask_file.write_text(
            f"CONTEXT-BRIEF\nasked by: {att.slug} (attached to a live {att.host} session)\n"
            f"main agent cwd: {cwd}\n\n{ctx.get('ask', '')}\n\n"
            f"=== LIVE SESSION DIGEST ===\n{digest(att.host, path, own_prefix=att.prefix, own=att.own_typed())}\n=== END DIGEST ===\n")
        prompt = (f"CONTEXT-BRIEF. Read {ask_file} in full first (cat it). Answer per your CONTEXT-BRIEF "
                  f"entry mode: read-only, post nothing, write nothing, ask nobody.")
        prefer = (ctx.get("prefer") or cfg["prefer"])[att.host]
        cmd = [*EXPERT_CMD, "run", ctx["agent"], prompt, "--prefer", prefer, "--with-refs",
               "--write", "--cwd", str(context_dir or agent_dir.parent / ctx["agent"]), "--timeout", str(ctx.get("timeout", 600))]
        try:
            res = children.run(cmd, timeout=int(ctx.get("timeout", 600)) + 120, env=child_env)
        except CancelledReview:
            return
        except subprocess.TimeoutExpired:
            log(f"context: {ctx['agent']} timed out")
            return
        if res.returncode != 0 or not res.stdout.strip():
            log(f"context: {ctx['agent']} failed: {(res.stderr or res.stdout).strip().splitlines()[-1:]}")
            return
        context_file.write_text(res.stdout.strip() + "\n")
        log(f"context: gathered from {ctx['agent']} ({len(res.stdout)} chars)")

    import threading
    context_done = threading.Event()

    def gather_context_then_signal() -> None:
        try:
            gather_context()
        finally:
            context_done.set()

    threading.Thread(target=gather_context_then_signal, daemon=True).start()
    watch_started = time.time()

    def wiki_brief_block() -> str:
        """The persona's wiki in front of it every review (not left to it remembering to look): the
        project brief plus a lookup over the live situation. Project from the context brief's TASK line."""
        if not cfg.get("wiki_brief", True) or not (agent_dir / "wiki").exists():
            return ""
        try:
            ctx = context_file.read_text() if context_file.exists() else ""
            task = next((l.split(":", 1)[1] for l in ctx.splitlines() if l.strip().upper().startswith("TASK:")), "")
            path = find_transcript(att.host, att.session, cwd)
            return wiki_context_text(agent_dir, att.slug, manifest_wiki or {}, task, att.host, path, state.get("focus") or "")
        except Exception as exc:
            log(f"wiki brief failed: {exc}")
            return ""

    def corrections_block() -> str:
        try:
            return corrections_text(agent_dir, att.slug, manifest_wiki or {}, cfg.get("corrections_page"), att.session)
        except Exception as exc:
            log(f"corrections read failed: {exc}")
            return ""

    def last_delivery_block(path: Path) -> str:
        """The persona's last message and everything the agent did/said since: so it can see a push-back."""
        ld = state.get("last_delivery") or {}
        if not ld.get("text"):
            return ""
        events = mark_own(iter_events(att.host, path), att.prefix, att.own_typed())
        since = events[int(ld.get("event_count") or 0):]
        lines = [f"[{r}] {_clip(t, 600 if r in ('AGENT', 'USER') else 240)}" for r, t in since][-30:]
        earlier = [d for d in state.get("deliveries") or [] if d.get("at") != ld.get("at")][-3:]
        earlier_block = ("=== YOUR EARLIER MESSAGES IN THIS CHAT (before the last one; never resend the same argument) ===\n"
                         + "\n---\n".join(f"({time.strftime('%H:%M', time.localtime(d['at']))}) {d['text'][:700]}" for d in earlier)
                         + "\n=== END ===\n\n") if earlier else ""
        count = (("(No reply is not evidence of refusal. Delivery, explicit reading and completion are separate; "
                  "do not escalate against queued or unacknowledged advice.)\n") if att.slug == "nudge" else
                 (f"(You have sent {state.get('unanswered', 0)} message(s) in this chat since the user last wrote. "
                  "If 2 or more of them pushed the same point and it still refuses, invoke the user's authority.)\n"))
        return earlier_block + count + (f"=== YOUR LAST MESSAGE TO THE AGENT ({time.strftime('%H:%M', time.localtime(ld['at']))}) ===\n"
                f"{ld['text'][:1500]}\n=== WHAT THE AGENT (AND USER) DID OR SAID SINCE ===\n"
                + ("\n".join(lines) or "(nothing yet)") + "\n=== END ===\n\n")

    last_brief = {"text": "", "pending_ids": set()}

    def images_block(path: Path) -> str:
        if not cfg.get("visuals"):
            return ""
        try:
            imgs = session_images(att.host, path, att.dir / f"{att.host}-{att.session}.images",
                                  limit=int(cfg.get("visuals_limit") or 6))
        except Exception as exc:  # a broken image must never stop a review
            log(f"session images failed: {exc}")
            return ""
        if not imgs:
            return ""
        return ("=== IMAGES IN THIS SESSION (screenshots/renders the agent looked at or made; oldest -> newest) ===\n"
                + "\n".join(f"{i + 1}. {p}" for i, p in enumerate(imgs)) + "\n=== END IMAGES ===\n\n")

    def mission_review(path: Path):
        root, board = mission.board_location(cwd)
        archive = att.dir / f"{att.host}-{att.session}.requests.json"
        extras = [state.get("focus") or ""]
        if att.user_inbox.exists():
            for line in att.user_inbox.read_text().splitlines():
                try:
                    item = json.loads(line)
                    if item.get("text"):
                        extras.append(item["text"])
                except ValueError:
                    pass
        try:
            requests = mission_archive(att.host, path, archive, att.prefix, extras, own=att.own_typed())
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            issue = f"Preserve and repair the full request archive {archive}: {exc}"
            return [issue], "=== PERSISTENT MISSION CHECKLIST ===\nOPEN: " + issue + "\n"
        key = f"{att.host}-{att.session}"
        issues, rows = mission.read_audit(root, board, key, requests)
        block = (f"=== PERSISTENT MISSION CHECKLIST ===\nPM root: {root}\nPM file: {board}\n"
                 f"Mission key: {key}\nFull request archive (read in full): {archive}\n"
                 "Read the original ask, ALL corrections and the board; maintain one spec per requirement, "
                 "including completed behavior that must not regress. Register/reconcile with "
                 "watcher.py pm mission KEY REQUESTS_FILE TASK... in the PM root. "
                 "Use pm cover KEY REQUESTS_FILE REQUEST_N TASK SPEC_N rationale to link EVERY request to its criteria; "
                 "refreshing pm mission alone does not cover a new ask. "
                 "Before DONE, inspect and verify EVERY spec individually with pm verify, then pm audit. "
                 "Hashes only detect changes; you must inspect results for actual correctness. "
                 "Build waiting flows with explicit assumptions and simulated dependencies; do not claim live proof.\n"
                 + "\n".join(rows + ["OPEN: " + item for item in issues]) + "\n=== END MISSION ===\n\n")
        return issues, block

    candidate_research = handover.CandidateResearch(agent_dir, att.slug, att.host, att.session,
                                                    cfg.get("_wiki_spec") or {}, log)

    handover_memo: dict = {"key": None, "at": 0.0, "value": None}

    def handover_inputs(path) -> tuple:
        """Cheap stat fingerprint of what prepare_handover reads: transcript, /nudge inbox, focus, the
        session's page/manifest/supplement and every wiki fact/page file."""
        wiki = agent_dir / "wiki"
        page = handover_memo["value"][0] if handover_memo["value"] else None
        files = [path, att.user_inbox] + ([page, page.parent / "sources.json", page.parent / "supplement.md",
                                           page.parent / "project-context.json"] if page else [])
        lib = sorted((wiki / "facts").glob("*.jsonl")) + sorted((wiki / "pages").glob("*.md"))
        return (state.get("focus") or "", tuple(transcript_cache.file_key(f) for f in files),
                tuple((f.name, transcript_cache.file_key(f)) for f in lib))

    def prepared_handover(path):
        """prepare_handover re-parsed the transcript, ~700 wiki facts and the project registry on every
        4 s pass. Reuse it until an input changes; registered project docs
        are outside the fingerprint, so re-prepare at least every HANDOVER_REFRESH_S as well."""
        key = handover_inputs(path)
        if (handover_memo["value"] is None or key != handover_memo["key"]
                or time.time() - handover_memo["at"] >= HANDOVER_REFRESH_S):
            handover_memo["value"] = prepare_handover(att, agent_dir, cfg, path, state.get("focus") or "")
            handover_memo.update(key=handover_inputs(path), at=time.time())  # after: prepare writes these files
        return handover_memo["value"]

    def handover_status(path):
        try:
            page, version, receipt = prepared_handover(path)
            candidate_research.poll()
            read = handover.is_read(page, receipt)
            block = (f"=== REQUIRED SESSION PRACTICES HANDOVER ===\nWiki page: {page}\n"
                     f"Status: {'READ IN FULL' if read else 'NOT READ IN FULL'}\nVersion: {version}\n"
                     f"Read command for main agent: watcher.py handover {att.slug} (then every indicated --part).\n"
                     f"Research candidates (not all applicable): {page.parent / 'candidate-sources.md'}\n"
                     "Check practices against EVERY planned activity. Add missing sourced practices to "
                     f"{page.parent / 'supplement.md'}; a changed page must be read again. "
                     "Never read/acknowledge on the main agent's behalf. Until read, direct it to the page "
                     "before implementation; help repair missing sources. A delivered link is not a read.\n"
                     "=== END HANDOVER ===\n\n")
            return read, version, block
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            return False, "unavailable", f"Required practices handover unavailable: {exc}\n"

    def run_persona(trigger: str, path: Path, brief_text: Optional[str] = None,
                    request_prompt: Optional[str] = None) -> Optional[str]:
        if att.slug == "nudge" and not review_budget(state, cfg, time.time()):
            return None
        # The digest goes in a file, not the prompt: it quotes the session verbatim and
        # can be long. The persona reads the file first.
        retry_brief = brief_text
        brief = att.dir / f"{att.host}-{att.session}.brief.md"
        if brief_text is None:
            brief_text = (
                f"ATTACHED REVIEW\nhost: {att.host}\nmain agent cwd: {cwd}\ntrigger: {trigger}\n"
                f"user focus: {state.get('focus') or '<none>'}\n\n"
                + (f"=== TASK CONTEXT (what this chat's work is part of; gathered once at attach) ===\n"
                   f"{context_file.read_text()}\n=== END TASK CONTEXT ===\n\n" if context_file.exists() else "")
                + (handover_status(path)[2] if cfg.get("require_handover") else "")
                + wiki_brief_block()
                + corrections_block()
                + (f"=== PUSH HARDER: the user re-attached you to this chat {state['reattach_count']} time(s) while you "
                   f"were still watching or after you signed off. Be more demanding here than usual: don't call it "
                   f"DONE or ON_TRACK without real end-to-end evidence. ===\n\n" if state.get("reattach_count") else "")
                + (mission_review(path)[1] if cfg.get("mission_check") else "")
                + images_block(path)
                + last_delivery_block(path)
                + f"=== LIVE SESSION DIGEST (oldest -> newest; last lines = where the main agent is now) ===\n"
                f"{digest(att.host, path, own_prefix=att.prefix, own=att.own_typed())}\n=== END DIGEST ===\n"
            )
        pending = ledger.pending() if att.slug == "nudge" else []
        last_brief["pending_ids"] = {row["id"] for row in pending}
        if att.slug == "nudge":
            brief_text += "\n\n" + review_context(ledger.snapshot()) + "\n"
            if pending:
                brief_text += ("\nQUEUED ITEMS TO RECONCILE INTO ONE RESPONSE:\n"
                               "These have NOT reached the main session. Re-evaluate them against the latest user "
                               "direction and current work. Combine only still-relevant points into ONE reply; "
                               "discard superseded advice rather than appending it blindly. Never count queue age as refusal.\n"
                               + "\n\n".join(f"{row['id']} [{row['kind']}]: {row['text']}" for row in pending) + "\n")
        if att.slug == "nudge" and request_prompt is None:
            brief_text += "".join(r for r in (NOW_REQUEST, POINT_REQUEST, STATUS_REQUEST) if r not in brief_text)
            projects = known_projects(agent_dir, att.slug, manifest_wiki)
            if projects and PROJECT_MARKER not in brief_text:
                brief_text += project_request(state, projects)
            if MAP_REQUEST not in brief_text:
                brief_text += MAP_REQUEST + map_block(state.get("map"), state.get("map_rejected") or "", att.state_path)
        last_brief["text"] = brief_text
        brief.write_text(brief_text)
        prompt = request_prompt or review_prompt(brief)
        prefer = cfg["prefer"][att.host]
        # Stick with the provider of the last good review (its resumed session), except never let a
        # Claude session jump ahead of a Codex route listed first: a resumed Claude session re-reads
        # its whole history on every review.
        provider = state.get("reviewer_provider")
        if provider == "claude" and any(r.strip().startswith("codex:") for r in prefer.split(",")):
            provider = None
        if att.slug == "nudge" and provider:
            routes = prefer.split(",")
            prefer = ",".join(sorted(routes, key=lambda route: not route.strip().startswith(f"{provider}:")))
        cmd = [*EXPERT_CMD, "run", att.slug, prompt, "--prefer", prefer,
               "--with-refs", "--cwd", str(agent_dir), "--timeout", str(cfg["timeout"])]
        retry_state = state.get("persona_retry") or {}
        if att.slug == "nudge" and retry_state.get("trigger") == trigger:
            # Bypass only the failed route's cooldown, retaining its configured
            # reasoning effort. Never force a quota-exhausted backup provider.
            route = retry_state.get("route")
            pinned = next((item.strip() for item in cfg["prefer"][att.host].split(",")
                           if route and item.strip().split("@", 1)[0] == route), None)
            if pinned:
                cmd[cmd.index("--prefer") + 1] = pinned
                cmd += ["--force"]
        if cfg.get("write"):
            cmd.append("--write")
        if cfg.get("no_fallback"):
            cmd.append("--no-fallback")
        result_file = att.dir / f"{att.host}-{att.session}.persona-result.json"
        env = reviewer_env(child_env, cfg, att.host)
        if att.slug == "nudge":
            review_budget(state, cfg, time.time(), reserve=True)
            att.save(state)
            env["ONE_CHAT_ATTACHED_REVIEW"] = "1"
            for provider, session in state.get("reviewer_sessions", {}).items():
                env[f"ONE_CHAT_REVIEWER_{provider.upper()}_SESSION"] = session
            result_file.unlink(missing_ok=True)
            cmd += ["--output", str(result_file)]
        users_before = scan(att.host, path, att.prefix, att.own_typed())[1]
        try:
            res = children.run(cmd, timeout=int(cfg["timeout"]) + 120,
                               env=env,
                               cancel=lambda: not authorized_attachment(att, cwd, cfg, state))
        except CancelledReview:
            log(f"{trigger}: review cancelled after detachment")
            return None
        except subprocess.TimeoutExpired:
            log(f"{trigger}: persona timed out")
            return None
        if att.slug == "nudge":
            from .model_recovery import schedule_persona_retry
            try:
                result = json.loads(result_file.read_text())
            except (OSError, ValueError):
                result = {"status": "error", "attempts": [
                    {"stderr": res.stderr or res.stdout}]} if res.returncode else {"status": "ok"}
            for attempt in result.get("attempts") or []:
                provider = attempt.get("provider")
                metadata = attempt.get("metadata") or {}
                sessions = state.setdefault("reviewer_sessions", {})
                missing = metadata.get("missing_reviewer_session")
                if missing and missing == sessions.get(provider):
                    sessions.pop(provider)
                    log(f"reviewer session no longer available ({provider})")
                    continue
                session = metadata.get("session_id")
                if provider in ("claude", "codex") and session:
                    try:
                        session = str(uuid.UUID(session))
                    except (ValueError, AttributeError, TypeError):
                        continue
                    if session != sessions.get(provider):
                        sessions[provider] = session
                        log(f"reviewer session recorded ({provider}, {session[:8]})")
            actual = (result.get("actual") or {}).get("provider")
            if result.get("status") == "ok" and actual in state.get("reviewer_sessions", {}):
                state["reviewer_provider"] = actual
            retry = (schedule_persona_retry(state, result, trigger, time.time(), retry_brief)
                     if request_prompt is None else None)
            att.save(state)
            if retry:
                log(f"{trigger}: capacity retry {retry['attempts']} queued in "
                    f"{int(retry['next_at'] - time.time()) + 1}s; watcher remains active")
        if res.returncode != 0:
            log(f"{trigger}: persona failed: {(res.stderr or res.stdout).strip().splitlines()[-1:]}")
            return None
        if request_prompt is not None:
            return res.stdout
        try:  # live one-line description of the chat; a missing line keeps the last value
            changed = False
            pkind, proj = parse_project(res.stdout, known_projects(agent_dir, att.slug, manifest_wiki), state.get("project"),
                                        fallback=bool(state.get("project_rejected")))
            if pkind == "ok":
                old = state.get("project") or {}
                if (proj["id"], proj["sub"] or "", proj["text"]) != (old.get("id"), old.get("sub") or "", old.get("text")):
                    state["project"], changed = {**proj, "at": time.time()}, True
                if state.pop("project_rejected", None):
                    changed = True
            elif pkind == "invalid":
                state["project_rejected"], changed = proj, True
                log(f"{trigger}: PROJECT rejected ({proj}); re-asking with the project list")
            for key, marker, limit in (("now", "NOW:", NOW_MAX), ("point", "POINT:", POINT_MAX)):
                text = parse_now(res.stdout, marker, limit)
                if text and not (key != "now" and (state.get(key) or {}).get("text") == text):
                    state[key], changed = {"text": text, "at": time.time()}, True  # stable POINT/PROJECT keep their time
            status = parse_status(res.stdout)
            if status:
                state["status"], changed = {**status, "at": time.time()}, True
            kind, tasks = parse_map(res.stdout)
            if kind == "map":
                state["map"], changed = {"tasks": tasks, "at": time.time()}, True
                state.pop("map_rejected", None)
            elif kind == "invalid":
                state["map_rejected"], changed = tasks, True
                log(f"{trigger}: MAP rejected ({tasks}); keeping the last valid map")
            if changed:
                att.save(state)
        except Exception as exc:
            log(f"{trigger}: now/point/project/status/map not recorded: {exc}")
        out = normalize_output(drop_now(res.stdout))
        if completion_claim(out, cfg) and not trigger.startswith(DIRECT_TRIGGERS) \
                and scan(att.host, path, att.prefix, att.own_typed())[1] > users_before:
            log(f"completion discarded: the user wrote while the review was running: {out.strip()[:160]!r}")
            state["judged_turn"] = None
            att.save(state)
            return None
        return out

    def alert_undelivered(error: str) -> None:
        """A message that can't reach the chat is a failure the user must see, not a silent out.log line."""
        cmd = (cfg.get("notify") or {}).get("cmd") or settings.get("notify")
        cmd = [cmd] if isinstance(cmd, str) else cmd
        if not cmd or time.time() - float(state.get("undelivered_alert_at") or 0) < 3600:
            return
        state["undelivered_alert_at"] = time.time()
        att.save(state)
        name = session_name(att.host, att.session, cwd)
        frozen = codex_looks_frozen(find_transcript(att.host, att.session, cwd))
        if frozen:
            error = f"{frozen}. ({error})"
        try:
            subprocess.run([str(c) for c in cmd] + [f"{name}: {att.slug} can't reach this chat: {error}"[:300]],
                           capture_output=True, timeout=30)
        except Exception as exc:
            log(f"undelivered alert failed: {exc}")

    review_snapshot = None
    reply_inbox_start = None

    def deliver(kind: str, out: str, notice: bool = False, signoff: bool = False,
                sent_effect: Optional[dict] = None) -> bool:
        """Queue one scoped message, then mark sent only after actual transport.

        Unsent advice is reconciled in the next needed review; it is never a
        refusal. While the main session acts, additional messages share a queue.
        """
        if att.slug == "nudge" and out.lstrip().upper().startswith("VERDICT: ON_TRACK"):
            reviewed_ids = {r["id"] for r in ledger.pending()} & last_brief["pending_ids"]
            if reviewed_ids:
                ledger.supersede(reviewed_ids, reason="Current-scope review found no message necessary")
            state.pop("pending_review", None)
            att.save(state)
            return False
        stalled = None
        if att.observe_flag.exists() and att.slug == "nudge" and kind == "NUDGE" and not notice:
            # Watch-only stays silent for routine verdicts but speaks once per 30 min when the chat is stalled.
            now_s = time.time()
            p_stall = find_transcript(att.host, att.session, cwd)
            if now_s - float(state.get("observe_stall_at") or 0) >= STALL_WINDOW_S and p_stall:
                try:
                    stalled = watch_only_stall(att.host, p_stall, now_s)
                except OSError:
                    stalled = None
            if stalled:
                state["observe_stall_at"] = now_s
                att.save(state)
                log(f"watch-only: stalled ({stalled}), delivered")
        if att.observe_flag.exists() and not stalled:
            # Watch-only: the review already updated the card; nothing goes into the chat. Kept as a record only.
            try:
                with att.observed_log.open("a") as fh:
                    fh.write(json.dumps({"at": time.time(), "kind": kind, "text": out[:4000]}, ensure_ascii=False) + "\n")
            except OSError:
                pass
            pending_ids = {r["id"] for r in ledger.pending()} if att.slug == "nudge" else set()
            if pending_ids:
                ledger.supersede(pending_ids, reason="watch-only Nudge: nothing is sent to the chat")
            state.pop("pending_review", None)
            for k, v in (sent_effect or {}).items():
                state[k] = v  # e.g. greeted: the step counts as done, so it is not retried in a loop
            att.save(state)
            log(f"watch-only: {kind} not sent ({len(out)} chars kept in {att.observed_log.name})")
            return False
        if att.slug == "nudge" and review_snapshot and not unsolicited_review_is_current(
                att.host, review_snapshot[0], att.prefix, review_snapshot[1], review_snapshot[2], att.own_typed()):
            log("delivery suppressed: session progressed since unsolicited review")
            return False
        if not authorized_attachment(att, cwd, cfg, state):
            log("delivery suppressed: no current user attachment for this session")
            return False
        p_now = find_transcript(att.host, att.session, cwd)
        row = None
        window = latest_completed_window(att.host, p_now)
        users_now = scan(att.host, p_now, att.prefix, att.own_typed())[1] if p_now else 0
        if att.slug == "nudge" and not notice:
            row = ledger.queue(kind, out, key="outgoing:" + kind)
            if reply_inbox_start is not None:
                current_asks = att.inbox.read_text().splitlines()
                if len(current_asks) > state["inbox_seen"]:
                    ledger.queue("REPLY", "Pending questions from the main session: "
                                 + " / ".join(current_asks[reply_inbox_start:]),
                                 key="ask:" + str(reply_inbox_start))
                    state["inbox_seen"] = reply_inbox_start
                    state["pending_review"] = True
                    att.save(state)
                    log("reply queued: additional questions arrived during review; combine before sending")
                    return False
            explicit_ask = kind == "REPLY" and reply_inbox_start is not None
            # An answer to a question the session asked is never held back for catch-up: it is waiting for it.
            held = not explicit_ask and (att.pause_flag.exists()
                                         or catchup_active(state.get("last_delivery"), window, users_now,
                                                           state.get("user_signal_at", 0)))
            if held:
                state["pending_review"] = True
                if reply_inbox_start is not None:
                    state["inbox_seen"] = reply_inbox_start
                att.save(state)
                log("delivery queued: main session has not finished acting on the previous message")
                return False
            pending = ledger.pending()
            unseen = {r["id"] for r in pending if r["id"] != row["id"]} - last_brief["pending_ids"]
            if unseen:
                # New points arrived during the review. Reconcile them together,
                # rather than sending this reply and then another reminder.
                state["pending_review"] = True
                if reply_inbox_start is not None:
                    state["inbox_seen"] = reply_inbox_start
                att.save(state)
                log("delivery queued: new items need one combined current-scope review")
                return False
            row = ledger.coalesce([r["id"] for r in pending], kind=kind, text=out)
        # Every kind and route carries only the plain message; the ledger of its hash (typed_ledger) is
        # how scan/digest/mission tell it from the user's words now that no `[slug]` heading shows it.
        message = plain_message(out, cfg.get("internal_lines") or []) or out.strip()
        # Only an answer to the chat's own `watcher.py tell nudge` question says it is from Nudge. Pushes are
        # plain words as the user would type them.
        if not notice and att.slug == "nudge" and kind == "REPLY":
            message = mark_nudge(message, att.prefix.strip() or "[nudge]")
        elif att.slug == "nudge":  # a push carries no wiki references (clutter in plain words); answers keep them (R09)
            message = "\n".join(l for l in message.splitlines() if not l.strip().startswith("REFS:")).strip() or message
        full = message
        direct_route = att.host == "codex" or bool(cfg.get("claude_direct", True))
        if not notice and not signoff and kind in ("NUDGE", "REPLY") and direct_route and recent_duplicate(state, message, time.time()):
            log("skipped duplicate: identical text was typed into this session within the last 60 min")
            if row:
                try:
                    ledger.supersede({row["id"]}, reason="duplicate of a message typed within 60 min")
                except Exception as exc:  # the log line above is the record; never fail the loop on bookkeeping
                    log(f"duplicate not superseded in ledger: {exc}")
            state.pop("pending_review", None)
            att.save(state)
            return False
        typed_ledger.record(att.typed_log, message)  # before sending: a fast receipt is already ours

        def defer_for_typing(exc: Exception) -> bool:
            if row and att.host == "claude":
                # text just sitting in the box must not strand Nudge's message. Keep the written
                # message so the wait below can lift an idle draft, send this and put the draft back, with no new review.
                handover.write_json(att.held_message, {
                    "message": message, "row": row["id"], "kind": kind, "at": time.time(), "window": window["id"],
                    "users": users_now, "inbox_seen": state.get("inbox_seen", 0),
                    "judged_turn": state.get("judged_turn")})
            state["orca_draft_waiting"] = True
            state["judged_turn"] = None
            state["pending_review"] = bool(row)
            if reply_inbox_start is not None:
                state["inbox_seen"] = reply_inbox_start
            att.save(state)
            log(f"delivery deferred for user typing: {exc}")
            return False

        def unconfirmed(exc: Exception) -> bool:
            if not row:  # Nudge's ledger is the queue; a failed push is not sent.
                with att.out_log.open("a") as fh:
                    fh.write(message + "\n\n")
            if row:
                ledger.mark_unconfirmed(row["id"], reason=str(exc))
                state["unconfirmed_delivery"] = {"at": time.time(), "window": window["id"], "users": users_now}
            state.pop("pending_review", None)
            att.save(state)
            alert_undelivered(str(exc))
            return False

        transport = None
        typed = False
        if att.host == "codex":
            try:
                transport = codex_deliver(att.session, cwd, message)
                typed = "Orca" in transport
                log(f"pushed to codex ({transport})")
            except OrcaDraftBusy as exc:
                return defer_for_typing(exc)
            except Exception as exc:
                log(f"codex push failed: {exc}")
                return unconfirmed(exc)
        elif cfg.get("claude_direct", True):
            # Claude like Codex: type into the session's proven Orca pane first. The relay is the fallback
            # only when no pane is proven or nothing was typed yet; an ambiguous send is never resent.
            if cfg.get("typed_delivery", True):
                try:
                    transport = claude_orca_push(att.session, cwd, message)
                    typed = bool(transport)
                except OrcaDraftBusy as exc:
                    return defer_for_typing(exc)
                except OrcaAmbiguous as exc:
                    log(f"typed delivery unconfirmed, not resending by another route: {exc}")
                    return unconfirmed(exc)
                except Exception as exc:
                    log(f"typed delivery failed before any input; falling back to the relay: {exc}")
                    transport = None
            if transport:
                log(f"typed into claude session ({transport})")
            else:
                try:
                    r = ensure_relay()
                    if r and r.alive() and relay_box["peer"].get("name"):
                        transport = "relay: " + r.send(relay_box['peer']['name'], message)
                    else:
                        transport = "direct: " + claude_peer_send(att.session, message)
                    log(f"messaged claude session ({transport})")
                except Exception as exc:
                    log(f"direct claude message failed, waiting for listener: {exc}")
        if transport is None:
            if row:
                # Queue exactly once. listen() records sent_at only when it emits
                # this ID; merely appending out.log does not prove delivery.
                ledger.prepare_listener(row["id"], message, window=window["id"], users=users_now)
                if state.get("listener_pending_id") != row["id"]:
                    with att.out_log.open("a") as fh:
                        fh.write(f"[[one-chat-kit-delivery:{row['id']}]]\n\n")
                state["listener_pending_id"] = row["id"]
                state["pending_review"] = False
                if sent_effect:
                    state.setdefault("pending_delivery_effects", {})[row["id"]] = sent_effect
                att.save(state)
                return False
            with att.out_log.open("a") as fh:
                fh.write(message + "\n\n")
            transport = "legacy listen fallback"
        if not notice and transport and transport != "legacy listen fallback":
            remember_typed(state, message, time.time())
        if row:
            ledger.mark_sent(row["id"], transport=transport)
            if typed:  # the user event in the transcript proves it entered the chat; no ack needed
                ledger.acknowledge(row["id"])
        if not notice:
            state["last_delivery"] = {"text": full, "at": time.time(), "window": window["id"],
                                      "users": users_now, "request_id": row["id"] if row else None,
                                      "event_count": len(list(iter_events(att.host, p_now))) if p_now else 0}
            state["deliveries"] = ([*(state.get("deliveries") or []), {"at": state["last_delivery"]["at"], "text": full}])[-4:]
            mark_greeted_after_delivery(att.slug, state, state["last_delivery"]["at"])
            state.pop("pending_review", None)
            state.pop("listener_pending_id", None)
            att.save(state)
        try:
            with att.sent_log.open("a") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {kind} via {transport}\n{full}\n\n")
        except OSError as exc:
            log(f"sent.log write failed: {exc}")
        return True

    def detach(reason: str, notify: bool = True) -> int:
        """End this attachment for good: record why, tell the session once (direct or via out.log for a
        listener, which ends on it and does NOT restart), exit. notify=False when nobody is there to tell."""
        state["detached_reason"], state["detached_at"] = reason, time.time()
        att.save(state)
        if notify:
            deliver("DETACHED", f"{reason}. Nudge has stopped watching this chat.", notice=True)
        log(f"detached: {reason}")
        return 0

    idle_draft = {"text": None, "since": 0.0}

    def deliver_over_idle_draft(terminal: str) -> None:
        """text just sitting in the box is lifted, the message sent, the text put back. Typing is left alone."""
        text = _orca_composer_text(terminal)
        now = time.time()
        if not text or text != idle_draft["text"]:
            idle_draft.update(text=text, since=now)
            return
        if now - idle_draft["since"] < ORCA_DRAFT_IDLE_S or not att.held_message.exists():
            return
        try:
            held = json.loads(att.held_message.read_text())
            transport = _orca_push(att.host, att.session, cwd, held["message"], swap_draft=text)
        except OrcaDraftBusy as exc:
            log(f"idle draft left alone: {exc}")
        except OrcaAmbiguous as exc:
            log(f"held message unconfirmed, not resending: {exc}")
            if held.get("row"):
                ledger.mark_unconfirmed(held["row"], reason=str(exc))
            att.held_message.unlink(missing_ok=True)
            state.pop("orca_draft_waiting", None)
            state.pop("pending_review", None)
            att.save(state)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            log(f"held message not sent over the idle draft, will try again: {exc}")
        else:
            if transport:
                _settle_held_message(att, state, ledger, log, held, transport)
        idle_draft.update(text=None, since=0.0)

    notify_cfg = cfg.get("notify") or {}

    def record_waiting(out: str) -> None:
        kind, what = parse_waiting(out, cfg.get("waiting_line") or "WAITING:")
        prev = state.get("waiting") or {}
        if not kind:
            state.pop("waiting", None)
        elif prev.get("kind") != kind or not same_wait(prev.get("what", ""), what,
                                                         float(notify_cfg.get("same_overlap", 0.5))):
            state["waiting"] = {"kind": kind, "what": what, "since": time.time(), "notified": False}
        else:  # same wait, reworded: keep its clock and notified flag, refresh the wording
            prev["what"] = what
        att.save(state)

    def maybe_notify() -> None:
        w = state.get("waiting") or {}
        if not notify_cfg.get("cmd") or not w or w.get("notified"):
            return
        if w.get("kind") not in (notify_cfg.get("kinds") or ["user"]):
            return
        if time.time() - w["since"] < float(notify_cfg.get("after_minutes", 10)) * 60:
            return
        gap = float(notify_cfg.get("min_interval_minutes", 60)) * 60
        if time.time() - float(state.get("last_notified_at") or 0) < gap:
            return  # at most one push per interval per attachment; a still-open wait goes out later
        name = session_name(att.host, att.session, cwd)
        title = f"{name}: waiting on you"
        ask = clean_ask(w["what"])
        cmd = [str(c) for c in notify_cfg["cmd"]] + [ask[:300], "--title", title[:120]]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            log(f"notified: {title} | {ask[:80]}")
        except Exception as exc:
            log(f"notify failed: {exc}")
        w["notified"] = True
        state["last_notified_at"] = time.time()
        att.save(state)

    def enforce_learning(out: str, path: Path) -> str:
        """Prompt rules alone don't make a persona learn live: when a review was made from nothing, or
        accepted a push-back without storing it, run it once more with an explicit instruction."""
        if not cfg.get("enforce_learning") or not out.strip():
            return out
        head = out.lstrip().splitlines()[0].strip().upper()
        brief_text = last_brief["text"]
        extra = ""
        if any(head.startswith(m.upper()) for m in cfg.get("enforce_on") or []) and needs_wiki_enforcement(out):
            extra = ENFORCE_WIKI
        elif LAST_MESSAGE_MARK in brief_text and wiki_wrote_none(out):
            accepted = [*(cfg.get("silent_when") or []), *(cfg.get("detach_when") or [])]
            since = brief_text.split("=== WHAT THE AGENT (AND USER) DID OR SAID SINCE ===", 1)[-1].split("=== END ===", 1)[0]
            spoke = "[AGENT]" in since or "[USER]" in since
            seen = (state.get("last_delivery") or {}).get("at")
            if (any(head.startswith(a.upper()) for a in accepted) and spoke
                    and state.get("pushback_enforced_for") != seen):
                state["pushback_enforced_for"] = seen  # once per message of ours, not every later review
                att.save(state)
                extra = ENFORCE_PUSHBACK
        if not extra:
            return out
        log(f"enforce_learning: re-running ({extra.split(':', 1)[1].strip()[:50]})")
        again = run_persona("ENFORCED", path, brief_text=brief_text + "\n\n" + extra.format(slug=att.slug) + "\n")
        return again if again and again.strip() else out

    def own_words(kind: str, situation: str, path: Path) -> bool:
        """no 定型文 like "read the practices". The persona says it about this chat's work, or nothing goes out."""
        again = run_persona("ENFORCED", path, brief_text=last_brief["text"] + "\n\nENFORCEMENT: " + situation + " Tell the main "
                            "agent what to do next about it, in your own words and specific to its current work. Do not send a "
                            "generic reminder and do not say the work is finished.\n")
        if not again or not again.strip() or completion_claim(again, cfg) or again.lstrip().upper().startswith("VERDICT: ON_TRACK"):
            log(f"no message: persona gave nothing usable for: {situation[:80]}")
            return False
        return deliver(kind, again)

    def handle_completion(out: str, path: Path, trigger: str) -> str:
        """The completion gate, plus: a direct trigger whose answer the gate held still gets an answer."""
        result = completion_gate(out, path, trigger)
        if result != "quiet":
            return result
        log(f"{trigger}: sign-off held quietly: {out.strip()[:160]!r}")
        if trigger.startswith(DIRECT_TRIGGERS):
            said = "\n".join(b for b in (extract_block(out, k) for k in ("TO THE AGENT:", "NEXT:")) if b.strip())
            said = said.strip() or strip_internal(out, cfg.get("internal_lines") or ["LOOKUP:", "EVIDENCE:", "WIKI:"]).strip()
            note = "VERDICT: BRIEF\nTO THE AGENT: Not a sign-off yet. " + said
            delivered = deliver("REPLY" if trigger == "ASK" else "BRIEF", note)
            if delivered and trigger == "ATTACH_BRIEF":
                state["greeted"] = True
                att.save(state)
            log(f"{trigger}: held sign-off answered in the chat" if delivered else f"{trigger}: held sign-off NOT delivered")
        return "held"

    def completion_gate(out: str, path: Path, trigger: str) -> str:
        """Every review route, including tell/brief/reattach, uses the same completion gate.

        Return held/done when consumed, empty when ordinary advice should be delivered.
        A second ASK on the same turn cannot stand in for the agent doing the check.
        """
        if not completion_claim(out, cfg):
            if out.lstrip().upper().startswith("VERDICT: NUDGE"):
                state.pop("done_check_asked", None)
                state.pop("done_check_turn", None)
                att.save(state)
            return ""
        head = out.lstrip().splitlines()[0].strip().upper()
        read, version, _ = handover_status(path) if cfg.get("require_handover") else (True, None, "")
        if not read:
            # DONE waits for the read, but the reminder goes once per page version, and never while the page is
            # unprepared: reading it then only errors.
            try:
                prepared = json.loads(handover.paths(agent_dir, att.host, att.session)[1].read_text()).get("ready", False)
            except (OSError, ValueError):
                prepared = False
            if not prepared:
                log(f"{trigger}: completion held, the briefing is not prepared yet (no read request)")
                return "quiet"
            if state.get("completion_read_notice") == version:
                log(f"{trigger}: completion held, read reminder already sent for this page")
                return "quiet"
            state["completion_read_notice"] = version  # once per page, whether or not the persona had something to say
            att.save(state)
            said = own_words("NUDGE", f"you were about to sign off, but the main agent has not read the practices for this work "
                             f"(watcher.py handover {att.slug}), so the sign-off has to wait. Name the practices that matter to its "
                             "work right now.", path)
            return "held" if said else "quiet"  # nothing went out, so a direct question still needs its answer
        if unread_user_signals(att, state):
            log(f"{trigger}: completion held back, a message from the user is waiting")
            return "quiet"
        if cfg.get("mission_check"):
            issues, block = mission_review(path)
            if issues:
                state.pop("done_check_asked", None)
                state.pop("done_check_turn", None)
                att.save(state)
                deliver("NUDGE", "VERDICT: NUDGE\nTO THE AGENT: The full request is not verified yet. "
                        "Finish and check each open PM item, preserving completed behavior.\nNEXT:\n"
                        + "\n".join("- " + issue for issue in issues)
                        + "\nRead the latest review brief for the mission key and request archive.")
                log(f"{trigger}: completion held by per-item mission audit")
                return "held"
        current_turn = scan(att.host, path, att.prefix, att.own_typed())[0]
        if cfg.get("done_check"):
            # Upgrading a running watcher must issue a new challenge if the old
            # completion check predates mission audit receipts.
            if cfg.get("mission_check") and not state.get("done_check_token"):
                state.pop("done_check_asked", None)
            if not state.get("done_check_asked"):
                check = extract_block(out, "CHECK:")
                if not check:
                    again = run_persona("ENFORCED", path, brief_text=last_brief["text"] + "\n\n" + ENFORCE_CHECK + "\n")
                    # A fuller review may discover an actual defect. Preserve that correction.
                    if again and again.lstrip().upper().startswith("VERDICT: NUDGE") and not completion_claim(again, cfg):
                        deliver("NUDGE", again)
                        return "held"
                    check = extract_block(again or "", "CHECK:")
                if not check:
                    check = DONE_CHECK_FALLBACK
                if unread_user_signals(att, state):
                    return "held"
                if cfg.get("mission_check"):
                    token = uuid.uuid4().hex
                    root, _ = mission.board_location(cwd)
                    archive = att.dir / f"{att.host}-{att.session}.requests.json"
                    command = shlex.join([*WATCHER_CMD, "pm", "audit", f"{att.host}-{att.session}", str(archive), "--check", token])
                    check += f"\nAfter checking every criterion, record this final audit from {root}:\n{command}"
                    state["done_check_token"] = token
                if deliver("🔎 BEFORE NUDGE SIGNS OFF", check, signoff=True,
                           sent_effect={"done_check_asked": True, "done_check_turn": current_turn}):
                    state["done_check_asked"] = True
                    state["done_check_turn"] = current_turn
                    att.save(state)
                log(f"{trigger}: completion claimed, asking the session to prove it works first")
                return "held"
            if current_turn is None or current_turn == state.get("done_check_turn"):
                log(f"{trigger}: completion held until a new finished turn answers the check")
                return "quiet"
        if cfg.get("mission_check") and cfg.get("done_check"):
            _, board = mission.board_location(cwd)
            archive = att.dir / f"{att.host}-{att.session}.requests.json"
            if not mission.confirmed_audit(board, f"{att.host}-{att.session}", archive.read_text(), state.get("done_check_token")):
                own_words("NUDGE", "the final item-by-item audit is still unanswered: the main agent has not run the exact "
                          "pm audit --check command from your sign-off question.", path)
                return "held"
        # Failed delivery must not silently detach the watcher.
        if not deliver("✅ CONFIRMED DONE", out + "\n\n" + str(cfg.get("done_signoff") or
                       "Nudge agrees the work is finished, so Nudge has stopped watching this chat."), signoff=True,
                       sent_effect={"confirmed_done": head}):
            return "held"
        if cfg.get("mission_check"):
            root, board = mission.board_location(cwd)
            archive = att.dir / f"{att.host}-{att.session}.requests.json"
            try:
                mission.record_final_done(root, board, f"{att.host}-{att.session}", archive,
                                          state.get("done_check_token") if cfg.get("done_check") else None)
            except (OSError, ValueError, KeyError) as exc:
                log(f"final DONE not saved; keeping PM tasks visible: {exc}")
                own_words("NUDGE", "the checklist changed during sign-off, so the final DONE was not saved. Completed rows "
                          "must stay and the current mission needs rechecking before cleanup.", path)
                return "held"
        state["detached_reason"], state["detached_at"] = "the work is done (" + head[:60] + ")", time.time()
        state["consent_revoked_at"] = time.time()
        att.save(state)
        log(f"detached: {state['detached_reason']}")
        return "done"

    manifest_wiki = cfg.get("_wiki_spec") or {}
    idle_s = float(cfg.get("idle_hours") or 3) * 3600
    last_alive_check = 0.0
    map_check = {"at": 0.0}

    def refresh_map_midturn(path: Path) -> None:
        """One map-only persona call when the session committed or a task finished (never blocks a review)."""
        flag = map_refresh_flag(att)
        why = map_refresh_due(state, git_head(cwd), flag.exists(), time.time())
        if not why or not review_budget(state, cfg, time.time()):
            return
        progress = review_key(review_progress(att.host, path, att.prefix, att.own_typed()))
        if state.get("reviewed_map_progress") == progress:
            return
        state["reviewed_map_progress"] = progress
        head = git_head(cwd)
        state["map_refresh_at"] = time.time()
        att.save(state)
        try:
            brief_text = (
                f"MAP REFRESH ({why}; read-only: nothing you write reaches the session)\n"
                f"user focus: {state.get('focus') or '<none>'}\n" + MAP_REQUEST
                + map_block(state.get("map"), state.get("map_rejected") or "", att.state_path)
                + "\nOutput ONLY the MAP block (or `MAP: same`), nothing else.\n\n"
                "=== LIVE SESSION DIGEST (oldest -> newest) ===\n" + digest(att.host, path, own_prefix=att.prefix, own=att.own_typed())
                + "\n=== END DIGEST ===\n")
            brief = att.dir / f"{att.host}-{att.session}.brief.md"
            out = run_persona("MAP_REFRESH", path, brief_text=brief_text,
                              request_prompt=f"MAP REFRESH. Read {brief} in full (cat it). Output only the MAP block it asks for.")
            if out is None:
                return
            kind, tasks = parse_map(out)
            if kind == "map":
                state["map"] = {"tasks": tasks, "at": time.time()}
                state.pop("map_rejected", None)
            elif kind == "invalid":
                state["map_rejected"] = tasks
            state["map_head"] = head or state.get("map_head")
            flag.unlink(missing_ok=True)
            att.save(state)
            log(f"map refreshed mid-turn ({why}): {kind or 'no MAP'}")
        except Exception as exc:  # never let the map refresh disturb the watcher
            log(f"map refresh failed ({why}): {exc}")
    was_paused = False
    review_limit_reported = False
    transcript_box: dict = {"path": first, "at": time.time()}
    screen_box: dict = {"at": 0.0, "key": None, "text": None}

    def orca_screen(path: Path) -> Optional[str]:
        """exact_orca_screen (an `orca` subprocess or two) at most once a minute while the transcript
        is unchanged. Not skipped: a capacity stop shows on screen exactly when the file goes quiet."""
        key = transcript_cache.file_key(path)
        if key != screen_box["key"] or time.time() - screen_box["at"] >= SCREEN_REFRESH_S:
            screen_box.update(at=time.time(), key=key, text=exact_orca_screen(att.host, att.session))
        return screen_box["text"]

    ensure_relay(force=True)
    while True:
        review_snapshot = None
        reply_inbox_start = None
        time.sleep(POLL_S)
        # Re-glob every Claude profile's projects/ only when the file vanished or once a minute (a
        # compaction or resumed chat can start a newer transcript); not on every 4 s pass.
        path = transcript_box["path"]
        if not path or time.time() - transcript_box["at"] >= TRANSCRIPT_RESOLVE_S or not path.exists():
            path = find_transcript(att.host, att.session, cwd)
            transcript_box.update(path=path, at=time.time())
        if not authorized_attachment(att, cwd, cfg, state, path):
            return detach("user attachment absent or revoked", notify=False)
        ensure_relay()
        relay_inbound()
        if not path:
            if time.time() - state["attached_at"] > 600:
                return detach("no transcript for this session after 10 min", notify=False)
            continue
        quiet = time.time() - path.stat().st_mtime
        if quiet > min(idle_s, IDLE_EXIT_S):
            return detach(f"session idle for {quiet / 3600:.1f} h")
        if att.host == "claude" and time.time() - last_alive_check > 30:
            last_alive_check = time.time()
            if claude_session_alive(att.session) is False:
                return detach("the Claude session has ended", notify=False)
        last_end, users = scan(att.host, path, att.prefix, att.own_typed())
        if users > state.get("users_seen", -1):
            state.update(users_seen=users, unanswered=0, idle_deliveries=0, parked=False, recent=[])
            state.pop("waiting", None)
            att.save(state)
        observing = att.observe_flag.exists()
        if observing and not state.get("greeted"):
            state.update(greeted=True, greeted_by_observe=True)  # watch-only says nothing, not even hello
            att.save(state)
        elif not observing and state.pop("greeted_by_observe", None):
            state.pop("greeted", None)  # switched to full Nudge: it introduces itself now
            state.update(greet_attempts=0, greet_notice_sent=False, greeting_failed=False)
            att.save(state)
            log("mode: full Nudge (was watch-only); briefing the chat")
        if att.slug == "nudge" and not att.pause_flag.exists() and time.time() - map_check["at"] >= 30:
            map_check["at"] = time.time()
            refresh_map_midturn(path)
        if att.pause_flag.exists():
            if not was_paused:
                was_paused = True
                log("paused by the user: reviews, greeting and notifications off until play")
            if att.inbox.exists() and len(att.inbox.read_text().splitlines()) > state["inbox_seen"]:
                pass  # an explicit ask from the agent is still answered below
            else:
                continue
        elif was_paused:
            # Play: start fresh from where the session is now, judging the current turn once.
            was_paused = False
            state.update(judged_turn=None, judged_stall=None, followups_done=0, unanswered=0, idle_deliveries=0,
                         parked=False, recent=[], tools_at_delivery=None)
            att.save(state)
            log("play: resumed by the user")

        if att.user_inbox.exists():
            sigs = att.user_inbox.read_text().splitlines()
            for line in sigs[state.get("user_inbox_seen", 0):]:
                try:
                    sig = json.loads(line)
                except ValueError:
                    continue
                state["user_signal_at"] = max(state.get("user_signal_at", 0), float(sig.get("at") or 0))
                if sig.get("kind") == "message":
                    state["user_message"] = sig.get("text") or ""
                    state["focus"] = sig.get("text") or state.get("focus")
                else:
                    state["reattach_count"] = state.get("reattach_count", 0) + 1
                    state["reattach_pending"] = sig.get("when") or "still watching it"
            if len(sigs) != state.get("user_inbox_seen", 0):
                state["user_inbox_seen"] = len(sigs)
                att.save(state)

        # A held keyboard send must not paste repeatedly or trigger fresh model reviews.
        # Once the human clears/submits their draft, review the current request again.
        if state.get("orca_draft_waiting") and observing and not att.held_message.exists():
            state.pop("orca_draft_waiting", None)  # watch-only: no delivery is due, so the composer is not polled
            att.save(state)
        if state.get("orca_draft_waiting"):
            terminal = _orca_delivery_terminal(att.session, cwd)
            if terminal:
                if not _orca_target_verified(terminal, att.session, cwd):
                    continue
                if not _orca_composer_matches(terminal):
                    deliver_over_idle_draft(terminal)
                    continue
            att.held_message.unlink(missing_ok=True)  # box is clear: the review below replaces it
            state.pop("orca_draft_waiting", None)
            state["greeting_failed"] = False
            state["judged_turn"] = None
            att.save(state)
            log("Orca composer clear; re-reviewing current session before delivery")

        # Capacity recovery is a control-plane continuation of the same task,
        # not another piece of advice. It can run before the catch-up gate only
        # with first-party stopped evidence and no active native/tool retry.
        if att.slug == "nudge" and not was_paused and not observing:
            from .model_recovery import recovery_signal, recovery_due, record_attempt
            screen = orca_screen(path) if quiet >= POLL_S else None
            signal = recovery_signal(att.host, path, screen_text=screen, own=att.own_typed())
            previous_attempt = state.get("model_recovery") or {}
            ended = latest_completed_window(att.host, path)
            if (signal and signal.get("source") == "screen" and signal.get("stopped")
                    and ended["ended_at"] > previous_attempt.get("last_attempt", float("inf"))):
                signal["confirmed_stopped"] = True
            due = recovery_due(state, signal, time.time())
            att.save(state)
            if due and signal and signal.get("stopped"):
                # Plain like every message. The leading `(retry <id>)` is the one marker
                # kept: model_recovery matches it on screen to prove that this retry itself failed.
                continuation = ("Continue the same authorized unfinished task after the transient "
                                "model-capacity failure. Keep the current scope and model; "
                                "do not repeat completed actions or replay tool calls.")
                request = ledger.queue("RECOVERY", continuation,
                                       key="recovery:" + signal["episode"] + ":" + str(signal.get("error_key")))
                continuation = f"(retry {request['id']}) " + continuation
                ledger.queue("RECOVERY", continuation,
                             key="recovery:" + signal["episode"] + ":" + str(signal.get("error_key")))
                typed_ledger.record(att.typed_log, continuation)
                try:
                    if att.host == "codex":
                        how = codex_deliver(att.session, cwd, continuation)
                    else:
                        how = None
                        if cfg.get("typed_delivery", True):
                            try:
                                how = claude_orca_push(att.session, cwd, continuation)
                            except (OrcaDraftBusy, OrcaAmbiguous):
                                raise
                            except Exception as exc:  # nothing typed yet: the relay may still carry it
                                log(f"capacity recovery not typed ({exc}); trying the relay")
                        relay = relay_box.get("relay")
                        if how:
                            pass
                        elif relay and relay.alive() and relay_box["peer"].get("name"):
                            how = "relay: " + relay.send(relay_box["peer"]["name"], continuation)
                        else:
                            how = "direct: " + claude_peer_send(att.session, continuation)
                except OrcaDraftBusy as exc:
                    state["orca_draft_waiting"] = True
                    log(f"capacity recovery deferred for user typing: {exc}")
                except Exception as exc:
                    # An input/receipt failure may still have accepted the prompt.
                    # Hold until fresh failure evidence; never blindly repeat it.
                    ledger.mark_unconfirmed(request["id"], reason=str(exc))
                    record_attempt(state, signal, time.time(), accepted=True, recovery_id=request["id"])
                    log("capacity recovery dispatch unconfirmed; awaiting fresh failure or progress")
                else:
                    ledger.mark_sent(request["id"], transport=how)
                    record_attempt(state, signal, time.time(), accepted=True, recovery_id=request["id"])
                    log("capacity recovery continuation confirmed; same task/model, no tool replay")
                att.save(state)
                continue


        retry = state.get("persona_retry") if att.slug == "nudge" else None
        if retry and not was_paused:
            if time.time() < retry["next_at"]:
                continue
            # Restore the consumed trigger below, with current transcript context.

        # Hook-ignore/recovery detection may queue current intents above this gate;
        # it must not emit a second advice message while the session catches up.
        if att.slug == "nudge":
            fresh = att.load()  # listen() may have confirmed an out.log delivery.
            if (fresh.get("last_delivery") or {}).get("at", 0) > (state.get("last_delivery") or {}).get("at", 0):
                state["last_delivery"] = fresh["last_delivery"]
                mark_greeted_after_delivery(att.slug, state, fresh["last_delivery"]["at"])
                state.pop("listener_pending_id", None)
                state.pop("pending_review", None)
            if "listen_pos" in fresh:
                state["listen_pos"] = fresh["listen_pos"]
            confirmed_rows = {row["id"]: row for row in ledger.snapshot()["items"]}
            for request_id, effect in list(state.get("pending_delivery_effects", {}).items()):
                row = confirmed_rows.get(request_id)
                if not row or row["state"] not in ("sent", "acknowledged"):
                    continue
                state["pending_delivery_effects"].pop(request_id, None)
                if effect.get("confirmed_done"):
                    if cfg.get("mission_check"):
                        root, board = mission.board_location(cwd)
                        archive = att.dir / f"{att.host}-{att.session}.requests.json"
                        try:
                            mission.record_final_done(root, board, f"{att.host}-{att.session}", archive,
                                                      state.get("done_check_token") if cfg.get("done_check") else None)
                        except (OSError, ValueError, KeyError) as exc:
                            log(f"listener final DONE not saved: {exc}")
                            state["pending_review"] = True
                            att.save(state)
                            continue
                    state.update(detached_reason="the work is done (" + effect["confirmed_done"] + ")",
                                 detached_at=time.time(), consent_revoked_at=time.time())
                    att.save(state)
                    log("listener emitted final confirmation; detached once")
                    return 0
                state.update({key: value for key, value in effect.items() if key in
                              ("done_check_asked", "done_check_turn", "handover_notice", "handover_guidance", "greeted")})
                att.save(state)
            inbox_lines = att.inbox.read_text().splitlines()
            asked = len(inbox_lines) > state["inbox_seen"]
            if asked:
                ledger.queue("REPLY", "Pending questions from the main session: "
                             + " / ".join(inbox_lines[state["inbox_seen"]:]),
                             key="ask:" + str(state["inbox_seen"]))
                state["pending_review"] = True
            current_window = latest_completed_window(att.host, path)
            # Catch-up keeps unprompted advice from piling on a working chat. It must not silence an answer: a question
            # asked mid-turn sat unanswered until the turn ended.
            if not asked and (catchup_active(state.get("last_delivery"), current_window, users,
                                             state.get("user_signal_at", 0))
                              or catchup_active(state.get("unconfirmed_delivery"), current_window, users,
                                                state.get("user_signal_at", 0))):
                if state.get("catchup_window_logged") != current_window["id"]:
                    log("catch-up: additional points stay queued until the main session completes a turn or the user redirects")
                    state["catchup_window_logged"] = current_window["id"]
                att.save(state)
                continue
            if state.get("listener_pending_id") and not state.get("pending_review"):
                continue  # Already queued for listen; not sent, read or ignored.
        if not was_paused:
            maybe_notify()
        if att.slug == "nudge" and not review_budget(state, cfg, time.time()):
            if not review_limit_reported:
                log(f"review limit reached ({cfg['max_per_hour']} attempts in one hour)")
                review_limit_reported = True
            continue
        review_limit_reported = False

        # Deliver the actual page immediately, without waiting for optional background context.
        # Explicit asks still work while unread so the officer can fill gaps or fix the handover.
        prepare_version = None
        if cfg.get("require_handover") and not was_paused:
            read, version, _ = handover_status(path)
            if not read:
                page, manifest, _ = handover.paths(agent_dir, att.host, att.session)
                try:
                    prepared = json.loads(manifest.read_text()).get("ready", False)
                except (OSError, ValueError):
                    prepared = False
                # A reply to our notice is not new material. Key notices and repair
                # attempts to the page, never last_end (which the notice itself advances).
                # Accept the previous [version, turn] format across watcher upgrades.
                noticed = state.get("handover_notice")
                if isinstance(noticed, list):
                    noticed = noticed[0] if noticed else None
                attempted = state.get("handover_prepare_attempt")
                if isinstance(attempted, list):
                    attempted = attempted[0] if attempted else None
                if (att.slug == "nudge" and prepared and noticed != version and not practice_notice_due(last_end, quiet, stall_s)
                        and state.get("handover_deferred") != version):
                    state["handover_deferred"] = version
                    att.save(state)
                    log("practice notice deferred: main agent is still working")
                if att.slug != "nudge" and prepared and noticed != version:
                    # Generic personas retain their explicit upfront read notice;
                    # semantic notice summarization and quiet-work gating belong
                    # specifically to Nudge, not every attachable persona.
                    message = (f"VERDICT: BRIEF\nTO THE AGENT: Before implementation, read the session wiki "
                               f"with watcher.py handover {att.slug}; read every indicated --part. "
                               "Match each planned activity to its practices and sources; ask Nudge to fill gaps.")
                    if noticed:
                        message = (f"VERDICT: BRIEF\nTO THE AGENT: The relevant practices changed. "
                                   f"Read the updated parts with watcher.py handover {att.slug} before the affected work.")
                    if deliver("PRACTICES UPDATED" if noticed else "BRIEF", message, signoff=bool(noticed)):
                        state["handover_notice"] = version
                        att.save(state)
                pending_for_reply = len(att.inbox.read_text().splitlines()) > state["inbox_seen"] or bool(ledger.pending())
                if ((not retry or retry["trigger"].startswith("PRACTICE_NOTICE:")) and att.slug == "nudge" and prepared and noticed != version and not pending_for_reply
                        and practice_notice_due(last_end, quiet, stall_s)):
                    # Queue changes during healthy active work; use the latest version at rest.
                    supplement = page.parent / "supplement.md"
                    guidance = supplement.read_text() if supplement.exists() else page.read_text()
                    message = practice_notice(att.slug, guidance, state.get("handover_guidance", ""))
                    if not message:
                        state["handover_notice"] = version
                        att.save(state)
                    elif (notice_key := sha256(message.encode()).hexdigest()) != state.get("reviewed_guidance"):
                        state["reviewed_guidance"] = notice_key
                        att.save(state)
                        review_snapshot = (path, last_end, review_progress(att.host, path, att.prefix, att.own_typed()))
                        summary = run_persona(
                            "PRACTICE_NOTICE: Read ONLY the actual new guidance below. If this is only a "
                            "timestamp, re-attach or no-change review, or it does not change what the agent should do "
                            "next, return VERDICT: ON_TRACK and nothing else. Otherwise write ONE or TWO short plain "
                            "sentences as the user would say them: what to do differently right now. No labels, no "
                            "commands to read anything, no words like handover, practices, sources or wiki. Under 400 "
                            "characters.\n" + message, path)
                        if summary and summary.strip().upper() == "VERDICT: ON_TRACK":
                            state["handover_notice"] = version
                            state["handover_guidance"] = guidance
                            att.save(state)
                        elif valid_practice_summary(summary) and deliver(
                                "PRACTICES UPDATED" if noticed else "BRIEF",
                                summary.strip(),
                                signoff=bool(noticed), sent_effect={"handover_notice": version,
                                    "handover_guidance": guidance, "greeted": True}):
                            state["handover_notice"] = version
                            state["handover_guidance"] = guidance
                            state["greeted"] = True  # this concrete brief replaces the generic greeting
                            att.save(state)
                        review_snapshot = None
                        continue  # a new notice is the only model work this pass
                # The briefing never holds a review: preparing, unread or stale, turn-end and stall reviews still run
                # (the brief says NOT READ IN FULL and DONE stays blocked) and preparation runs only when no review is
                # due, at most once per HANDOVER_PREPARE_GAP_S.
                attempts = state.get("handover_prepare_count", 1) if attempted == version else 0
                if (not prepared and not retry and attempts < 3
                        and time.time() - state.get("handover_prepare_at", 0) >= HANDOVER_PREPARE_GAP_S):
                    prepare_version = (version, attempts)

        # `/nudge <text>` on a chat it already watches: the user talking to the officer.
        if not retry and state.get("user_message") and not was_paused:
            text = state.pop("user_message")
            state["greeted"] = True
            att.save(state)
            out = run_persona(USER_MESSAGE_TRIGGER.format(slug=att.slug, text=text), path)
            if out and out.strip():
                head = out.lstrip().splitlines()[0].strip().upper()
                completion = handle_completion(out, path, "MESSAGE FROM USER")
                if completion == "done":
                    return 0
                if completion:
                    continue
                log("MESSAGE FROM USER: delivered")
                deliver(head.split(":", 1)[-1].strip() if head.startswith("VERDICT:") else "REPLY", out)
            continue

        # Re-attach while watching (or right after signing off): a push-harder signal from the user
        #. Review now, always delivered; it stands in for the greeting.
        if not retry and state.get("reattach_pending") and not was_paused:
            when = state.pop("reattach_pending")
            state["greeted"] = True
            state.pop("done_check_asked", None)
            att.save(state)
            out = run_persona(REATTACH_TRIGGER.format(slug=att.slug, when=when), path)
            if out and out.strip():
                head = out.lstrip().splitlines()[0].strip().upper()
                completion = handle_completion(out, path, "REATTACHED")
                if completion == "done":
                    return 0
                if completion:
                    continue
                log("REATTACHED: delivered")
                deliver(head.split(":", 1)[-1].strip() if head.startswith("VERDICT:") else "NUDGE", out)
            continue

        # Report actual failed attempts, not time spent politely deferring a greeting
        # while the main agent works. A delivered reply/reset brief already satisfies it.
        if (not retry and cfg.get("greet") and not state.get("greeted") and not was_paused and not state.get("greet_notice_sent")
                and greeting_notice_due(state, time.time(), watch_started)
                and (att.slug != "nudge" or practice_notice_due(last_end, quiet, stall_s))):
            state["greet_notice_sent"] = True
            att.save(state)
            review_snapshot = None
            why = str(state.get("greet_failure") or "its briefing has not been delivered")
            sent = deliver("BRIEF", f"{att.slug} could not brief this chat after {state.get('greet_attempts', 0)} tries ({why}). "
                           "It is still attached.", notice=True)
            state["greeted"] = sent
            att.save(state)
            log("ATTACH_BRIEF: plain notice sent, no briefing after bounded tries" if sent else "ATTACH_BRIEF: plain notice NOT delivered")
            continue
        # Greeting (opt-in): once per attachment, as soon as the context brief is in (or waited long
        # enough), brief the agent up front. Never silent; not counted against the runaway guards.
        if ((not retry or retry["trigger"].startswith("ATTACH_BRIEF")) and cfg.get("greet") and not state.get("greeted") and not state.get("greeting_failed") and not was_paused
                and (att.slug != "nudge" or practice_notice_due(last_end, quiet, stall_s))
                and (context_done.is_set() or time.time() - watch_started > GREET_WAIT_S)):
            review_snapshot = None  # a brief someone is waiting for is not dropped because the chat moved on
            state["greet_attempts"] = state.get("greet_attempts", 0) + 1
            att.save(state)
            out = run_persona(GREET_TRIGGER + (GREET_MESSAGE.format(text=state["focus"], slug=att.slug)
                                               if state.get("focus") else ""), path)
            if out and out.strip():
                completion = handle_completion(out, path, "ATTACH_BRIEF")
                if completion == "done":
                    return 0
                if completion:
                    continue
                delivered = deliver("BRIEF", out, sent_effect={"greeted": True})
                state["greeted"] = delivered
                state["greeting_failed"] = not delivered
                att.save(state)
                log("ATTACH_BRIEF: delivered" if delivered else "ATTACH_BRIEF: delivery failed; greeting pending")
            else:
                state["greet_failure"] = "its review came back empty"
                att.save(state)
                log("ATTACH_BRIEF: persona gave nothing; no greeting")
            continue

        lines = att.inbox.read_text().splitlines()
        if not retry and len(lines) > state["inbox_seen"]:
            reply_inbox_start = state["inbox_seen"]
            asks = lines[state["inbox_seen"]:]
            state["inbox_seen"] = len(lines)
            att.save(state)
            out = run_persona("ASK from the main agent: " + " / ".join(asks), path)
            if out:
                completion = handle_completion(out, path, "ASK")
                if completion == "done":
                    return 0
                if completion:
                    continue
                log("answered tell")
                deliver("REPLY", out)
            continue
        if was_paused:
            continue

        trigger = None
        if retry:
            trigger = retry["trigger"]
        elif state.pop("reset_review_pending", False):
            att.save(state)
            trigger = ("USER_RESET: The user reset this session's supporting officer. Re-read the original mission "
                       "and current transcript, reconcile pending requests, and give one current brief. "
                       "Preserve completed work and learning; do not repeat tools or already delivered advice.")
        elif state.get("pending_review") and ledger.pending():
            state.pop("pending_review", None)
            if att.slug == "nudge":
                queued_key = review_key((review_progress(att.host, path, att.prefix, att.own_typed()),
                                         sorted(row["id"] for row in ledger.pending())))
                if state.get("reviewed_queue") == queued_key:
                    att.save(state)
                    continue
                state["reviewed_queue"] = queued_key
            trigger = "QUEUED_REVIEW (reconcile all queued points against current scope; emit one combined response only if still needed)"
        elif last_end is not None:
            if quiet < SETTLE_S:
                continue
            if last_end == state.get("judged_turn"):
                # Same finished turn, nothing has happened since. If the agent ended it "waiting" for
                # something (another PC, another agent, a build) and never set up a wake-up, nobody
                # would look again: follow up at the configured times.
                checkpoints = [] if att.slug == "nudge" else [float(m) for m in cfg.get("followup_minutes") or []]
                done = state.get("followups_done", 0)
                if done < len(checkpoints) and quiet >= checkpoints[done] * 60:
                    state["followups_done"] = done + 1
                    trigger = (f"FOLLOW-UP ({int(quiet // 60)} min since the agent ended its turn; nothing has happened "
                               f"in the session since and the user hasn't written)")
            else:
                state["judged_turn"], state["followups_done"] = last_end, 0
                trigger = "TURN_END (the main agent just finished a turn)"
        else:
            if att.slug == "nudge" and (not stall_s or quiet < stall_s):
                stall_key = None
            elif att.slug == "nudge":
                stall_key = review_key(review_progress(att.host, path, att.prefix, att.own_typed()))
            else:
                stall_key = int(path.stat().st_mtime)
            if stall_s and quiet >= stall_s and state.get("judged_stall") != stall_key:
                state["judged_stall"] = stall_key
                trigger = f"STALL (silent mid-turn for {int(quiet // 60)} min)"
        if trigger is None:
            if not prepare_version:
                continue
            if att.slug == "nudge":
                progress = review_key(review_progress(att.host, path, att.prefix, att.own_typed()))
                if state.get("reviewed_handover_progress") == progress:
                    continue
                state["reviewed_handover_progress"] = progress
            state["handover_prepare_attempt"], state["handover_prepare_count"] = prepare_version[0], prepare_version[1] + 1
            state["handover_prepare_at"] = time.time()
            trigger = HANDOVER_PREPARE_TRIGGER

        # Runaway guard: did the last delivery produce any work at all?
        tools = tool_count(att.host, path)
        if att.slug != "nudge" and state.get("tools_at_delivery") is not None:
            state["idle_deliveries"] = state.get("idle_deliveries", 0) + 1 if tools <= state["tools_at_delivery"] else 0
            state["tools_at_delivery"] = None
        att.save(state)
        if state.get("parked"):
            log(f"{trigger}: parked until the user writes again")
            continue
        cap = int(cfg["max_unanswered"] or 0)  # 0 = never go quiet on ignored nudges
        if cap and state.get("unanswered", 0) >= cap:
            log(f"{trigger}: quiet, {cfg['max_unanswered']} deliveries without a user reply")
            continue
        recent = [t for t in state.get("recent", []) if time.time() - t < 3600]
        park = None
        if state.get("idle_deliveries", 0) >= int(cfg.get("park_after_idle") or 0) > 0:
            park = f"{state['idle_deliveries']} nudges in a row produced no work"
        elif att.slug != "nudge" and len(recent) >= int(cfg.get("max_per_hour") or 0) > 0:
            park = f"{len(recent)} nudges in the last hour without a word from me"
        if park:
            state["parked"] = True
            att.save(state)
            deliver("PARKED", f"{park}. Nudge will stay quiet until I write again.", notice=True)
            log(f"parked: {park}")
            continue

        if state.get("done_check_asked") and trigger.startswith("TURN_END"):
            trigger = ("DONE_CHECK_REPLY (you were about to call the mission DONE and first asked the agent whether it "
                       "really tested it and it actually works; this turn is its answer)")
        reviewed_mtime = review_progress(att.host, path, att.prefix, att.own_typed())
        if att.slug == "nudge" and not retry and trigger.startswith(("TURN_END", "STALL", "DONE_CHECK_REPLY")):
            progress = review_key(reviewed_mtime)
            if state.get("reviewed_chat_progress") == progress:
                continue
            state["reviewed_chat_progress"] = progress
            att.save(state)
        owed_answer = trigger.startswith("QUEUED_REVIEW") and any(r.get("kind") == "REPLY" for r in ledger.pending())
        must_answer = owed_answer or trigger.startswith(DIRECT_TRIGGERS)
        review_snapshot = None if must_answer else (path, last_end, reviewed_mtime)
        retry_brief = retry.get("brief_text") if retry else None
        if retry_brief:
            retry_brief = retry_brief.split("\n\n=== CURRENT SESSION (supersedes the earlier snapshot) ===", 1)[0]
            retry_brief += ("\n\n=== CURRENT SESSION (supersedes the earlier snapshot) ===\n"
                            + digest(att.host, path, own_prefix=att.prefix, own=att.own_typed()))
        out = run_persona(trigger, path, brief_text=retry_brief)
        if att.slug == "nudge" and not must_answer and not unsolicited_review_is_current(att.host, path, att.prefix, last_end, reviewed_mtime, att.own_typed()):
            log(f"{trigger}: discarded stale review; session progressed during review")
            continue
        if not out:
            continue
        out = enforce_learning(out, path)
        overflow = directive_overflow(out) if cfg.get("enforce_learning") else 0
        if overflow:
            log(f"enforce_length: re-running (TO THE AGENT has {overflow} sentences)")
            again = run_persona("ENFORCED", path, brief_text=last_brief["text"] + "\n\n" + ENFORCE_LENGTH.format(n=overflow) + "\n")
            if again and again.strip() and directive_overflow(again) < overflow and again.lstrip().upper().startswith("VERDICT:"):
                out = again
        record_waiting(out)
        head = out.lstrip().splitlines()[0].strip().upper() if out.strip() else ""
        completion = handle_completion(out, path, trigger)
        if completion == "done":
            return 0
        if completion:
            continue
        forced = ([] if att.slug == "nudge" and head.startswith("VERDICT: ON_TRACK") else
                  [m for m in cfg.get("speak_when") or [] if m in out])
        if not head or (any(head.startswith(s.upper()) for s in cfg["silent_when"]) and not forced):
            if att.slug == "nudge" and head.startswith("VERDICT: ON_TRACK"):
                said = re.search(r"^TO THE AGENT:\s*(\S.*)$", out, re.M)
                if said:  # ON_TRACK is never delivered; record what it would have said so a misfiled push shows
                    log(f"{trigger}: ON_TRACK, not delivered: {said.group(1)[:160]!r}")
                current_ids = {r["id"] for r in ledger.pending()} & last_brief["pending_ids"]
                if current_ids:
                    ledger.supersede(current_ids, reason="Fresh current-scope review found no further advice needed")
                state.pop("pending_review", None)
                att.save(state)
            log(f"{trigger}: silent ({head[:40]})")
            continue
        headers = [h.upper() for h in cfg.get("headers") or []]
        if headers and not any(head.startswith(h) for h in headers):
            log(f"{trigger}: no {'/'.join(cfg['headers'])} header, not delivered: {out[:120]!r}")
            continue
        if cfg.get("no_repeat"):
            sent = [d["text"] for d in state.get("deliveries") or []]
            if repeats_earlier(out, sent):
                log(f"{trigger}: repeats an earlier push; asking for a new argument")
                again = run_persona("ENFORCED", path, brief_text=last_brief["text"] + "\n\n" + ENFORCE_REPEAT + "\n")
                again_head = again.lstrip().splitlines()[0].strip().upper() if again and again.strip() else ""
                if not again_head or repeats_earlier(again, sent) or any(again_head.startswith(x.upper()) for x in cfg["silent_when"]):
                    log(f"{trigger}: suppressed a repeated push")
                    continue
                out, head = again, again_head
                completion = handle_completion(out, path, "ENFORCED repeat review")
                if completion == "done":
                    return 0
                if completion:
                    continue
        if not deliver(head.split(":", 1)[-1].strip() if head.startswith("VERDICT:") else head.split(":", 1)[0].split()[0], out):
            log(f"{trigger}: NOT delivered ({head[:40]}); not counted toward parking")
            continue
        if att.slug != "nudge":
            state["unanswered"] = state.get("unanswered", 0) + 1
            state["tools_at_delivery"] = tools
            state["recent"] = recent + [time.time()]
        att.save(state)
        log(f"{trigger}: delivered ({head[:40]})")


# ---------------------------------------------------------------- CLI

def mark_greeted_after_delivery(slug: str, state: dict, delivered_at: float) -> None:
    """Only a confirmed substantive Nudge delivery can satisfy the greeting.

    Replies and reset briefs prove the officer is already helping this chat; a
    separate generic greeting must not later report that it never briefed it.
    Queued/unconfirmed messages and pre-reset receipts do not count.
    """
    if slug != "nudge" or delivered_at < float(state.get("reset_at") or 0):
        return
    state.update(greeted=True, greeting_failed=False, greeted_delivery_at=delivered_at)
    state.pop("greet_failure", None)


def greeting_notice_due(state: dict, now: float, watch_started: float) -> bool:
    attempts = state.get("greet_attempts", 0)
    return bool(attempts > 0 and (attempts >= GREET_MAX_ATTEMPTS
                or (state.get("greet_failure") and now - watch_started > GREET_DEADLINE_S)))

def practice_notice_due(last_end: Optional[str], quiet: float, stall_s: float) -> bool:
    """Nonurgent guidance waits for a stopped turn or genuine silence."""
    return last_end is not None or quiet >= (stall_s or 600)


def valid_practice_summary(summary: Optional[str]) -> bool:
    """A plain push in the user's voice: short, says what to do, and is not just a read command."""
    s = (summary or "").strip()
    return bool(s and len(s) <= 600 and not re.fullmatch(r"(?is)\W*read\b.*handover.*", s))


def practice_notice(slug: str, current: str, previous: str = "") -> str:
    """Quote changed guidance itself; a read command alone is not a handoff."""
    old = set(previous.splitlines())
    changed = [line for line in current.splitlines()
               if line.strip() and not line.lstrip().startswith("#") and line not in old]
    if not changed:
        return ""
    return ("VERDICT: BRIEF\nTO THE AGENT: Apply this guidance to the affected work:\n"
            + "\n".join(changed))


def review_progress(host: str, path: Path, prefix: str, own: frozenset = frozenset()) -> tuple:
    """Real progress only: turns, user messages, agent text and tool calls. Claude Code appends hook,
    system and metadata rows right after end_turn, so a raw mtime check discarded nearly every
    turn-end review."""
    return scan(host, path, prefix, own), sum(1 for r, _ in iter_events(host, path) if r in ("AGENT", "TOOL"))


def unsolicited_review_is_current(host: str, path: Path, prefix: str,
                                  reviewed_turn: Optional[str], reviewed_progress: tuple, own: frozenset = frozenset()) -> bool:
    """A slow review must not interrupt work that resumed after its snapshot."""
    now = review_progress(host, path, prefix, own)
    return now == reviewed_progress and now[0][0] == reviewed_turn


def exact_orca_screen(host: str, session: str) -> Optional[str]:
    """Read no guessed terminal and persist none of its screen/draft contents."""
    if host != "codex":
        return None
    terminal = _orca_delivery_terminal(session, os.getcwd())
    if not terminal:
        return None
    if not _orca_target_verified(terminal, session, os.getcwd()):
        return None
    try:
        result = subprocess.run(["orca", "terminal", "read", "--terminal", terminal, "--screen", "--json"],
                                capture_output=True, text=True, timeout=10)
        reply = json.loads(result.stdout)
        frame = reply.get("result", {}).get("terminal", {})
        if result.returncode or not reply.get("ok") or frame.get("source") != "screen":
            return None
        return "\n".join(row for row in frame.get("tail", []) if isinstance(row, str))
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return None


def listen(att: Attachment, *, max_wait: int) -> int:
    """Wait for the next persona message in out.log, print it, exit 0. Silent exit 0 on max_wait.

    Each call starts reading at the current end of the file, but keeps a cursor in the state so a
    message that lands between two listens is not lost."""
    att.dir.mkdir(parents=True, exist_ok=True)
    att.out_log.touch()
    state = att.load()
    size = att.out_log.stat().st_size
    pos = state.get("listen_pos")
    pos = size if pos is None or pos > size else pos
    deadline = time.time() + max_wait
    while time.time() < deadline:
        size = att.out_log.stat().st_size
        if size > pos:
            time.sleep(1)  # let a multi-line message finish landing
            with att.out_log.open("rb") as fh:
                fh.seek(pos)
                chunk = fh.read().decode("utf-8", "replace")
            consumed = len(chunk.encode("utf-8"))
            state = att.load()
            markers = re.findall(r"\[\[one-chat-kit-delivery:([a-f0-9]+)\]\]", chunk)
            if markers and state.get("pending_review"):
                time.sleep(2)
                continue  # A newer direction needs reconciliation before emission.
            emitted = []
            for request_id in markers:
                ledger = delivery_ledger(att)
                rows = {row["id"]: row for row in ledger.snapshot()["items"]}
                row = rows.get(request_id)
                if row is None:
                    chunk = chunk.replace(f"[[one-chat-kit-delivery:{request_id}]]", "")
                    continue
                root = rows[row["delivery_id"]]
                marker = f"[[one-chat-kit-delivery:{request_id}]]"
                if root["state"] != "queued" or not root.get("wire_text"):
                    chunk = chunk.replace(marker, "")
                    continue
                chunk = chunk.replace(marker, root["wire_text"])
                emitted.append((ledger, root))
            print(chunk.strip(), flush=True)
            for ledger, root in emitted:
                sent = ledger.mark_sent(root["id"], transport="listen emitted")
                state["last_delivery"] = {"text": root["wire_text"], "at": sent["sent_at"],
                                          "window": root.get("window"), "users": root.get("users"),
                                          "request_id": root["id"], "event_count": 0}
                mark_greeted_after_delivery(att.slug, state, sent["sent_at"])
                state.pop("listener_pending_id", None)
                state.pop("pending_review", None)
            state["listen_pos"] = pos + consumed
            att.save(state)
            return 0
        reason = att.load().get("detached_reason")
        if reason and att.out_log.stat().st_size <= pos:
            print(f"{att.prefix} DETACHED: {reason}. Stop listening; do not restart.")
            return 0
        if not att.alive_pid():
            print(f"{att.prefix} DETACHED: {reason}. Stop listening; do not restart." if reason else
                  f"{att.prefix} watcher is not running: run `watcher.py attach {att.slug}` and listen again")
            return 0
        time.sleep(2)
    return 0


def offs_path(slug: str) -> Path:
    return STATE_ROOT / slug.replace("/", "__") / "offs.jsonl"


def reattach_path(slug: str) -> Path:
    return STATE_ROOT / slug.replace("/", "__") / "reattaches.jsonl"


def record_off(att: Attachment, why: str, via: str, log_path: Optional[Path] = None) -> None:
    """the user turning a persona off is training data for when it should have detached itself
. Local only: it holds chat text, so it is never committed or pushed."""
    st = att.load()
    cwd = st.get("cwd") or ""
    path = find_transcript(att.host, att.session, cwd) if att.session else None
    log_tail = att.watch_log.read_text(errors="replace").splitlines()[-15:] if att.watch_log.exists() else []
    rec = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "slug": att.slug, "host": att.host, "session": att.session,
        "chat": session_name(att.host, att.session, cwd) if att.session else "", "cwd": cwd, "why": why, "via": via,
        "attached_minutes": round((time.time() - st["attached_at"]) / 60) if st.get("attached_at") else None,
        "state": {k: st.get(k) for k in ("waiting", "parked", "unanswered", "idle_deliveries", "followups_done",
                                          "focus", "detached_reason") if k in st},
        "watch_log_tail": log_tail,
        "digest": digest(att.host, path, max_chars=12000, own_prefix=att.prefix, own=att.own_typed()) if path else None,
    }
    log_path = log_path or offs_path(att.slug)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def reap_stale(days: int = 7) -> int:
    """Delete state of attachments whose watcher is gone and that haven't changed for `days`."""
    removed = 0
    for f in STATE_ROOT.glob("*/*.json"):
        try:
            if time.time() - f.stat().st_mtime < days * 86400:
                continue
            s = json.loads(f.read_text())
            if not isinstance(s, dict) or not s.get("session") or not s.get("host"):
                continue
            if s.get("pid"):
                try:
                    os.kill(int(s["pid"]), 0)
                    continue  # still running
                except (OSError, ValueError):
                    pass
            stem = f.name[:-5]
            for g in f.parent.glob(stem + ".*"):
                g.unlink()
            removed += 1
        except (OSError, ValueError):
            continue
    return removed


def register_parser(sub: Any) -> None:
    delivery = sub.add_parser("delivery", help="Queued/sent/explicitly acknowledged requests and elapsed times, without reading the chat")
    delivery.add_argument("slug")
    delivery.add_argument("action", nargs="?", default="status", choices=["status", "ack"])
    delivery.add_argument("request_id", nargs="?")
    delivery.add_argument("--host", choices=["claude", "codex"])
    delivery.add_argument("--session")
    delivery.add_argument("--json", action="store_true")
    a = sub.add_parser("attach", help="Attach an agent persona to this live Claude/Codex session (keeps observing)")
    a.add_argument("slug")
    a.add_argument("--focus", default="", help="what the user wants it to watch for")
    a.add_argument("--host", choices=["claude", "codex"])
    a.add_argument("--session", help="session/thread id (default: from CLAUDE_CODE_SESSION_ID / CODEX_THREAD_ID)")
    a.add_argument("--cwd", default=None)
    a.add_argument("--replacing", action="store_true", help=argparse_hidden())
    a.add_argument("--foreground", action="store_true", help=argparse_hidden())
    a.add_argument("--reset-runtime", action="store_true", help=argparse_hidden())
    a.add_argument("--restart", action="store_true", help="restart a running watcher (e.g. on new code); not logged as a user switch-off")
    a.add_argument("--observe", action="store_true",
                   help="watch-only: review and keep MAP/STATUS current, never write into the chat")
    reset = sub.add_parser("reset", help="Restart this session's persona and re-read current work, preserving history and requests")
    reset.add_argument("slug")
    reset.add_argument("--host", choices=["claude", "codex"])
    reset.add_argument("--session")
    reset.add_argument("--cwd", default=None)
    nudge = sub.add_parser("nudge", help="Nudge session controls")
    nudge.add_argument("action", choices=["reset", "restore", "show-plan", "launch"])
    nudge.add_argument("--because", help="launch: the user's own words asking for Nudge on the new chat (required)")
    nudge.add_argument("--prompt", help="launch: the task for the new chat (it starts as `/nudge <task>`)")
    nudge.add_argument("--agent", default="claude", choices=["claude", "codex"], help="launch: which agent")
    nudge.add_argument("--worktree", help="launch: orca worktree selector (default: current folder)")
    nudge.add_argument("--model", help="launch: provider model id")
    nudge.add_argument("--dry-run", action="store_true", help="launch: record nothing, start nothing")
    nudge.add_argument("--mission", help="show-plan: which plan, when this chat has several")
    nudge.add_argument("--json", action="store_true", help="show-plan: as JSON")
    nudge.add_argument("--host", choices=["claude", "codex"])
    nudge.add_argument("--session")
    nudge.add_argument("--cwd", default=None)
    nudge.set_defaults(slug="nudge")
    h = sub.add_parser("handover", help="Read this session's required practices wiki in full")
    h.add_argument("slug")
    h.add_argument("--part", type=int, default=1)
    t = sub.add_parser("tell", help="Message the persona attached to this session; its answer arrives like any other")
    t.add_argument("slug")
    t.add_argument("message", nargs="+")
    t.add_argument("--host", choices=["claude", "codex"])
    t.add_argument("--session")
    sub.add_parser("attached", help="List attached personas and whether their watcher is alive")
    w = sub.add_parser("listen", help="Block until the attached persona says something, print it, exit "
                                      "(run as a background task in Claude Code; re-run after each message)")
    w.add_argument("slug")
    w.add_argument("--host", choices=["claude", "codex"])
    w.add_argument("--session")
    w.add_argument("--max-wait", type=int, default=7080, help="seconds before exiting quietly (default just under 2h)")
    d = sub.add_parser("detach", help="Stop the attached persona's watcher for this session")
    d.add_argument("slug")
    d.add_argument("--host", choices=["claude", "codex"])
    d.add_argument("--session")
    d.add_argument("--all", action="store_true", help="stop this persona's watchers on every session")
    d.add_argument("--why", default="", help="why it's being turned off (logged as training data)")
    d.add_argument("--session-ended", action="store_true",
                   help="the chat was exited (SessionEnd hook): stop quietly, not logged as the user turning it off")
    for name, text in (("pause", "Silence the attached persona for this session without detaching (logged)"),
                       ("play", "Resume a paused persona for this session")):
        x = sub.add_parser(name, help=text)
        x.add_argument("slug")
        x.add_argument("--host", choices=["claude", "codex"])
        x.add_argument("--session")
        x.add_argument("--all", action="store_true", help="every session this persona is attached to")
        if name == "pause":
            x.add_argument("--why", default="", help="why it's being paused (logged as training data)")
    m = sub.add_parser("mode", help="Switch an attached Nudge between watch-only (observe) and full (messages the chat)")
    m.add_argument("slug")
    m.add_argument("mode", choices=["observe", "full"])
    m.add_argument("--host", choices=["claude", "codex"])
    m.add_argument("--session")
    m.add_argument("--why", default="", help="who asked (logged)")
    o = sub.add_parser("offs", help="Log of every time the user turned a persona off (training data)")
    o.add_argument("slug")
    o.add_argument("--json", action="store_true")


def argparse_hidden() -> str:
    import argparse
    return argparse.SUPPRESS


def nudge_launch(args: Any, run: Callable = subprocess.run) -> int:
    """One new chat with Nudge on, only for the user's own request (--because quotes it). Refuses a second chat for
    the same task within 30 min. Opens it in Orca when that app is there, else prints the line to run in a terminal."""
    from . import nudge_gate
    task = " ".join(str(args.prompt or "").split())
    if not task:
        raise SystemExit("nudge launch: --prompt is required")
    prompt = ("/nudge " if args.agent == "claude" else "$nudge ") + task
    where = args.worktree or os.getcwd()
    by = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or "unknown"
    if args.dry_run:
        print(json.dumps({"would_launch": prompt, "agent": args.agent, "where": where}, ensure_ascii=False))
        return 0
    try:
        grant = nudge_gate.record_grant(STATE_ROOT, agent=args.agent, where=where, task=task, prompt=prompt,
                                        because=args.because or "", by=by)
    except ValueError as exc:
        raise SystemExit(f"nudge launch: {exc}")
    out = {"grant": grant["id"], "because": grant["because"]}
    model = ["--model", args.model] if args.model else []
    if __import__("shutil").which("orca"):
        res = run(["orca", "agent", "launch", "--agent", args.agent, "--prompt", prompt, "--json", *model,
                   *(["--worktree", args.worktree] if args.worktree else [])], capture_output=True, text=True, timeout=120)
        out["status"] = "started" if res.returncode == 0 else "failed: " + (res.stderr or res.stdout or "").strip()[-200:]
    else:
        out.update(status="ready", run_in_a_terminal=shlex.join([args.agent, *model, prompt]))
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["status"] in ("started", "ready") else 1


def show_plan(args: Any) -> int:
    """This chat's map (tasks and where they stand) as the officer sees it, plus the plan made with `watcher.py plan`."""
    from . import plan_store
    att = _resolve(args)
    state, root = att.load(), Path(args.cwd or os.getcwd()).resolve()
    store = plan_store.store_path(root)
    saved = json.loads(store.read_text()) if store.exists() else {}
    plans = [p for p in (saved.get("execution_plans") or {}).values() if p.get("host") == att.host and p.get("session") == att.session
             and args.mission in (None, p.get("mission"))]
    plans = [plan_store.read_plan(root, att.host, att.session, p["mission"]) for p in plans]
    view = {k: state.get(k) for k in ("point", "now", "status", "project", "waiting", "map") if state.get(k)}
    if args.json:
        print(json.dumps({"session": att.session, **view, "plans": plans}, ensure_ascii=False, indent=1))
        return 0
    for name, label in (("point", "目的"), ("now", "今")):
        if view.get(name):
            print(f"{label}: {view[name]['text']}")
    if view.get("status"):
        print(f"状態: {view['status']['value']} {view['status'].get('reason') or ''}".rstrip())
    checkpoints = {"done": "✓", "doing": "▶", "todo": "・", "blocked": "■", "needs_user": "？"}
    for x in (view.get("map") or {}).get("tasks") or []:
        after = f"（{', '.join(x['deps'])} の後）" if x.get("deps") else ""
        print(f"{checkpoints.get(x['state'], '・')} {x['id']} {x['title']}{after}  {x.get('note') or ''}".rstrip())
    for p in plans:
        print(f"\n計画: {p['title']}")
        for t in p["tasks"]:
            print(f"  {t['state']:<10} {t.get('pct', 0):>3}%  {t['id']}  {t['title']}")
    if not view and not plans:
        print("まだ何もありません。見守りが一度チャットを読むと、ここに出ます。")
    return 0


def _resolve(args: Any) -> Attachment:
    host = detect_host(getattr(args, "host", None))
    session = getattr(args, "session", None) or session_from_env(host)
    if not session:
        raise SystemExit(f"one-chat-kit {args.command}: no {host} session id (set --session, or run inside the session)")
    return Attachment(args.slug, host, session)


def delivery_ledger(att):
    from .delivery_status import DeliveryLedger
    return DeliveryLedger(att.dir / "deliveries" / f"{att.host}-{att.session}.json",
                          host=att.host, session=att.session, slug=att.slug)


def launch_lock(fn):
    @wraps(fn)
    def guarded(args, **kw):
        if args.command == "nudge" and getattr(args, "action", None) == "launch":
            return fn(args, **kw)  # a new chat: no caller-session launch lock
        if args.command not in ("attach", "reset", "nudge") or getattr(args, "foreground", False):
            return fn(args, **kw)
        att = _resolve(args)
        att.dir.mkdir(parents=True, exist_ok=True)
        with open(str(att.state_path) + ".launch.lock", "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"{att.slug}: attachment already being started for this session")
                return 0
            return fn(args, **kw)
    return guarded


@launch_lock
def run_command(args: Any, *, load_manifest: Callable[[str], dict], agent_dir: Callable[[str], Path]) -> int:
    cmd = args.command
    if cmd == "nudge" and args.action == "show-plan":
        return show_plan(args)
    if cmd == "nudge" and args.action == "launch":
        return nudge_launch(args)
    if cmd == "nudge" and args.action == "restore":
        att = _resolve(args)
        previous = att.load()
        if not previous:
            print(f"{att.slug}: never attached to this session")
            return 0
        action, why = nudge_restore.plan({**previous, "paused": att.pause_flag.exists()}, bool(att.alive_pid()))
        if action == "alive":
            print(f"{att.slug}: already running")
            return 0
        if action == "off":
            print(f"{att.slug}: stays off ({why})")
            return 0
        if action == "looping":
            raise SystemExit(f"{att.slug}: stopped {nudge_restore.RESTORE_LIMIT} times within the hour, not restarting. "
                             f"Last reason: {why}. Log: {att.watch_log}")
        if previous.get("detached_reason") == "the chat was exited":
            # The user's own /nudge off is still honoured from the transcript.
            att.consent_revoked.unlink(missing_ok=True)
            previous.pop("consent_revoked_at", None)
        att.save(nudge_restore.note_restore(previous))
        _watch_log(att, f"restoring after: {why}")
        print(f"{att.slug}: was down ({why}); restarting")
        args.command = cmd = "attach"
        args.restart = args.reset_runtime = args.foreground = False
        # A watch-only chat comes back watch-only. Without this, attach read the restore as a /nudge,
        # deleted the .observe flag ("now full Nudge") and then refused for lack of a typed /nudge, so the
        # chat silently lost its watcher.
        args.observe = att.observe_flag.exists() or bool(previous.get("greeted_by_observe"))
        args.focus = previous.get("focus") or ""
        wanted = args.cwd or previous.get("cwd")
        args.cwd = wanted if wanted and os.path.isdir(wanted) else str(HOME)  # a deleted folder crashed one watcher
    if cmd in ("reset", "nudge"):
        att = _resolve(args)
        previous = att.load()
        if not previous:
            raise SystemExit(f"{att.slug}: not attached here; use /{att.slug} first")
        # Reuse attach's consent, process replacement and single-watcher locks.
        args.command = cmd = "attach"
        args.restart = True
        args.reset_runtime = True
        args.foreground = False
        args.focus = previous.get("focus") or ""
        args.cwd = args.cwd or previous.get("cwd") or os.getcwd()
    if cmd == "delivery":
        from .delivery_status import format_status
        att = _resolve(args)
        ledger = delivery_ledger(att)
        if args.action == "ack":
            if os.environ.get("CODEX_THREAD_ID") and os.environ.get("CLAUDE_CODE_SESSION_ID"):
                raise SystemExit("Conflicting host session identities; refusing acknowledgement")
            if not args.request_id:
                raise SystemExit("delivery ack needs the request ID you actually read")
            current = session_from_env(att.host)
            if not current or current != att.session:
                raise SystemExit("Acknowledge only from the addressed session; status is read-only from anywhere")
            try:
                row = ledger.acknowledge(args.request_id)
            except ValueError as exc:
                raise SystemExit(str(exc))
            print(f"Acknowledged/read {row['id']}; this does not mean agreed or completed.")
        else:
            snapshot = ledger.snapshot()
            print(json.dumps(snapshot, ensure_ascii=False, indent=2) if args.json else format_status(snapshot))
        return 0
    if cmd == "handover":
        if os.environ.get("CODEX_THREAD_ID") and os.environ.get("CLAUDE_CODE_SESSION_ID"):
            raise SystemExit("Conflicting host session identities; refusing to select a handover")
        att = _resolve(args)
        manifest = load_manifest(att.slug)
        cfg = attach_config(manifest)
        cfg["_wiki_spec"] = manifest.get("wiki") or {}
        state = att.load()
        path = find_transcript(att.host, att.session, state.get("cwd") or os.getcwd())
        if not path:
            raise SystemExit("No session transcript yet; attach the officer first")
        prepare_handover(att, agent_dir(att.slug), cfg, path, state.get("focus") or "")
        try:
            handover.read_part(agent_dir(att.slug), att.host, att.session, args.part)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc))
        return 0
    if cmd == "attached":
        rows = []
        for f in sorted(STATE_ROOT.glob("*/*.json")):
            try:
                s = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(s, dict) or not s.get("session") or not s.get("host"):
                continue
            att = Attachment(s.get("slug", f.parent.name), s.get("host", "?"), s.get("session", "?"))
            pid = att.alive_pid()
            status = (f"up pid {pid}" + (" PAUSED" if att.pause_flag.exists() else "") + (" WATCH-ONLY" if att.observe_flag.exists() else "")
                      + (" PARKED" if s.get("parked") else "")) if pid else f"down ({s.get('detached_reason') or 'stopped'})"
            w = s.get("waiting") or {}
            if pid and w:
                status += f"  WAITING ON {w['kind'].upper()} {int((time.time() - w['since']) // 60)}m: {w['what'][:70]}"
            rows.append(f"{att.slug:<24} {att.host:<6} {att.session}  {status}  {s.get('cwd', '')}")
        print("\n".join(rows) or "nothing attached")
        return 0

    if cmd == "offs":
        rows = [json.loads(l) for l in offs_path(args.slug).read_text().splitlines() if l.strip()] if offs_path(args.slug).exists() else []
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                w = (r.get("state") or {}).get("waiting") or {}
                print(f"{r['at']}  {r.get('via', ''):<12} {r['chat'][:34]:<34} after {r.get('attached_minutes')} min  why: {r.get('why') or '-'}"
                      + (f"  (was waiting on {w.get('kind')}: {w.get('what', '')[:50]})" if w else ""))
            print(f"{len(rows)} off(s) logged — {offs_path(args.slug)}")
        return 0

    if cmd == "mode":
        a = _resolve(args)
        if not a.alive_pid():
            print(f"{a.slug}: not attached to this {a.host} session; nothing to switch")
            return 1
        a.dir.mkdir(parents=True, exist_ok=True)
        if args.mode == "observe":
            a.observe_flag.write_text(json.dumps({"at": time.time(), "why": args.why}))
        else:
            if a.observe_flag.exists():
                # the user choosing full Nudge for this chat is an explicit invocation (recorded like /nudge would be).
                st = a.load()
                st["attach_consent"] = {"host": a.host, "session": a.session, "slug": a.slug,
                                        "event": "mode full: " + (args.why or "the user"), "at": time.time()}
                a.save(st)
                a.observe_flag.unlink()
        _watch_log(a, f"mode {args.mode}" + (f" ({args.why})" if args.why else ""))
        print(f"{a.slug}: {'watch-only' if args.mode == 'observe' else 'full'} for this {a.host} session")
        return 0

    if cmd in ("pause", "play"):
        if getattr(args, "all", False):
            targets = []
            for f in sorted((STATE_ROOT / args.slug.replace("/", "__")).glob("*.json")):
                try:
                    st = json.loads(f.read_text())
                except (OSError, ValueError):
                    continue
                if isinstance(st, dict) and st.get("host") and st.get("session"):
                    targets.append(Attachment(args.slug, st["host"], st["session"]))
            targets = [a for a in targets if a.alive_pid()]
        else:
            targets = [_resolve(args)]
        n = 0
        for a in targets:
            if not a.alive_pid():
                print(f"{a.slug}: not attached to this {a.host} session; `watcher.py attach {a.slug}` first")
                continue
            if cmd == "pause" and not a.pause_flag.exists():
                record_off(a, args.why, "pause" + (" --all" if args.all else ""))
                a.pause_flag.write_text(json.dumps({"at": time.time(), "why": args.why}))
                n += 1
            elif cmd == "play" and a.pause_flag.exists():
                a.pause_flag.unlink()
                n += 1
        word = "paused" if cmd == "pause" else "playing"
        print(f"{args.slug}: {word} ({n} session{'s' if n != 1 else ''} changed)")
        return 0

    if cmd == "detach" and getattr(args, "all", False):
        stopped = 0
        for f in sorted((STATE_ROOT / args.slug.replace("/", "__")).glob("*.json")):
            try:
                st = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(st, dict) or not st.get("host") or not st.get("session"):
                continue
            a = Attachment(args.slug, st["host"], st["session"])
            a.consent_revoked.write_text(str(time.time()))
            pid = a.alive_pid()
            if pid:
                os.kill(pid, signal.SIGTERM); stopped += 1
                record_off(a, args.why, "detach --all")
            st.update(detached_reason="turned off by the user", detached_at=time.time(), consent_revoked_at=time.time())
            a.save(st)
        print(f"{args.slug}: stopped {stopped} watcher(s)")
        return 0

    att = _resolve(args)
    if cmd == "tell":
        if not att.inbox.exists() or (not att.alive_pid() and att.load().get("detached_reason")):
            raise SystemExit(f"watcher.py tell: {att.slug} is not attached to this session; run `watcher.py attach {att.slug}` first")
        with att.inbox.open("a") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} | {' '.join(args.message)}\n")
        print(f"told {att.slug}; the answer arrives in this chat as a plain message. Don't wait for it: keep working on your "
              f"best assumption now, and switch if the reply says otherwise.")
        return 0
    if cmd == "listen":
        return listen(att, max_wait=args.max_wait)
    if cmd == "detach" and getattr(args, "session_ended", False):
        # Not a complaint about Nudge, so no record_off; a session never attached is left untouched.
        # Consent stays. An account switch or restart also ends a chat, and the same chat then
        # resumes; a revoke here left it without Nudge for good and with no message (nudge_restore).
        if not att.state_path.exists():
            return 0
        pid = att.alive_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
        state = att.load()
        if pid or nudge_restore.is_restorable(state.get("detached_reason")):  # never overwrite "turned off by the user"
            state.update(detached_reason="the chat was exited", detached_at=time.time())
            att.save(state)
        print(f"{att.slug}: detached, the {att.host} chat was exited" if pid else f"{att.slug}: was not running here")
        return 0
    if cmd == "detach":
        att.dir.mkdir(parents=True, exist_ok=True)
        att.consent_revoked.write_text(str(time.time()))
        revoked = att.load()
        revoked["consent_revoked_at"] = time.time()
        att.save(revoked)
        pid = att.alive_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
        att.pause_flag.unlink(missing_ok=True)
        state = att.load()
        if state:
            record_off(att, args.why, "detach")
            state = att.load()
            state.update(detached_reason="turned off by the user", detached_at=time.time())
            att.save(state)
        print(f"{att.slug}: detached from this {att.host} session (logged)" if pid else f"{att.slug}: was not running here")
        return 0

    # attach
    manifest = load_manifest(att.slug)  # raises for an unknown slug
    cfg = attach_config(manifest)
    cfg["_wiki_spec"] = manifest.get("wiki") if isinstance(manifest.get("wiki"), dict) else {}
    cwd = args.cwd or os.getcwd()
    observe = bool(getattr(args, "observe", False))
    if observe and not args.foreground:
        att.dir.mkdir(parents=True, exist_ok=True)
        if not att.observe_flag.exists() and not att.alive_pid():
            att.observe_flag.write_text(json.dumps({"at": time.time(), "why": "attach --observe"}))
    elif not args.foreground and not getattr(args, "restart", False) and not getattr(args, "replacing", False) \
            and att.observe_flag.exists():
        # /nudge (or a plain attach) on a watch-only chat = the user wants the full Nudge here.
        att.observe_flag.unlink()
        print(f"{att.slug}: was watch-only; now full Nudge")
    if att.slug == "nudge" and cfg.get("require_explicit_attach") and not args.foreground \
            and not getattr(args, "replacing", False) and not att.observe_flag.exists():
        from . import nudge_gate
        tpath = find_transcript(att.host, att.session, cwd)
        gate = nudge_gate.check(att.host, att.session, STATE_ROOT, att.load(),
                                typed_later=nudge_gate.typed_after_launch(tpath, att.host, att.session))
        if not gate["ok"]:
            _watch_log(att, f"attach refused: {gate['reason']}")
            raise SystemExit(f"{att.slug}: not attached: {gate['reason']}")
        if gate.get("grant"):
            g = gate["grant"]
            _watch_log(att, f"attach grant {g.get('id')}: because {g.get('because')!r} (by {g.get('by') or 'env'})")
        att.dir.mkdir(parents=True, exist_ok=True)
        att.save({**att.load(), "launch_gate": {"session": att.session, "reason": gate["reason"], "at": time.time(),
                                                "grant": (gate.get("grant") or {}).get("id")}})
    if not authorized_attachment(att, cwd, cfg, att.load()):
        raise SystemExit(f"{att.slug}: not attached: no explicit user invocation in this {att.host} session. "
                         "General instructions, skill availability and agent tool calls are not permission to attach.")
    att.dir.mkdir(parents=True, exist_ok=True)
    if cfg.get("require_handover") and not args.foreground and not att.observe_flag.exists():
        page = handover.paths(agent_dir(att.slug), att.host, att.session)[0]
        print(f"REQUIRED HANDOVER: {page}\nPrepared asynchronously by the watcher; read with watcher.py handover {att.slug} before implementation.", flush=True)
    if args.foreground:
        ctx_agent = (cfg.get("context") or {}).get("agent")
        return watch(att, cwd=cwd, focus=args.focus, cfg=cfg, agent_dir=agent_dir(att.slug),
                     context_dir=agent_dir(ctx_agent) if ctx_agent else None, replacing=getattr(args, "replacing", False),
                     reset_runtime=getattr(args, "reset_runtime", False))
    reap_stale()
    reset_started = time.time()
    pid = att.alive_pid()
    replacing = bool(getattr(args, "restart", False) and pid)
    if replacing:
        os.kill(pid, signal.SIGTERM)
        pid = None  # the replacement worker waits for the old session lock
    restarting = getattr(args, "restart", False)
    prev = att.load()
    signed_off = str(prev.get("detached_reason") or "").startswith("the work is done")
    text = (args.focus or "").strip()
    if not restarting and (pid or signed_off):
        # Never a second watcher. /nudge <text> = a message from the user to the officer;
        # a bare /nudge again on a chat it watches (or just signed off) = the user wants it pushier.
        if not text:
            record_off(att, "re-attached by the user: be pushier", "reattach", log_path=reattach_path(att.slug))
        sig = {"at": time.time(), "kind": "message" if text else "reattach", "text": text,
               "when": "still watching it" if pid else "already signed off as DONE"}
        with att.user_inbox.open("a") as fh:  # a file the watcher reads: its in-memory state would overwrite ours
            fh.write(json.dumps(sig, ensure_ascii=False) + "\n")
    if not pid and not restarting and att.load().get("detached_reason"):
        att.pause_flag.unlink(missing_ok=True)
        state = att.load()  # a new /nudge after DETACHED starts a fresh attachment
        for k in ("detached_reason", "detached_at", "parked", "idle_deliveries", "recent", "tools_at_delivery", "unanswered",
                  "greeted", "greet_attempts", "greet_notice_sent", "done_check_asked", "done_check_turn"):
            state.pop(k, None)
        att.save(state)
    if pid:
        if att.pause_flag.exists() and not getattr(args, "restart", False):
            att.pause_flag.unlink()  # attaching again while paused = play
            print(f"{att.slug}: was paused; playing again")
        print(f"{att.slug}: already attached to this {att.host} session (watcher pid {pid}); no second watcher. "
              + ("" if restarting else "Your message goes to it now." if text else
                 "Taken as 'push harder': it reviews this chat now."))
    else:
        cmdline = [*WATCHER_CMD, "attach", att.slug, "--foreground", "--host", att.host,
                   "--session", att.session, "--cwd", cwd, "--focus", args.focus]
        if replacing:
            cmdline.append("--replacing")
        if getattr(args, "reset_runtime", False):
            cmdline.append("--reset-runtime")
        with att.watch_log.open("a") as log_fh:
            proc = subprocess.Popen(cmdline, stdout=log_fh, stderr=log_fh, stdin=subprocess.DEVNULL,
                                    start_new_session=True, cwd=cwd)
        if not getattr(args, "reset_runtime", False):
            pending = att.load()
            pending.update(pid=proc.pid, host=att.host, session=att.session, cwd=cwd)
            pending.pop("detached_reason", None); pending.pop("detached_at", None)
            att.save(pending)
        # Reset state belongs solely to the replacement under the watcher lock.
        # A launcher write here could overwrite a receipt from a fast child.
        att.out_log.touch()
        att.inbox.touch()
        if getattr(args, "reset_runtime", False):
            if not wait_for_reset(att, proc.pid, reset_started):
                raise SystemExit(f"{att.slug}: replacement started but reset is not confirmed; inspect {att.watch_log}; do not start another watcher")
            print(f"{att.slug}: reset complete for this {att.host} session (watcher pid {proc.pid}); requests and learning preserved")
        else:
            print(f"{att.slug}: attached to this {att.host} session (watcher pid {proc.pid})")
    if att.host == "claude":
        if cfg.get("claude_direct", True) and cfg.get("typed_delivery", True) and _claude_orca_binding(att.session):
            print(f"DELIVERY: typed. {att.slug}'s messages are typed into this chat like a user message: plain "
                  "instructions, no heading. Nothing to start or re-arm: no listener, no Monitor, no output file to read.")
        elif cfg.get("claude_direct", True) and claude_peer_name(att.session):
            print(f"DELIVERY: direct. {att.slug}'s messages arrive in this chat as cross-session messages from "
                  f"'{att.slug}-for-...': plain instructions, no heading. Nothing to start or re-arm: no listener, "
                  "no Monitor, no output file to read.")
        else:
            print(f"LISTEN: start `watcher.py listen {att.slug}` as a background Bash task (run_in_background, "
                  f"timeout 7200000). Do NOT use the Monitor tool: it expires after 30 min. When the listener ends, "
                  f"act on what it printed and start it again, unless it printed DETACHED.")
    if att.host == "codex":
        print(f"DELIVERY: asynchronous. {att.slug} checks the exact session route when sending; failures are reported by the watcher.")
    return 0


def codex_delivery_status(thread_id: str, cwd: str, slug: str, prefix: str) -> str:
    """Say up front whether the officer can read and reach this Codex thread, instead of finding out
    10 minutes later."""
    problems = []
    if not find_transcript("codex", thread_id, cwd):
        problems.append(f"this thread has no saved transcript under {CODEX_ROOT} yet, so {slug} can't read it "
                        f"(it gives up after 10 min if none appears; a temporary/unsaved chat never gets one)")
    reach = None
    try:
        reach = CodexIpc()
        where = ("the Codex app window that has this thread open" if _codex_thread_owned(reach, thread_id) else
                 "the Codex app: it opens this thread in the background first (it's not open in a Mac window, "
                 "e.g. you're on your phone)")
    except Exception as exc:
        where = "the app-server daemon" if CODEX_SOCK.exists() else None
        if not where:
            problems.append(f"no way to reach this thread right now ({exc}): the Codex app must be running on the Mac")
    finally:
        if reach:
            reach.close()
    frozen = codex_looks_frozen(find_transcript("codex", thread_id, cwd))
    if frozen:
        problems.append(frozen)
    if problems:
        return "DELIVERY: PROBLEM. " + " ".join(problems)
    return (f"DELIVERY: direct. {slug}'s messages are typed into this chat as plain instructions, no heading "
            f"(Orca terminal when proven, else {where}).")
