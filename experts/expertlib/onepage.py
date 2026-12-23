"""1枚の説明書（people/名前.md）だけの担当AI。フォルダの担当と同じ命令で呼べる。"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from . import settings
from .agentpaths import AGENTS_DIR
from .router import explain_failure, run_with_router

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
TEMPLATE = """# {name}

## 任せること
{job}

## 進め方
1. まず、前に同じ仕事をした記録を探す: python3 {recall} search "<言葉>"
2. うまくいったときの手順と完成品を確かめ、それに合わせる
3. できたものを自分で見直してから返す

## 守ること
- 確かめていないことを、確かめたと書かない
- 人に送る、お金を払う、消す、は人が決める

## 直されたこと（日付をつけて足していく）
"""


def page(name: str) -> Path:
    return AGENTS_DIR / f"{name}.md"


def is_page(name: str) -> bool:
    return bool(NAME.fullmatch(name)) and page(name).is_file() and not (AGENTS_DIR / name / "agent.yaml").exists()


def wants(argv: list) -> bool:
    if len(argv) >= 3 and argv[0] == "new" and not argv[1].startswith("-") and not argv[2].startswith("-"):
        return True   # new 名前 "仕事"
    return len(argv) >= 2 and argv[0] in ("run", "show", "load") and is_page(argv[1])


def command(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="expert.py")
    sub = parser.add_subparsers(dest="command", required=True)
    n = sub.add_parser("new")
    n.add_argument("name")
    n.add_argument("job")
    for name in ("show", "load"):
        sub.add_parser(name).add_argument("name")
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("task")
    r.add_argument("--model", help="軽い仕事は haiku、難しい仕事は opus など")
    r.add_argument("--mode", default="proper", choices=sorted(settings.modes()))
    r.add_argument("--prefer")
    r.add_argument("--cwd")
    r.add_argument("--timeout", type=int, default=600)
    r.add_argument("--web", action="store_true")
    r.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "new":
        if not NAME.fullmatch(args.name):
            raise SystemExit("名前は半角の英小文字・数字・ハイフンで付けてください")
        file = page(args.name)
        if file.exists() or (AGENTS_DIR / args.name).exists():
            raise SystemExit(f"{args.name} はもういます。{file} を直してください")
        file.write_text(TEMPLATE.format(name=args.name, job=args.job, recall=settings.KIT / "recall/recall.py"), encoding="utf-8")
        print(f"作りました: {file}")
        return 0
    text = page(args.name).read_text(encoding="utf-8")
    if args.command in ("show", "load"):
        print(text)
        return 0
    result = run_with_router(f"{text}\n\n===== USER REQUEST =====\n{args.task}", mode=args.mode, prefer=args.prefer or args.model,
                             cwd=Path(args.cwd or ".").resolve(), timeout=args.timeout, web=args.web, write=args.write)
    print(result.get("output_text") or result.get("partial_text") or "")
    if result["status"] != "ok":
        print(explain_failure(result), file=sys.stderr)
        return 1
    return 0


def show() -> None:
    for file in sorted(AGENTS_DIR.glob("*.md")):
        if NAME.fullmatch(file.stem):
            job = file.read_text(encoding="utf-8").split("## 任せること\n", 1)[-1].split("\n", 1)[0]
            print(f"{file.stem}\t{job}")
