#!/usr/bin/env python3
"""recall: 過去の会話を検索するCLI

Claude Code と Codex の会話の記録（このパソコンの中のファイル）から、言葉で探して、前後のやり取りを読む。
記録は外に送らない。

  recall.py search "3Dデモ"          短い一覧を出す（AIが最初に見るのはこれだけ）
  recall.py show 123 --around 4      その前後だけを読む
"""
import argparse
import json
import os
import re
import sqlite3
from pathlib import Path

HOME = Path.home()
DB = Path(os.environ.get("ONE_CHAT_KIT_DATA", HOME / ".local/share/one-chat-kit")) / "recall.db"
CLAUDE = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude")) / "projects"
CODEX = Path(os.environ.get("CODEX_HOME", HOME / ".codex")) / "sessions"
# 鍵やパスワードらしい文字は、索引に入れる前に伏せる（完全ではない。大事な鍵は会話に貼らないこと）
SECRET = re.compile(
    r"(?:sk|pk|ghp|gho|xox[abp]|AKIA|AIza)[-_A-Za-z0-9]{12,}"
    r"|(?i:(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*)\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def text_of(content):
    """人とAIの言葉だけを取り出す。コマンドの出力やファイルの中身は、長くて検索の邪魔になるので入れない。"""
    if isinstance(content, str):
        return content
    parts = [c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") in ("text", "input_text", "output_text")]
    return "\n".join(parts)


def message(row):
    """1行の記録から (誰が, 言葉, いつ)。会話でない行は None。"""
    if row.get("type") in ("user", "assistant") and not row.get("isSidechain"):   # Claude Code
        who, body = row["type"], text_of((row.get("message") or {}).get("content"))
    elif row.get("type") == "response_item" and (row.get("payload") or {}).get("type") == "message":   # Codex
        who, body = row["payload"].get("role"), text_of(row["payload"].get("content"))
    else:
        return None
    body = SECRET.sub("［伏せ字］", body).strip()
    return (who, body, row.get("timestamp", "")) if who in ("user", "assistant") and body else None


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(DB)
    os.chmod(DB, 0o600)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, done INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS says (id INTEGER PRIMARY KEY, file TEXT, who TEXT, at TEXT, body TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(body, content='says', content_rowid='id', tokenize='trigram');""")
    return db


def refresh(db):
    """前回の続きから読む。会話の途中でも、終わった行だけを足していく。"""
    for path in [*CLAUDE.rglob("*.jsonl"), *CODEX.rglob("*.jsonl")]:
        found = db.execute("SELECT done FROM files WHERE path = ?", (str(path),)).fetchone()
        done = found[0] if found else 0
        try:
            if path.stat().st_size <= done:
                continue
            with open(path, "rb") as f:
                f.seek(done)
                for line in f:
                    if not line.endswith(b"\n"):
                        break
                    done += len(line)
                    try:
                        said = message(json.loads(line))
                    except (ValueError, AttributeError, TypeError):
                        continue   # 記録の形は版によって変わる。読めない行は飛ばす
                    if said:
                        row = db.execute("INSERT INTO says (file, who, body, at) VALUES (?,?,?,?)", (str(path), *said))
                        db.execute("INSERT INTO words (rowid, body) VALUES (?,?)", (row.lastrowid, said[1]))
        except OSError:
            continue
        db.execute("INSERT INTO files VALUES (?,?) ON CONFLICT(path) DO UPDATE SET done = excluded.done", (str(path), done))
        db.commit()


def search(db, query, limit):
    terms = query.split()
    long = [t for t in terms if len(t) >= 3]      # 3文字以上は索引で、短い言葉はそのまま探す
    where, values = [], []
    if long:
        where.append("id IN (SELECT rowid FROM words WHERE words MATCH ?)")
        values.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in long))
    for t in terms:
        if len(t) < 3:
            where.append("instr(body, ?) > 0")
            values.append(t)
    rows = db.execute(f"SELECT id, who, at, body FROM says WHERE {' AND '.join(where)} ORDER BY at DESC LIMIT ?", (*values, limit))
    for number, who, at, body in rows:
        start = max(0, body.lower().find(terms[0].lower()) - 40)
        yield f"{number}\t{at[:10]}\t{'人' if who == 'user' else 'AI'}\t{' '.join(body[start:start + 160].split())}"


def show(db, number, around):
    row = db.execute("SELECT file FROM says WHERE id = ?", (number,)).fetchone()
    if not row:
        raise SystemExit(f"{number} 番の記録はありません")
    before = db.execute("SELECT id FROM says WHERE file = ? AND id < ? ORDER BY id DESC LIMIT ?", (row[0], number, around)).fetchall()
    first = before[-1][0] if before else number
    for i, who, at, body in db.execute("SELECT id, who, at, body FROM says WHERE file = ? AND id >= ? ORDER BY id LIMIT ?",
                                       (row[0], first, len(before) + 1 + around)):
        yield f"--- {i} {at[:16]} {'人' if who == 'user' else 'AI'}\n{body[:1500]}"


def main():
    parser = argparse.ArgumentParser(description="過去の会話を検索する")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("search", help="言葉で探す（空白で区切ると、全部を含むもの）")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=8)
    w = sub.add_parser("show", help="番号の前後のやり取りを読む")
    w.add_argument("number", type=int)
    w.add_argument("--around", type=int, default=3)
    args = parser.parse_args()
    db = connect()
    refresh(db)
    if args.command == "search" and not args.query.split():
        raise SystemExit("探す言葉を書いてください")
    lines = list(search(db, args.query, args.limit) if args.command == "search" else show(db, args.number, args.around))
    print("\n".join(lines) or "見つかりませんでした。言葉を変えて探してください")


if __name__ == "__main__":
    main()
