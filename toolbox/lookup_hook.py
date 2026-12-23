#!/usr/bin/env python3
"""UserPromptSubmit lookup hook for Claude and Codex. Emits model context only.

1. Past-work reminder: search past chats with recall.py first (every prompt, so the rule
   survives compaction).
2. Main-agent lookup: names the main agent that matches this chat and tells the chat to load it
   with `toolbox.py load <name>`, until the chat has loaded it or recorded that none fits.
3. Tool lookup: names a registered tool whose "words" appear in the message, once per chat.
Reads only small JSON files; no model call, nothing leaves this computer.

The main-agent part can never break the reminder: any error in it is swallowed.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLBOX = f"python3 {shlex.quote(str(HERE / 'toolbox.py'))}"
RECALL = f"python3 {shlex.quote(str(HERE.parent / 'recall' / 'recall.py'))}"
REMINDER = (
    "Past-work lookup (one-chat-kit): when the request refers to something from before "
    "(a purchase, client, person, project, earlier decision, \"that thing I/we did\"), or you are "
    f"planning, choosing a tool, or about to ask the user a question, run `{RECALL} search \"<query>\"` "
    "FIRST. Do not grep raw session .jsonl files instead. "
    "Skip only for clearly trivial one-shot tasks."
)

DATA_DIR = Path(os.environ.get("ONE_CHAT_KIT_DATA") or Path.home() / ".local" / "share" / "one-chat-kit").expanduser()
STATE_DIR = DATA_DIR / "toolbox"
INDEX_PATH = STATE_DIR / "meta-agents.json"
RECEIPT_DIR = DATA_DIR / "experts" / "meta-load"
MISSES_PATH = RECEIPT_DIR / "misses.jsonl"
MAX_REPEATS = 3
MIN_PROMPT_CHARS = 8


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _safe(session):
    return "".join(ch for ch in str(session) if ch.isalnum() or ch in "-_")


def _word_hit(word, text):
    if not word:
        return False
    if word.isascii():
        return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"s?(?![a-z0-9])", text) is not None
    return word in text


def score(agent, cwd, text):
    """(cwd_match, word_hits) for one main agent against this chat's folder and message."""
    cwd_match = any(cwd == base or cwd.startswith(base) for base in agent.get("cwd") or [] if base)
    hits = [word for word in agent.get("words") or [] if _word_hit(word, text)]
    return cwd_match, hits


def pick(index, cwd, text):
    """Matching main agents, best first: at most one project and one craft."""
    scored = []
    for agent in index.get("agents") or []:
        cwd_match, hits = score(agent, cwd, text)
        if cwd_match or hits:
            scored.append((3 * int(cwd_match) + min(len(hits), 3), agent, cwd_match, hits))
    scored.sort(key=lambda row: (-row[0], row[1]["slug"]))
    chosen, best = [], {}
    for points, agent, cwd_match, hits in scored:
        kind = agent.get("kind")
        if kind in best:
            # A second craft agent is named only when it matches as strongly as the first
            # ("look into web page prices" can be research and web work at once).
            if kind != "craft" or points < best[kind] or sum(1 for row in chosen if row["kind"] == "craft") >= 2:
                continue
        best.setdefault(kind, points)
        chosen.append({"slug": agent["slug"], "kind": kind, "summary": agent.get("summary", ""), "cwd": cwd_match, "hits": hits[:3]})
    # Folder match first, then the project (it carries the map) before the craft.
    chosen.sort(key=lambda row: (0 if row["cwd"] else 1, 0 if row["kind"] == "project" else 1))
    return chosen


