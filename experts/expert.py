#!/usr/bin/env python3
"""expert: 専門の担当AIを作るCLI

担当AIの正体は、1枚の説明書（people/名前.md）だけ。普段のチャットのAIが、必要なときにこのCLIで呼び出す。
説明書は呼ばれたときにだけ読まれるので、普段のチャットは重くならない。

  expert.py new kosei "見積書の数字と敬語を確かめる"
  expert.py list
  expert.py run kosei "この見積書を見て: ..."
"""
import argparse
import re
import subprocess
from pathlib import Path

PEOPLE = Path(__file__).resolve().parent / "people"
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


def person(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", name):
        raise SystemExit("名前は半角の英小文字・数字・ハイフンで付けてください")
    return PEOPLE / f"{name}.md"


def main():
    parser = argparse.ArgumentParser(description="専門の担当AIを作って呼び出す")
    sub = parser.add_subparsers(dest="command", required=True)
    n = sub.add_parser("new", help="担当AIを作る")
    n.add_argument("name")
    n.add_argument("job")
    sub.add_parser("list", help="いる担当AI")
    r = sub.add_parser("run", help="仕事を頼む")
    r.add_argument("name")
    r.add_argument("task")
    r.add_argument("--model", help="軽い仕事は haiku、難しい仕事は opus など")
    args = parser.parse_args()
    PEOPLE.mkdir(exist_ok=True)
    if args.command == "new":
        file = person(args.name)
        if file.exists():
            raise SystemExit(f"{args.name} はもういます。{file} を直してください")
        recall = Path(__file__).resolve().parents[1] / "recall/recall.py"
        file.write_text(TEMPLATE.format(name=args.name, job=args.job, recall=recall), encoding="utf-8")
        print(f"作りました: {file}")
    elif args.command == "list":
        for file in sorted(PEOPLE.glob("*.md")):
            job = file.read_text(encoding="utf-8").split("## 任せること\n", 1)[-1].split("\n", 1)[0]
            print(f"{file.stem}\t{job}")
    else:
        file = person(args.name)
        if not file.exists():
            raise SystemExit(f"{args.name} はいません。expert.py list で確かめてください")
        command = ["claude", "-p", "--append-system-prompt", file.read_text(encoding="utf-8")]
        if args.model:
            command += ["--model", args.model]
        raise SystemExit(subprocess.run(command, input=args.task, text=True).returncode)


if __name__ == "__main__":
    main()
