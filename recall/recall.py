#!/usr/bin/env python3
"""recall: 過去の会話を検索するCLI

Claude Code と Codex の会話の記録（このパソコンの中のファイル）から、言葉や意味で探して、前後のやり取りを読む。
探すだけなら、何も外に送らない。ask だけは、見つけた会話の抜き書きを、自分のログイン済みの claude か codex に渡す。

  recall.py search "3Dデモ"          短い一覧を出す（AIが最初に見るのはこれだけ）
  recall.py show 123 --around 4      その前後だけを読む
  recall.py ask "見積もりの単価は、前にどう決めた？" --range last-7-days    関係する会話を集めて、答えと出どころを出す
  recall.py knowledge add ~/notes --source notes                            メモや資料のフォルダも探せるようにする

ここは入口だけ。中身は同じフォルダの search_agent_convos.py（探す）、agent_convo_index.py（索引）、
agent_context.py（答える）、agent_knowledge_index.py（資料）にある。
"""
import argparse
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_convo_index as index  # noqa: E402
import search_agent_convos as finder  # noqa: E402
from kit_config import load_registry, ollama_ready  # noqa: E402

# 引数をそのまま中身のプログラムに渡すもの。使い方は recall.py <名前> --help
PASS = {
    "fetch": "番号の前後を、考えた跡（--thinking）や会話まるごと（--full）まで読む",
    "ask": "質問に、過去の会話から答える（自分の claude か codex を使う）",
    "summarize": "期間や話題でまとめを作る（AIなし。--llm で AI を使う）",
    "retrieve": "ask が使う材料だけを出す",
    "cache": "まとめの作り置き（cache warm / cache status）",
    "full-search": "絞り込みや並べ方を全部指定できる検索（--provider --semantic --hybrid --json など）",
    "index": "索引を作り直す（--vectors で、意味で探すための準備もする）",
    "knowledge": "資料を足す（add）、資料だけを探す（search）",
    "snapshot": "選んだ会話だけを、別のパソコンで探せる1つのファイルに書き出す（export / validate / search）",
}


def run(module, *argv):
    """中身のプログラムを、それだけで動かしたときと同じように動かす。"""
    sys.argv = [f"recall.py {module.__name__}", *argv]
    return module.main() or 0


def database():
    path = finder.load_index_config(load_registry())["db_path"]
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def search(args):
    config = finder.load_index_config(load_registry())
    query = " ".join(args.query.split())
    if not query:
        raise SystemExit("探す言葉を書いてください")
    if args.semantic and not ollama_ready(config["ollama_url"]):
        print("Ollama が動いていないので、言葉だけで探します（README の「意味で探す」を見てください）", file=sys.stderr)
    db = database()
    try:
        matches = finder.search_database(db, query, provider=args.provider, include_assistant=True, limit=args.limit * 4, semantic=args.semantic,
                                         text_only=not args.semantic, index_config=config, exclude_sessions=index.current_session_ids())
        lines, seen = [], set()
        for match in matches:
            row = db.execute("SELECT role, content, session_id FROM convo_entries WHERE id = ?", (match.entry_id,)).fetchone()
            # 同じ発言が、題名・最後の依頼・本文として何度も入っていることがある
            if (row["session_id"], row["content"]) in seen:
                continue
            seen.add((row["session_id"], row["content"]))
            low = row["content"].lower()
            found = [low.find(word.lower()) for word in [query, *query.split()] if word.lower() in low]
            start = max(0, (found[0] if found else 0) - 40)
            lines.append(f"{match.entry_id}\t{match.timestamp[:10]}\t{'AI' if row['role'] == 'assistant' else '人'}\t{row['content'][start:start + 160]}")
        return lines[:args.limit]
    finally:
        db.close()


