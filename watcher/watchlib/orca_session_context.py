"""Verify an Orca session's physical workspace separately from its project cwd.

A CLI can start in an Orca workspace and later work in another repository. Only
its exact CLI transcript plus the live writable-owner pane can establish that
workspace; a repository path, inherited handle or window title cannot.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Mapping, Optional


def _absolute_path(value) -> Optional[Path]:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        return None
    return Path(value).resolve()


def workspace_verified(frame: Mapping, thread_id: str, execution_cwd: str,
                       live_owner: Optional[Mapping],
                       transcript_lookup: Callable[[], Optional[Path]]) -> bool:
    """Accept a changed project cwd only with exact thread + owner + source proof.

    The caller separately verifies live thread identity and terminal health. The
    matching-cwd case preserves that existing verification contract. Cross-cwd
    verification additionally requires a main CLI transcript and the same live
    writable-owner handle/pane, including on hosts exposing terminal.threadId.
    """
    try:
        physical = _absolute_path(frame.get("worktreePath"))
        configured = _absolute_path(execution_cwd)
        if physical is None or configured is None:
            return False
        if physical == configured:
            return True
        tab, leaf = frame.get("tabId"), frame.get("leafId")
        if (not live_owner or not tab or not leaf
                or live_owner.get("handle") != frame.get("handle")
                or live_owner.get("pane") != f"{tab}:{leaf}"):
            return False
        path = transcript_lookup()
        if path is None:
            return False
        with path.open() as stream:
            record = json.loads(stream.readline())
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            return False
        meta = record.get("payload")
        if (not isinstance(meta, dict) or meta.get("id") != thread_id
                or meta.get("source") != "cli"):
            return False
        source_cwd = _absolute_path(meta.get("cwd"))
        return source_cwd is not None and physical == source_cwd
    except (OSError, ValueError, TypeError, AttributeError):
        return False
