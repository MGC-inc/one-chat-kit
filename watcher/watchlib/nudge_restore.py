"""Bring Nudge back when it stopped without the user asking, and say so when it cannot.

A restart of the computer or of the chat can end the watcher. Neither used to bring it back or say anything.
No imports beyond the standard library: a per-prompt hook may run this on its own.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional, Tuple

# Stops the user did not ask for. Anything else ("turned off by the user", "the work is done", a transcript that
# never appeared, consent gone) stays stopped. An idle stop stays stopped too.
RESTORABLE = ("the chat was exited", "the claude session has ended", "stopped (sigterm)", "crashed")
RESTORE_LIMIT = 3
RESTORE_WINDOW_S = 3600
OFF_PROMPT = re.compile(r"\s*(?:[/$]\s*|<command-name>/)nudge(?:[-\s]+)(?:off|detach|stop|pause)\b", re.I)


def is_restorable(reason: Optional[str]) -> bool:
    text = str(reason or "").strip().lower()
    return not text or text.startswith(RESTORABLE)


def plan(state: Dict[str, Any], alive: bool, now: Optional[float] = None) -> Tuple[str, str]:
    """(action, why): alive, off, looping or restart. Consent itself is still checked by attach."""
    reason = str(state.get("detached_reason") or "")
    if alive:
        return "alive", ""
    if state.get("paused"):
        return "off", "paused"
    if not is_restorable(reason):
        return "off", reason
    when = time.time() if now is None else now
    recent = [t for t in state.get("restores") or [] if when - float(t) < RESTORE_WINDOW_S]
    why = reason or "the watcher process is gone (machine restart or hard kill)"
    if len(recent) >= RESTORE_LIMIT:
        return "looping", why
    return "restart", why


def turning_off(prompt: Any) -> bool:
    """The prompt that triggered the check is itself /nudge off: do not start what it is about to stop."""
    return bool(OFF_PROMPT.match(str(prompt or "")))


def note_restore(state: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    when = time.time() if now is None else now
    state["restores"] = [t for t in state.get("restores") or [] if when - float(t) < RESTORE_WINDOW_S] + [when]
    return state