def show(args):
    db = database()
    try:
        row = db.execute("SELECT session_id, file_path FROM convo_entries WHERE id = ?", (args.number,)).fetchone()
        if not row:
            raise SystemExit(f"{args.number} 番の記録はありません")
        same = "FROM convo_entries WHERE session_id = ? AND file_path = ?"
        before = db.execute(f"SELECT id {same} AND id < ? ORDER BY id DESC LIMIT ?", (*row, args.number, args.around)).fetchall()
        first = before[-1]["id"] if before else args.number
        rows = db.execute(f"SELECT id, role, timestamp, content {same} AND id >= ? ORDER BY id LIMIT ?", (*row, first, len(before) + 1 + args.around))
        return [f"--- {r['id']} {(r['timestamp'] or '')[:16]} {'AI' if r['role'] == 'assistant' else '人'}\n{r['content']}" for r in rows]
    finally:
        db.close()


def passed(command, rest):
    """PASS にある命令。"""
    if command == "fetch":
        return finder.run_fetch_cmd(rest)
    if command == "full-search":
        return run(finder, *rest)
    if command == "index":
        vectors = "--vectors" in rest
        rest = [word for word in rest if word != "--vectors"]
        if vectors and not {"-h", "--help"} & set(rest):
            if not ollama_ready(index.load_index_config(load_registry())["ollama_url"]):
                raise SystemExit("Ollama が動いていません。README の「意味で探す」の手順で入れてから、もう一度どうぞ")
            rest += ["--embed-messages", "--backfill-vectors"]
        elif not {"--embed-messages", "--backfill-vectors"} & set(rest):
            rest += ["--no-vectors"]
        if {"-h", "--help", "--print-roots"} & set(rest):
            return run(index, *rest)
        with index.index_lock():
            return run(index, *rest)
    if command == "knowledge":
        import agent_knowledge_index
        import search_agent_knowledge

        if rest[:1] == ["search"]:
            return run(search_agent_knowledge, *rest[1:])
        if rest[:1] != ["add"] or len(rest) < 2 or rest[1].startswith("-"):
            raise SystemExit("使い方: recall.py knowledge add <フォルダか .jsonl> [--source 名前]\n        recall.py knowledge search <言葉>")
        place = Path(rest[1]).expanduser()
        if not place.exists():
            raise SystemExit(f"{place} がありません")
        vectors = [] if ollama_ready(index.load_index_config(load_registry())["ollama_url"]) else ["--no-vectors"]
        return run(agent_knowledge_index, "--jsonl", str(place), *vectors, *rest[2:])
    if command == "snapshot":
        import agent_chat_snapshot

        return run(agent_chat_snapshot, *rest)
    import agent_context

    if command == "ask" and not any(word.split("=")[0] in {"--range", "--since", "--until"} for word in rest):
        rest = [*rest, "--range", "all"]    # 期間を書かなければ、全部の会話から
    return run(agent_context, command, *rest)


def main():
    parser = argparse.ArgumentParser(description="過去の会話を検索する")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("search", help="言葉で探す（空白で区切ると、全部を含むもの。なければ、どれかを含むもの）")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--provider", choices=["all", "claude", "codex"], default="all")
    s.add_argument("--semantic", action="store_true", help="言葉が違っても、意味の近いものを探す（Ollama が要る）")
    w = sub.add_parser("show", help="番号の前後のやり取りを読む")
    w.add_argument("number", type=int)
    w.add_argument("--around", type=int, default=3)
    for name, about in PASS.items():
        sub.add_parser(name, help=about, add_help=False)
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    rest = sys.argv[2:]
    if command in PASS:
        if command not in {"index", "snapshot", "cache"} and not {"-h", "--help"} & set(rest):
            index.refresh_changed()
        return passed(command, rest)
    args = parser.parse_args()
    if not index.refresh_changed():
        print("いま別の係が索引を更新しています。少し前までの記録から探します", file=sys.stderr)
    print("\n".join(search(args) if args.command == "search" else show(args)) or "見つかりませんでした。言葉を変えて探してください")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
