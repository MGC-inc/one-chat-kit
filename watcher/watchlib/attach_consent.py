"""Session-local, direct-user evidence for opting into a supporting officer."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import time

from . import transcript_cache


def control(text, slug):
    text = text.strip()
    name = re.escape(slug)
    command = re.fullmatch(rf"(?:[/$]|@\s*){name}(?:\s+([^\n]*))?", text, re.I)
    if not command:
        command = re.fullmatch(rf"\[\${name}\]\([^\n)]+\)(?:\s+([^\n]*))?", text, re.I)
    if command:
        return "off" if re.match(r"(?:off|detach|stop)\b", command[1] or "", re.I) else "on"
    # Claude's explicit slash-command envelope; never search an arbitrary document for a command.
    if text.startswith(("<command-name>", "<command-message>")):
        if re.search(rf"<command-name>/{name}</command-name>", text):
            args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
            return "off" if args and re.match(r"\s*(off|detach|stop)\b", args[1], re.I) else "on"
    if re.fullmatch(rf"(?:please\s+)?(?:attach|add|enable|start|turn on)\s+(?:the\s+)?{name}"
                    r"(?:\s+(?:to|for|in|on)\s+this\s+(?:session|chat|thread))?[.!\s]*", text, re.I):
        return "on"
    if re.fullmatch(rf"(?:please\s+)?(?:detach|remove|disable|stop|turn off)\s+(?:the\s+)?{name}"
                    r"(?:\s+(?:from|for|in|on)\s+this\s+(?:session|chat|thread))?[.!\s]*", text, re.I):
        return "off"
    return None


def timestamp(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


@transcript_cache.per_file(0)
def latest_control(path, host, session, slug):
    latest = None
    started = None
    if not path:
        return None
    for line in path.read_text(errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        payload = rec.get("payload", {})
        if host == "codex" and rec.get("type") == "session_meta":
            if payload.get("id", payload.get("session_id")) != session:
                return None
            started = timestamp(payload.get("timestamp"))
        when = timestamp(rec.get("timestamp"))
        if started and when and when < started:
            continue  # inherited pre-fork messages do not authorize this new session
        if host == "codex":
            if rec.get("type") != "response_item" or payload.get("type") != "message" or payload.get("role") != "user":
                continue
            content = payload.get("content", [])
        else:
            if rec.get("isSidechain") or rec.get("isMeta") or rec.get("sourceToolAssistantUUID"):
                continue
            if rec.get("sessionId") not in (None, session):
                continue
            queued = rec.get("attachment", {})
            if rec.get("type") == "attachment" and queued.get("type") == "queued_command":
                content = queued.get("prompt", "")
            elif rec.get("type") == "user":
                content = rec.get("message", {}).get("content", [])
            else:
                continue
        text = content if isinstance(content, str) else "\n".join(
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in ("text", "input_text"))
        action = control(text, slug)
        if action:
            latest = {"action": action, "event": hashlib.sha256(line.encode()).hexdigest(), "at": when}
    return latest


def authorize(path, host, session, slug, state):
    """Return a receipt or None. Persisted grants survive compaction, never cross sessions."""
    old = state.get("attach_consent", {})
    if old.get("host") != host or old.get("session") != session or old.get("slug") != slug:
        old = {}
    latest = latest_control(path, host, session, slug)
    if latest:
        if latest["action"] == "off":
            return None
        when = latest["at"] or (old.get("at") if old.get("event") == latest["event"] else None)
        revoked = state.get("consent_revoked_at", 0)
        if revoked and (not when or when <= revoked):
            return None
        return {"host": host, "session": session, "slug": slug,
                "event": latest["event"], "at": when or time.time()}
    if old.get("event") and old.get("at", 0) > state.get("consent_revoked_at", 0):
        return old
    return None
