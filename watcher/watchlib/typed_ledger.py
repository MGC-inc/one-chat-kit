"""What the officer typed into a chat, so its own words never count as the user's.

Typed delivery carries no `[nudge] KIND` heading. The prefix used to be how the
watcher told its own messages from the user's. Instead, every typed text's normalized hash is
appended here before it is typed; a user record whose normalized text matches is the officer's.
Only hashes are kept (sent.log already holds the text). The prefix check stays for old transcripts
and for relay/peer fallback messages, which still carry the heading.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Iterable, Optional

from . import transcript_cache


def normalize(text: str) -> str:
    """Whitespace-insensitive: terminals and transcripts re-wrap and trim pasted text."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def key(text: str) -> str:
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()[:32]


def record(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps({"at": time.time(), "key": key(text), "chars": len(text)}) + "\n")


def keys(path: Optional[Path]) -> frozenset:
    def load() -> frozenset:
        found = set()
        for line in Path(path).read_text(errors="replace").splitlines():
            try:
                found.add(json.loads(line)["key"])
            except (ValueError, KeyError, TypeError):
                continue
        return frozenset(found)
    if not path or not Path(path).exists():
        return frozenset()
    return transcript_cache.cached(path, "typed_keys", (), load, mutable=False)


_CROSS = re.compile(r'<cross-session-message\b([^>]*)>\n?(.*?)\n?</cross-session-message>', re.S)


# Claude Code files a long typed text as `<pasted_content id="...">text</pasted_content id="...">`, so the hash of the
# whole record never matched and every such message counted as the user's (each one re-locked the handover page).
_PASTED = re.compile(r'\s*(?:\(mid-turn\)\s*)?<pasted_content\b[^>]*>\n?(.*?)\n?</pasted_content\b[^>]*>\s*$', re.S)


def is_own(text: str, prefix: str = "", own: Iterable[str] = (), anywhere: bool = True) -> bool:
    """The officer's own message: carries its old `[slug]` prefix (old transcripts), is a text it
    sent (ledger hash), or arrived through its relay (`<cross-session-message from-name="slug-for-...">`,
    whose inner text is hashed too: Claude wraps relayed and peer-sent messages in that envelope).
    anywhere=False: the prefix must lead the text."""
    text = str(text or "")
    if prefix and (prefix in text if anywhere else text.lstrip().startswith(prefix)):
        return True
    slug = prefix.strip("[]") if prefix else ""
    for attrs, inner in _CROSS.findall(text):
        if slug and re.search(r'from-name="' + re.escape(slug) + r'-for-', attrs):
            return True
        if own and key(inner) in own:
            return True
    pasted = _PASTED.fullmatch(text)
    if pasted and own and key(pasted.group(1)) in own:
        return True
    return bool(own) and key(text) in own
