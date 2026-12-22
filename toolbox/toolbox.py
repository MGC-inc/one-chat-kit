#!/usr/bin/env python3
"""toolbox: 使えるCLIの一覧を、全部のチャットにつなぐCLI

一覧は tools.json の1か所だけ。Claude と Codex には「困ったらここを探して」という短い案内だけを渡す。
一覧の中身を毎回読ませないのが大事なところ。読ませるほど、作業の前に利用枠が減っていく。

  toolbox.py find 会話         言葉に合うCLIだけを出す
  toolbox.py add --name mitsumori --what "見積書を作る" --when "見積もりを頼まれたとき" --run "python3 ~/bin/mitsumori.py"
  toolbox.py link              案内を Claude と Codex の設定に足す（元のファイルは .before-kit に残す）
  toolbox.py weight            毎回読み込まれている説明の重さを量る
"""
import argparse
import json
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE / "tools.json"
HOME = Path.home()
GUIDES = [HOME / ".claude/CLAUDE.md", HOME / ".codex/AGENTS.md"]
MARK = "<!-- one-chat-kit -->"
HEAVY = 8000   # 文字。これを超えたら減らすことを勧める（目安であって、公式の上限ではない）


def note():
    return (f"\n{MARK}\n使えるCLIがあるか分からないときは `python3 {HERE / 'toolbox.py'} find <言葉>` で探す。"
            f"前にした仕事を頼まれたら、始める前に `python3 {HERE.parent / 'recall/recall.py'} search <言葉>` で前回のやり方を確かめる。\n")


def loaded(path, seen):
    """設定ファイルと、そこから @ で読み込まれるファイル"""
    path = path.expanduser().resolve()
    if path in seen or not path.is_file():
        return
    seen.append(path)
    for name in re.findall(r"^@(\S+)", path.read_text(encoding="utf-8", errors="ignore"), re.M):
        target = Path(name).expanduser()
        loaded(target if target.is_absolute() else path.parent / target, seen)


def main():
    parser = argparse.ArgumentParser(description="CLIの一覧を全部のチャットで使う")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("find")
    f.add_argument("word", nargs="?", default="")
    a = sub.add_parser("add")
    for name in ("name", "what", "when", "run"):
        a.add_argument(f"--{name}", required=True)
    sub.add_parser("link")
    sub.add_parser("weight")
    args = parser.parse_args()
    tools = json.loads(TOOLS.read_text(encoding="utf-8"))
    if args.command == "find":
        hits = [t for t in tools if args.word.lower() in " ".join(t.values()).lower()]
        print("\n".join(f"{t['name']}: {t['what']}\n  使うとき: {t['when']}\n  {t['run'].replace('{kit}', str(HERE.parent))}" for t in hits)
              or "合うCLIはありません。新しく作ったら toolbox.py add で足してください")
    elif args.command == "add":
        tools = [t for t in tools if t["name"] != args.name] + [{k: getattr(args, k) for k in ("name", "what", "when", "run")}]
        TOOLS.write_text(json.dumps(tools, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"{args.name} を足しました。どのチャットからも見つかります")
    elif args.command == "link":
        for guide in GUIDES:
            if not guide.parent.is_dir():
                continue
            text = guide.read_text(encoding="utf-8") if guide.exists() else ""
            if MARK in text:
                print(f"つながっています: {guide}")
                continue
            if guide.exists():
                shutil.copy2(guide, f"{guide}.before-kit")
            guide.write_text(text + note(), encoding="utf-8")
            print(f"つなぎました: {guide}")
    else:
        for guide in GUIDES:
            files = []
            loaded(guide, files)
            sizes = [(len(p.read_text(encoding="utf-8", errors="ignore")), p) for p in files]
            total = sum(n for n, _ in sizes)
            for n, p in sorted(sizes, reverse=True):
                print(f"{n:>8}字  {p}")
            if files:
                print(f"{total:>8}字  合計（新しいチャットのたびに読まれる）" + ("　重いです。必要なときに探せば足りる説明は、外に出しましょう" if total > HEAVY else ""))


if __name__ == "__main__":
    main()
