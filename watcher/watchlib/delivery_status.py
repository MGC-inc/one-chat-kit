"""Session-bound delivery timestamps, independent of transcript interpretation.

A queued message has not been sent. Successful transport is not proof of reading;
only an explicit acknowledgement sets acknowledged_at. Consumers must not escalate
against an item merely because its queue time or unacknowledged age increased.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import uuid


class DeliveryLedger:
    """Atomic sidecar for one officer attached to one exact host session."""

    def __init__(self, path, *, host, session, slug="nudge"):
        self.path = Path(path)
        self.identity = {"host": str(host), "session": str(session), "slug": str(slug)}
        if not all(self.identity.values()):
            raise ValueError("Delivery ledger requires an exact host, session and slug")

    def _load(self):
        if not self.path.exists():
            return {"version": 1, **self.identity, "items": []}
        value = json.loads(self.path.read_text())
        if not isinstance(value, dict) or any(value.get(k) != v for k, v in self.identity.items()):
            raise ValueError("Delivery ledger belongs to another attachment")
        if value.get("version") != 1 or not isinstance(value.get("items"), list):
            raise ValueError("Invalid delivery ledger")
        return value

    @contextmanager
    def _locked(self, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_name(self.path.name + ".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            value = self._load()
            yield value
            if write:
                fd, name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
                try:
                    with os.fdopen(fd, "w") as out:
                        json.dump(value, out, ensure_ascii=False, indent=2)
                        out.write("\n")
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(name, self.path)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)

    @staticmethod
    def _now(now):
        return time.time() if now is None else float(now)

    @staticmethod
    def _find(value, identity):
        row = next((r for r in value["items"] if r["id"] == identity), None)
        if row is None:
            raise ValueError(f"Unknown delivery request: {identity}")
        return row

    @classmethod
    def _root(cls, value, identity):
        row, seen = cls._find(value, identity), set()
        while row.get("merged_into"):
            if row["id"] in seen:
                raise ValueError("Delivery merge cycle")
            seen.add(row["id"])
            row = cls._find(value, row["merged_into"])
        return row

    def queue(self, kind, text, *, key=None, now=None):
        """Coalesce updated unsent advice by key; preserve its first queue time."""
        at = self._now(now)
        with self._locked(write=True) as value:
            row = next((r for r in value["items"] if key is not None and r.get("key") == key
                        and r["state"] == "queued" and not r.get("merged_into")), None)
            if row is None:
                row = {"id": uuid.uuid4().hex[:12], "kind": str(kind), "text": str(text),
                       "state": "queued", "queued_at": at, "sent_at": None,
                       "acknowledged_at": None, "key": key, "merged_ids": []}
                value["items"].append(row)
            elif row["text"] != str(text) or row["kind"] != str(kind):
                row.update(kind=str(kind), text=str(text), updated_at=at)
            return dict(row)

    def pending(self):
        with self._locked() as value:
            return [dict(r) for r in value["items"] if r["state"] == "queued" and not r.get("merged_into")]

    def coalesce(self, ids, *, kind=None, text=None, now=None):
        """Keep the first ID as carrier and retain every constituent request ID."""
        identities = list(dict.fromkeys(ids))
        if not identities:
            raise ValueError("No delivery requests to combine")
        with self._locked(write=True) as value:
            roots = []
            for identity in identities:
                root = self._root(value, identity)
                if root["state"] != "queued":
                    raise ValueError("Cannot combine an already sent delivery")
                if root not in roots:
                    roots.append(root)
            carrier = roots[0]
            if text is None:
                text = "\n\n".join(r["text"] for r in roots)
            carrier["text"] = str(text)
            if kind is not None:
                carrier["kind"] = str(kind)
            for row in roots[1:]:
                row.update(state="merged", merged_into=carrier["id"])
                carrier["merged_ids"] = list(dict.fromkeys(carrier["merged_ids"] + [row["id"]] + row.get("merged_ids", [])))
            carrier["updated_at"] = self._now(now)
            return dict(carrier)

    def mark_sent(self, identity, *, now=None, transport=None):
        """Call only after confirmed transport; retry calls keep first sent_at."""
        with self._locked(write=True) as value:
            row = self._root(value, identity)
            if row.get("sent_at") is None:
                row.update(state="sent", sent_at=self._now(now))
                if transport:
                    row["transport"] = str(transport)
            return dict(row)

    def prepare_listener(self, identity, wire_text, *, window, users):
        """Store transport-ready text without claiming that the listener emitted it."""
        with self._locked(write=True) as value:
            row = self._root(value, identity)
            if row["state"] != "queued":
                raise ValueError("Listener payload must still be queued")
            row.update(wire_text=str(wire_text), window=window, users=users)
            return dict(row)

    def mark_unconfirmed(self, identity, *, reason, now=None):
        """Transport may have accepted input: retain uncertainty and never replay it blindly."""
        with self._locked(write=True) as value:
            row = self._root(value, identity)
            if row.get("sent_at") is None:
                row.update(state="unconfirmed", attempted_at=self._now(now), delivery_uncertainty=str(reason))
            return dict(row)

    def supersede(self, identities, *, reason, now=None):
        """Record that a fresh review discarded unsent advice; preserve its history."""
        with self._locked(write=True) as value:
            roots = [self._root(value, identity) for identity in identities]
            if any(row["state"] != "queued" for row in roots):
                raise ValueError("Only unsent advice can be superseded")
            for row in roots:
                row.update(state="superseded", superseded_at=self._now(now), superseded_reason=str(reason))

    def acknowledge(self, identity, *, now=None):
        """Explicit main-session acknowledgement, never inferred from delivery."""
        with self._locked(write=True) as value:
            row = self._root(value, identity)
            if row.get("sent_at") is None:
                raise ValueError("Cannot acknowledge an unsent delivery")
            if row.get("acknowledged_at") is None:
                row.update(state="acknowledged", acknowledged_at=max(row["sent_at"], self._now(now)),
                           acknowledgement="explicit_agent_ack")
            return dict(row)

    def snapshot(self, *, now=None):
        """Read timestamps and durations directly; does not read the chat log."""
        at = self._now(now)
        with self._locked() as value:
            rows = []
            for item in value["items"]:
                root = self._root(value, item["id"])
                row = dict(item)
                row.update(state=root["state"], delivery_id=root["id"], sent_at=root.get("sent_at"),
                           acknowledged_at=root.get("acknowledged_at"),
                           acknowledgement=root.get("acknowledgement"))
                for name in ("queued", "sent", "acknowledged"):
                    stamp = row.get(name + "_at")
                    row[name + "_age_seconds"] = None if stamp is None else max(0, round(at - stamp, 3))
                rows.append(row)
            return {"version": 1, **self.identity, "now": at, "items": rows}


def _when(stamp, age):
    if stamp is None:
        return "unknown"
    when = datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return f"{when} ({int(age)}s ago)"


def format_status(snapshot):
    lines = [f"{snapshot['slug']} delivery status — {snapshot['host']}:{snapshot['session']}",
             "Acknowledged/read means explicit agent acknowledgement; delivery alone does not prove reading."]
    for row in snapshot["items"]:
        alias = f" → {row['delivery_id']}" if row["id"] != row["delivery_id"] else ""
        lines.append(f"{row['id']}{alias} [{row['state']}] {row['kind']} | queued {_when(row['queued_at'], row['queued_age_seconds'])}"
                     f" | sent {_when(row['sent_at'], row['sent_age_seconds'])}"
                     f" | acknowledged {_when(row['acknowledged_at'], row['acknowledged_age_seconds'])}")
    if not snapshot["items"]:
        lines.append("No delivery requests recorded.")
    return "\n".join(lines)


def review_context(snapshot):
    """Compact lifecycle facts for Nudge: never treat queue age as being ignored."""
    roots = [r for r in snapshot["items"] if r["id"] == r["delivery_id"]]
    lines = ["DELIVERY LIFECYCLE (ledger timestamps, not an inference from the chat):",
             "Queued is NOT sent. Sent is NOT read. Do not escalate for queued or unacknowledged advice; give the main session time to act. No reply is not proof of ignoring you."]
    for row in roots[-8:]:
        lines.append(f"{row['id']}: {row['state']}; queued {int(row['queued_age_seconds'])}s ago; "
                     f"sent {('unknown' if row['sent_age_seconds'] is None else str(int(row['sent_age_seconds']))+'s ago')}; "
                     f"explicit acknowledgement {('unknown' if row['acknowledged_age_seconds'] is None else str(int(row['acknowledged_age_seconds']))+'s ago')}")
    if not roots:
        lines.append("No queued/sent/acknowledged requests recorded.")
    return "\n".join(lines)