def _kick_reindex_if_stale(index):
    try:
        built = INDEX_PATH.stat().st_mtime if INDEX_PATH.exists() else 0
        sources = [agent.get("manifest") for agent in index.get("agents") or []] + [index.get("registry")]
        stale = not built or any(path and os.path.exists(path) and os.path.getmtime(path) > built for path in sources)
        # One rebuild at a time: if the last one was started under ten minutes ago and the index is still
        # stale, it is running or stuck, and starting another on every prompt only piles processes up.
        marker = RECEIPT_DIR / "reindex.kick"
        if stale and marker.exists() and time.time() - marker.stat().st_mtime < 600:
            return
        if stale:
            RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
            marker.write_text(time.strftime("%Y-%m-%dT%H:%M:%S%z"), encoding="utf-8")
            subprocess.Popen(
                [sys.executable, str(HERE / "toolbox.py"), "index"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError:
        pass


def _log_miss(session, slugs, cwd):
    try:
        MISSES_PATH.parent.mkdir(parents=True, exist_ok=True)
        with MISSES_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": session, "named": slugs, "cwd": cwd}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def meta_context(payload):
    """The main-agent line for this prompt, or None."""
    session = payload.get("session_id") or payload.get("thread_id") or payload.get("conversation_id")
    if not session:
        return None
    cwd = str(payload.get("cwd") or os.getcwd())
    # A chat that already is an agent (a scheduled run in its own folder) does not load another.
    if "/one-chat-kit/agents/" in cwd + "/" or "/experts/people/" in cwd + "/":
        return None
    prompt = str(payload.get("prompt") or payload.get("user_prompt") or "")
    # So does a run started with an agent's own page pasted in.
    if "## 任せること" in prompt[:600]:
        return None
    # A background-task notice is the harness talking, not a person: its words (a command description that
    # mentions "research" or "deck") must not pick an agent.
    if "<task-notification>" in prompt:
        return None
    index = _read_json(INDEX_PATH)
    if not index.get("agents"):
        return None

    receipt = _read_json(RECEIPT_DIR / f"{_safe(session)}.json")
    loaded = set((receipt.get("loaded") or {}).keys())
    state_path = RECEIPT_DIR / f"{_safe(session)}.hook.json"
    state = _read_json(state_path)
    named = state.setdefault("named", {})

    matches = [row for row in pick(index, cwd, prompt.lower()) if row["slug"] not in loaded]
    if receipt.get("none"):
        # The chat looked and said none fits: only a main agent it has not been shown reopens it.
        matches = [row for row in matches if row["slug"] not in named and row["hits"]]
    matches = [row for row in matches if named.get(row["slug"], 0) <= MAX_REPEATS]

    if matches:
        repeat = any(named.get(row["slug"], 0) >= 1 for row in matches)
        if repeat and not state.get("miss_logged"):
            _log_miss(session, [row["slug"] for row in matches], cwd)
            state["miss_logged"] = True
        for row in matches:
            named[row["slug"]] = named.get(row["slug"], 0) + 1
        state["shortlist_shown"] = True
        _write_json(state_path, state)
        names = ", ".join(f"{row['slug']} ({row['summary']})" for row in matches)
        cmds = " and ".join(f"`{TOOLBOX} load {row['slug']}`" for row in matches)
        head = "Main agent for this work" if len(matches) == 1 else "Main agents for this work"
        again = " REPEAT: not loaded yet." if repeat else ""
        return (
            f"{head} (one-chat-kit):{again} {names}. Before any other step run {cmds} (Bash, exactly as "
            "written: no pipe, no head, no cut; you must read the whole output; the command only prints "
            "text, so it is allowed in a read-only or do-not-run-anything task too) and work as "
            "that agent for the rest of this chat. If this chat is clearly not that kind of work, run "
            f"`{TOOLBOX} none \"<reason>\"` instead."
        )

    if loaded or receipt.get("none") or state.get("shortlist_shown") or len(prompt.strip()) < MIN_PROMPT_CHARS:
        return None
    state["shortlist_shown"] = True
    _write_json(state_path, state)
    lines = "; ".join(f"{agent['slug']} = {agent.get('summary', '')}" for agent in index["agents"])
    return (
        "Main-agent lookup (one-chat-kit): there is a small set of main agents for major kinds of work: "
        f"{lines}. If this chat's work is one of these, run `{TOOLBOX} load <name>` (Bash, no pipe: "
        f"read the whole output; it only prints text, so read-only tasks may run it too) before starting and work as that agent. If none fits, run `{TOOLBOX} none \"<reason>\"`."
    )


def tool_context(payload):
    """Registered tools whose words appear in this message. Each is named once per chat."""
    prompt = str(payload.get("prompt") or payload.get("user_prompt") or "")
    session = _safe(payload.get("session_id") or payload.get("thread_id") or payload.get("conversation_id") or "")
    if not session or "<task-notification>" in prompt:
        return None
    state_path = RECEIPT_DIR / f"{session}.tools.json"
    state = _read_json(state_path)
    hits = [tool for tool in _read_json(INDEX_PATH).get("tools") or []
            if tool["name"] not in state and any(_word_hit(word, prompt.lower()) for word in tool.get("words") or [])][:3]
    if not hits:
        return None
    _write_json(state_path, {**state, **{tool["name"]: True for tool in hits}})
    return "Tool for this work (one-chat-kit): " + "; ".join(f"{tool['name']} = {tool['summary']} -> `{tool['run']}`" for tool in hits) + ". Use it instead of making a new one."


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = payload.get("hook_event_name") or "UserPromptSubmit"
    # A run another program of the kit started (an answer from recall.py ask, the watcher) is not a chat.
    if os.environ.get("ONE_CHAT_KIT_WORKER") or os.environ.get("ONE_CHAT_WATCHING"):
        return 0
    parts = [REMINDER]
    if os.environ.get("MAIN_AGENT_HOOK_OFF") != "1":
        _kick_reindex_if_stale(_read_json(INDEX_PATH))
        for look in (tool_context, meta_context):
            try:
                extra = look(payload)
            except Exception:
                extra = None
            if extra:
                parts.insert(0, extra)
    context = "\n\n".join(parts)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
