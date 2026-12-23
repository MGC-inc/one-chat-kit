#!/usr/bin/env python3
"""Replay your own real first prompts through the main-agent lookup and show who each chat would get.

Read-only. Uses the live hook's own matching code and the live index, so the result is what a new
chat would be told today. Use it before and after changing an agent's words.

  toolbox.py routing [--days 21] [--agent SLUG] [--samples 6] [--prompt "text" [--cwd DIR]]
"""
import argparse
import collections
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "recall")]

import lookup_hook as hook  # noqa: E402
from kit_config import load_registry  # noqa: E402


def first_prompts(days):
    path = Path(load_registry()["conversation_index"]["db_path"])
    if not path.exists():
        raise SystemExit("先に recall.py search を一度動かして、会話の索引を作ってください")
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    since = int(time.time()) - days * 86400
    rows = db.execute(
        """select session_id, cwd, content, min(timestamp_epoch) from convo_entries
           where kind='user' and timestamp_epoch >= ? and length(content) >= 8
           group by session_id""",
        (since,),
    ).fetchall()
    out = []
    for session, cwd, content, _ in rows:
        cwd, content = cwd or "", content or ""
        if "/one-chat-kit/agents/" in cwd:
            continue  # agent runs (same rule as the hook)
        head = content[:600]
        if "## 任せること" in head or head.lstrip().startswith(("You are ", "#", "<", "[")):
            continue
        out.append((session, cwd, content))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--agent")
    ap.add_argument("--samples", type=int, default=6)
    ap.add_argument("--prompt")
    ap.add_argument("--cwd", default=str(Path.home()))
    args = ap.parse_args(argv)
    index = hook._read_json(hook.INDEX_PATH) or {}
    if args.prompt:
        for row in hook.pick(index, args.cwd, args.prompt.lower()):  # the hook matches on lower-cased text
            print(f"{row['slug']}  ({row['kind']}; cwd={bool(row['cwd'])}; words={row['hits']})")
        return 0
    chats = first_prompts(args.days)
    named, none = collections.defaultdict(list), []
    for session, cwd, text in chats:
        got = hook.pick(index, cwd, text.lower())
        if not got:
            none.append((session, text))
        for row in got:
            named[row["slug"]].append((session, row["hits"], bool(row["cwd"]), text))
    print(f"{len(chats)} chats in {args.days} days; {len(none)} get no main agent")
    for slug in sorted(named, key=lambda s: -len(named[s])):
        if args.agent and slug != args.agent:
            continue
        rows = named[slug]
        words = collections.Counter(w for _, hits, _, _ in rows for w in hits)
        print(f"\n{slug}: {len(rows)} chats; by folder {sum(1 for r in rows if r[2])}; words {dict(words.most_common(8))}")
        for session, hits, by_cwd, text in rows[: args.samples]:
            print(f"   {session[:8]} {hits}: {' '.join(text.split())[:110]}")
    if not args.agent:
        print("\nno agent (samples):")
        for session, text in none[: args.samples * 2]:
            print(f"   {session[:8]}: {' '.join(text.split())[:110]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
