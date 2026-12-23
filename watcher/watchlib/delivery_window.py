"""One supporting-officer message per main-session action window.

Tool activity and acknowledgement are not completion. The session gets until its
next completed turn to act; a genuinely newer user instruction can reopen review.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path

from . import transcript_cache


def _timestamp(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError):
        return 0.0


@transcript_cache.per_file(1)
def latest_completed_window(host, path):
    """Return the last actual completion, even while the next turn is active.

    IDs/timestamps survive transcript compaction; line numbers and file mtimes do
    not. Missing timestamps are explicit (0) rather than invented delivery times.
    """
    latest = {'id': 'no-completed-turn', 'ended_at': 0.0}
    if not path:
        return latest
    path = Path(path)
    if not path.exists():
        return latest
    with path.open(errors='replace') as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get('isSidechain'):
                continue
            body = record.get('payload' if host == 'codex' else 'message') or {}
            if not isinstance(body, dict):
                continue
            if host == 'codex':
                completed = record.get('type') == 'event_msg' and body.get('type') == 'task_complete'
                identity = body.get('turn_id')
            else:
                completed = record.get('type') == 'assistant' and body.get('stop_reason') == 'end_turn'
                identity = record.get('uuid') or body.get('id')
            if not completed:
                continue
            stamp = record.get('timestamp') or body.get('timestamp')
            identity = str(identity or stamp or hashlib.sha256(line.encode()).hexdigest()[:20])
            # A real provider turn ID remains stable when old preceding lines disappear.
            latest = {'id': identity, 'ended_at': _timestamp(stamp)}
    return latest


def catchup_active(last_delivery, window, users, user_signal_at=0):
    """True until completion, unless a later genuine user instruction reopens it.

    New sends store window=<window id> and users=<genuine user count>. Legacy
    records use delivery time versus actual completion time. Acknowledgement does
    not lift catch-up and no amount of elapsed clock time does so on its own.
    """
    if not isinstance(last_delivery, dict) or not last_delivery:
        return False
    try:
        sent_at = float(last_delivery.get('at', last_delivery.get('sent_at', 0)) or 0)
        signal_at = float(user_signal_at or 0)
    except (TypeError, ValueError):
        return False
    if signal_at > sent_at:
        return False
    previous_users = last_delivery.get('users', last_delivery.get('users_seen'))
    if previous_users is not None and users is not None:
        try:
            if int(users) > int(previous_users):
                return False
        except (TypeError, ValueError):
            pass
    previous = last_delivery.get('window', last_delivery.get('review_window'))
    if isinstance(previous, dict):
        previous = previous.get('id')
    if previous is not None:
        return previous == window.get('id')
    return sent_at > float(window.get('ended_at') or 0)
