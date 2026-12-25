#!/usr/bin/env python3
"""AIを呼ぶところを一つにまとめるCLI（ラッパー）

スクリプトやほかのAIから、いつも同じ書き方でAIに頼む。どのAIが答えるか、上限に当たったら次はだれか、
何をさせてよいかは、ここで決める。あなたの Claude Code と Codex のログインで動く（APIキーは使わない）。

  run    "頼みごと"          一回頼む。パイプで渡した文は、頼みごとの下に付く
  batch  <仕事.jsonl>        たくさん頼む。途中で止まっても、同じ命令で続きから。渡した数と返った数を必ず言う
  route                      今頼んだら、だれが答えるか
  runs                       これまでに頼んだ記録（いつ、だれが、何秒、どれだけ使ったか）
  reset                      「上限に当たったので休ませる」の印を消す

それぞれの付け足しは  python3 agent-call/agent_call.py run --help
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experts"))
from expertlib import router, settings  # noqa: E402

DATA = settings.DATA / "agent-call"
RUNS = DATA / "runs.jsonl"
KEPT = DATA / "kept.json"


class No(Exception):
    """頼む前に断る理由。間違った頼み方のまま、もっともらしい答えが返るほうが困る"""


def private(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600, exist_ok=True)
    return path


def note(result: Dict[str, Any], prompt: str, mode: str) -> None:
    """One line per call, on this computer only: enough to see what used up the week, without keeping the text itself."""
    last = (result.get("attempts") or [{}])[-1]
    usage = (last.get("metadata") or {}).get("usage") or {}
    read = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "prompt_tokens"))
    line = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": mode, "ok": result["status"] == "ok",
            "who": f"{last.get('provider')}:{last.get('model')}", "asked_first": "{provider}:{model}".format(**result["requested"]),
            "why_not": [f"{a['provider']}:{a['category']}" for a in result.get("attempts") or [] if a.get("status") != "ok"],
            "seconds": round(sum(a.get("duration_seconds") or 0 for a in result.get("attempts") or []), 1),
            "letters": len(prompt), "tokens_in": read or None, "tokens_out": usage.get("output_tokens") or usage.get("completion_tokens")}
    with private(RUNS).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def kept_session(name: str, cwd: Path) -> Dict[str, str]:
    """--keep NAME: the same conversation again, so that a long explanation is read once. Claude keeps it per folder."""
    table = json.loads(private(KEPT).read_text(encoding="utf-8") or "{}")
    key = f"{cwd}::{name}"
    if key in table:
        return {"ONE_CHAT_CLAUDE_RESUME": table[key]}
    return {"ONE_CHAT_CLAUDE_SESSION_ID": str(uuid.uuid4())}


def remember_session(name: str, cwd: Path, session: Dict[str, str]) -> None:
    new = session.get("ONE_CHAT_CLAUDE_SESSION_ID")
    if new:
        table = json.loads(private(KEPT).read_text(encoding="utf-8") or "{}")
        table[f"{cwd}::{name}"] = new
        KEPT.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")


def scope(args: argparse.Namespace) -> Dict[str, str]:
    if not (args.allow_read or args.allow_cmd):
        return {}
    if args.write or args.web:
        raise No("--allow-read と --allow-cmd は、--write や --web と一緒には使えません")
    folders = []
    for raw in args.allow_read or []:
        folder = Path(raw).expanduser().resolve()
        if not folder.is_dir():
            raise No(f"フォルダがありません: {raw}")
        if folder == Path(folder.anchor):
            raise No("パソコン全部を読ませることはできません。フォルダを一つ選んでください")
        folders.append(str(folder))
    for name in args.allow_cmd or []:
        if not router.ALLOW_CMD_PATTERN.match(name):
            raise No(f"命令の名前だけを書いてください: {name!r}")
    return {"ONE_CHAT_NO_TOOLS": "1", "ONE_CHAT_ALLOW_READ": json.dumps(folders), "ONE_CHAT_ALLOW_CMD": json.dumps(args.allow_cmd or [])}


def ask(prompt: str, args: argparse.Namespace) -> Dict[str, Any]:
    missing = [text for text in args.require or [] if text not in prompt]
    if missing:
        raise No(f"渡すはずの言葉が、頼みごとの中にありません: {' / '.join(missing)}")
    if args.no_tools and (args.write or args.web):
        raise No("--no-tools は、--write や --web と一緒には使えません")
    if args.schema and not Path(args.schema).is_file():
        raise No(f"答えの形のファイルがありません: {args.schema}")
    try:
        images = router.load_images(args.image)
    except ValueError as why:
        raise No(str(why))
    cwd = Path(args.cwd or os.getcwd()).expanduser().resolve()
    extra = scope(args)
    if args.lean:
        extra["ONE_CHAT_LEAN"] = "1"
    if args.no_tools:
        extra["ONE_CHAT_NO_TOOLS"] = "1"
    if args.schema:
        extra["ONE_CHAT_SCHEMA_FILE"] = str(Path(args.schema).expanduser().resolve())
    prefer, fallback, session = args.prefer, not args.no_fallback, {}
    if args.keep:   # a conversation cannot move to another AI half way
        session = kept_session(args.keep, cwd)
        prefer, fallback = prefer if (prefer or "").startswith("claude") else "claude", False
    result = router.run_with_router(prompt, mode=args.mode, prefer=prefer, cwd=cwd, timeout=args.timeout, force=args.force,
                                    write=args.write, web=args.web, allow_fallback=fallback, env_extra={**extra, **session} or None,
                                    images=images or None)
    if args.keep and result["status"] == "ok":
        remember_session(args.keep, cwd, session)
    note(result, prompt, args.mode)
    return result


def piped() -> str:
    return "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()


def run(args: argparse.Namespace) -> int:
    parts = [args.prompt or "", Path(args.file).expanduser().read_text(encoding="utf-8") if args.file else "", piped()]
    prompt = "\n\n".join(p.strip() for p in parts if p.strip())
    if not prompt:
        raise No('頼みごとが空です。例: run "この問い合わせを、予約・質問・苦情に分けて" < mail.txt')
    result = ask(prompt, args)
    if args.json:
        router.json_print(result)
    elif result["status"] == "ok":
        if result["fallback"]["used"]:
            print("[agent-call] {provider}:{model} が代わりに答えました".format(**result["actual"]), file=sys.stderr)
        print(result["output_text"])
    else:
        print(router.explain_failure(result), file=sys.stderr)
        if result.get("partial_text"):
            print(f"途中まで届いた文:\n{result['partial_text']}", file=sys.stderr)
    return 0 if result["status"] == "ok" else 1


def jobs_in(file: Path) -> List[Dict[str, str]]:
    """Each line: {"id": "...", "prompt": "..."}. A plain line of text is a job too, numbered from 1."""
    jobs = []
    for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            job = json.loads(line)
        except ValueError:
            job = line.strip()
        job = job if isinstance(job, dict) else {"prompt": str(job)}
        if not str(job.get("prompt") or "").strip():
            raise No(f"{number}行目に prompt がありません")
        jobs.append({"id": str(job.get("id") or number), "prompt": str(job["prompt"])})
    ids = [job["id"] for job in jobs]
    twice = sorted({i for i in ids if ids.count(i) > 1})
    if twice:
        raise No(f"同じ id が二回あります: {', '.join(twice[:5])}")
    return jobs


def batch(args: argparse.Namespace) -> int:
    file = Path(args.jobs).expanduser()
    if not file.is_file():
        raise No(f"ファイルがありません: {file}")
    if args.keep:
        raise No("batch は一件ずつ別に頼むので、--keep は使えません")
    jobs, out = jobs_in(file), Path(args.out).expanduser() if args.out else file.with_suffix(".answers.jsonl")
    done: Dict[str, Any] = {}
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("ok"):
                done[row["id"]] = row
    left = [job for job in jobs if job["id"] not in done]
    if done:
        print(f"前の続きから: {len(done)}件は済んでいます", file=sys.stderr)
    intro, stop = (args.prompt or "").strip(), []

    def one(job: Dict[str, str]) -> Optional[Dict[str, Any]]:
        if stop:
            return None
        result = ask(f"{intro}\n\n{job['prompt']}" if intro else job["prompt"], args)
        if result["status"] != "ok" and result["fallback"].get("reason") in router.COOLDOWN_CATEGORIES | {"binary_missing", "policy"}:
            stop.append(router.explain_failure(result))   # nobody left who can answer: asking a thousand times more helps nobody
        return {"id": job["id"], "ok": result["status"] == "ok", "answer": result.get("structured_output", result["output_text"]),
                "who": "{provider}:{model}".format(**result["actual"]) if result["actual"] else None,
                **({} if result["status"] == "ok" else {"why": router.explain_failure(result)})}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 4))) as pool, out.open("a", encoding="utf-8") as fh:
        for row in pool.map(one, left):
            if row:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
                if row["ok"]:
                    done[row["id"]] = row
    lost = [job["id"] for job in jobs if job["id"] not in done]
    print(f"渡した数 {len(jobs)}件、返ってきた数 {len(jobs) - len(lost)}件。答え: {out}")
    if lost:
        print(f"まだのもの: {', '.join(lost[:20])}{' …' if len(lost) > 20 else ''}。同じ命令で続きから始まります", file=sys.stderr)
    if stop:
        print(f"途中で止めました。{stop[0]}", file=sys.stderr)
    return 1 if lost else 0


def route(args: argparse.Namespace) -> int:
    first = True
    for candidate in router.candidates_for(args.mode, args.prefer):
        there, detail = router.provider_available(candidate.provider)
        rest = router.cooling_down(candidate)
        state = f"使えません（{detail}）" if not there else "休ませています（上限か混雑。10分で戻します）" if rest else "この人が答えます" if first else "控え"
        first = first and (not there or rest)
        print(f"{candidate.key:<18} {state}")
    return 0


def runs(args: argparse.Namespace) -> int:
    rows = [json.loads(line) for line in RUNS.read_text(encoding="utf-8").splitlines()] if RUNS.exists() else []
    if args.json:
        router.json_print(rows[-args.last:])
        return 0
    if not rows:
        print("まだ記録がありません")
        return 0
    for r in rows[-args.last:]:
        used = f"読ませた {r['tokens_in']:,} / 書かせた {r['tokens_out'] or 0:,}" if r.get("tokens_in") else f"{r['letters']:,}文字"
        print(f"{r['at']}  {'済' if r['ok'] else '失敗'}  {r['who']:<18} {r['seconds']:>6}秒  {used}{'  断られた: ' + ', '.join(r['why_not']) if r['why_not'] else ''}")
    by: Dict[str, List[int]] = {}
    for r in rows:
        total = by.setdefault(r["who"], [0, 0, 0])
        total[0] += 1
        total[1] += r.get("tokens_in") or 0
        total[2] += r.get("tokens_out") or 0
    print("\n全部で")
    for who, (count, read, wrote) in sorted(by.items(), key=lambda x: -x[1][1]):
        print(f"  {who:<18} {count:>5}回  読ませた {read:,} / 書かせた {wrote:,}トークン")
    return 0


def reset(args: argparse.Namespace) -> int:
    router.HEALTH_FILE.unlink(missing_ok=True)
    print("休ませる印を消しました")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="agent_call.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    who = argparse.ArgumentParser(add_help=False)
    who.add_argument("--mode", default="proper", choices=sorted(router.MODE_CANDIDATES), help="仕事の重さ。だれに頼むかの並びは settings.json で変えられる")
    who.add_argument("--prefer", help='名指しする。例: claude:haiku、codex、local:qwen3、"claude:opus@low,codex"')
    how = argparse.ArgumentParser(add_help=False)
    how.add_argument("--no-fallback", action="store_true", help="代わりのAIに回さない")
    how.add_argument("--no-tools", action="store_true", help="文章を読んで答えるだけ。知らない人が書いた文を渡すときに付ける")
    how.add_argument("--allow-read", action="append", metavar="フォルダ", help="このフォルダだけ読んでよい（Claude だけ）")
    how.add_argument("--allow-cmd", action="append", metavar="命令", help="この命令だけ動かしてよい（Claude だけ）")
    how.add_argument("--write", action="store_true", help="今いるフォルダのファイルを直してよい")
    how.add_argument("--web", action="store_true", help="Webを調べてよい")
    how.add_argument("--lean", action="store_true", help="ふだんの設定（CLAUDE.md、MCP、スキル）を読ませない。短い仕事が速く、軽くなる")
    how.add_argument("--image", action="append", metavar="画像", help="画像を見せる（8枚まで）")
    how.add_argument("--schema", metavar="形.json", help="答えの形（JSON Schema）。決めた形でしか返せなくなる")
    how.add_argument("--require", action="append", metavar="言葉", help="この言葉が頼みごとに入っていなければ、頼まない")
    how.add_argument("--keep", metavar="名前", help="同じ名前なら、前の会話の続きとして頼む（Claude だけ）")
    how.add_argument("--timeout", type=int, default=300, metavar="秒")
    how.add_argument("--cwd", metavar="フォルダ", help="どのフォルダで動かすか")
    how.add_argument("--force", action="store_true", help="休ませているAIにも頼む")
    one = commands.add_parser("run", parents=[who, how], help="一回頼む")
    one.add_argument("prompt", nargs="?")
    one.add_argument("--file", metavar="文.txt", help="頼みごとをファイルから読む")
    one.add_argument("--json", action="store_true", help="だれが答えたか、何秒かかったかも一緒に返す")
    one.set_defaults(do=run)
    many = commands.add_parser("batch", parents=[who, how], help="たくさん頼む")
    many.add_argument("jobs", help='一行に一件。{"id": "1", "prompt": "…"} か、ただの文')
    many.add_argument("--prompt", help="全部の件に付ける頼みごと")
    many.add_argument("--out", metavar="答え.jsonl")
    many.add_argument("--workers", type=int, default=2, help="同時に頼む数（4まで）")
    many.set_defaults(do=batch)
    commands.add_parser("route", parents=[who], help="今頼んだら、だれが答えるか").set_defaults(do=route)
    log = commands.add_parser("runs", help="頼んだ記録")
    log.add_argument("--last", type=int, default=20)
    log.add_argument("--json", action="store_true")
    log.set_defaults(do=runs)
    commands.add_parser("reset", help="休ませる印を消す").set_defaults(do=reset)
    return top


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.do(args)
    except No as why:
        print(f"頼みませんでした: {why}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
