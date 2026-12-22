#!/usr/bin/env python3
"""keep: 前にできたことを、AIに壊させないCLI

長く続く仕事では、一つ直すと、前にできていたことが壊れる。ここでは2つのことをする。

  回帰テスト: 一度見つけた失敗を、確かめ方と一緒に残し、毎回まとめて確かめる
    keep.py case "見積書の合計が合わない" --check "python3 check_total.py"
    keep.py test

  ガード: 完成と認めたファイルを登録し、AIが書き換えようとしたら止める
    keep.py finish 見積書.html --words "これで完成。もう触らないで"
    keep.py reopen 見積書.html        直してと頼むときだけ外す
    keep.py list

  keep.py hook   ガードの本体（PreToolUse フック）。書き換え用の道具だけを見ている。
                 命令で書き換えられた分は、keep.py test が「変わっています」と知らせる。

記録は、仕事のフォルダの .keep.json に入る。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

NAME = ".keep.json"


def book(start):
    """そのフォルダか、上のフォルダにある記録"""
    start = Path(start).resolve()
    for folder in [start, *start.parents]:
        if (folder / NAME).is_file():
            return folder, json.loads((folder / NAME).read_text(encoding="utf-8"))
    return start, {"cases": [], "finished": {}}


def save(folder, data):
    (folder / NAME).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def mark(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def inside(folder, name):
    path = Path(os.path.realpath(name))
    if folder not in path.parents:
        raise SystemExit(f"{name} は、このフォルダの中にありません")
    return str(path.relative_to(folder))


def test(folder, data):
    """(うまくいかなかった数, 言葉)"""
    lines, bad = [], 0
    for case in data["cases"]:
        try:
            done = subprocess.run(case["check"], shell=True, cwd=folder, capture_output=True, text=True, timeout=120)
            ok, said = done.returncode == 0, (done.stdout + done.stderr).strip()[-200:]
        except subprocess.TimeoutExpired:
            ok, said = False, "2分たっても終わりませんでした"
        bad += not ok
        lines.append(f"{'○' if ok else '×'} {case['what']}" + ("" if ok else f"\n   {said}"))
    for name, item in data["finished"].items():
        same = mark(folder / name) == item["mark"]
        bad += not same
        lines.append(f"{'○' if same else '×'} 完成: {name}" + ("" if same else "\n   完成と認めたときから変わっています"))
    return bad, "\n".join(lines) or "まだ何も登録されていません"


def hook(event):
    given = event.get("tool_input") or {}
    name = given.get("file_path") or given.get("notebook_path")
    if not name:
        return None
    path = Path(os.path.realpath(os.path.join(event.get("cwd") or ".", os.path.expanduser(name))))
    folder, data = book(path.parent)
    try:
        item = data["finished"].get(str(path.relative_to(folder)))
    except ValueError:
        return None
    if path.name == NAME:
        return "完成の記録は keep.py から変える。登録を外すのは、本人が頼んだときだけ"
    return f"{path.name} は {item['date']} に完成と認められている（「{item['words']}」）。直してと頼まれたときだけ reopen してから直す" if item else None


def main():
    if sys.argv[1:] == ["hook"]:
        try:
            why = hook(json.load(sys.stdin))
        except Exception as error:   # 確かめられなかったときは、通さない
            why = f"完成したものかどうかを確かめられなかった（{error}）"
        if why:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}, ensure_ascii=False))
        return
    parser = argparse.ArgumentParser(description="前にできたことを、AIに壊させない")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("case", help="見つけた失敗を、確かめ方と一緒に残す")
    c.add_argument("what")
    c.add_argument("--check", required=True, help="うまくいっていれば0で終わる命令")
    f = sub.add_parser("finish", help="完成したファイルを登録する")
    f.add_argument("file")
    f.add_argument("--words", required=True, help="完成と認めたときの、本人の言葉")
    r = sub.add_parser("reopen", help="登録を外す")
    r.add_argument("file")
    sub.add_parser("test", help="全部確かめる")
    sub.add_parser("list", help="登録したもの")
    args = parser.parse_args()
    folder, data = book(Path.cwd())
    if args.command == "test":
        bad, said = test(folder, data)
        print(said)
        raise SystemExit(1 if bad else 0)
    if args.command == "list":
        print("\n".join([*(f"失敗: {c['what']}" for c in data["cases"]), *(f"完成: {n}（{i['date']}「{i['words']}」）" for n, i in data["finished"].items())]) or "まだありません")
        return
    if args.command == "case":
        data["cases"] = [c for c in data["cases"] if c["what"] != args.what] + [{"what": args.what, "check": args.check}]
    elif args.command == "finish":
        name = inside(folder, args.file)
        if not (folder / name).is_file():
            raise SystemExit(f"{args.file} がありません")
        data["finished"][name] = {"date": date.today().isoformat(), "words": args.words, "mark": mark(folder / name)}
    elif not data["finished"].pop(inside(folder, args.file), None):
        raise SystemExit(f"{args.file} は登録されていません")
    save(folder, data)
    print("残しました" if args.command != "reopen" else "登録を外しました。直し終わったら、もう一度 finish してください")


if __name__ == "__main__":
    main()
