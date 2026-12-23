"""Reuse a transcript parse until the file actually changes.

Each live watcher re-parsed its whole transcript (up to ~50MB) several times every
4 s poll, even while the session sat idle: 13 watchers held 10-20% CPU each and the
Mac's load was ~85. Only parsing is cached. Every time-based
check (quiet, idle exit, stall, follow-up, liveness) still runs on every pass.

The key is the file's identity and change stamps (inode, size, mtime_ns, ctime_ns):
appends, rewrites, compaction into a new file and even `os.utime` all miss the cache,
so a stale answer needs an unchanged file. One entry per (function, path, args).
"""
from __future__ import annotations

import copy
import functools
import os
from pathlib import Path
from typing import Any, Callable, Optional

_MAX = 256
_memo: dict = {}
stats = {"hits": 0, "misses": 0}


def file_key(path: Any) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def cached(path: Any, name: str, args: tuple, compute: Callable[[], Any], mutable: bool = True) -> Any:
    """compute() once per file version. Callers get a deep copy (they may mutate it) unless the
    value is immutable (mutable=False: tuples of strings), where copying 100k events costs a parse."""
    stamp = file_key(path) if path else None
    if stamp is None:  # missing file: never cache, let compute() decide what that means
        return compute()
    slot = (name, str(Path(path)), args)
    hit = _memo.get(slot)
    if hit and hit[0] == stamp:
        stats["hits"] += 1
        return copy.deepcopy(hit[1]) if mutable else hit[1]
    stats["misses"] += 1
    value = compute()
    if len(_memo) >= _MAX and slot not in _memo:
        _memo.pop(next(iter(_memo)))
    _memo[slot] = (stamp, value)
    return copy.deepcopy(value) if mutable else value


def per_file(path_arg: int = 1, mutable: bool = True) -> Callable:
    """Decorator: memoise f(*args) on the file at args[path_arg]; other args join the key."""
    def wrap(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def inner(*args: Any, **kw: Any) -> Any:
            path = args[path_arg] if len(args) > path_arg else None
            rest = tuple(a for i, a in enumerate(args) if i != path_arg) + tuple(sorted(kw.items()))
            try:
                hash(rest)
            except TypeError:
                return fn(*args, **kw)
            return cached(path, fn.__qualname__, rest, lambda: fn(*args, **kw), mutable)
        inner.uncached = fn  # type: ignore[attr-defined]
        return inner
    return wrap


def clear() -> None:
    _memo.clear()
