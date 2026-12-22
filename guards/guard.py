#!/usr/bin/env python3
"""guard: 取り返しのつかない命令と、触らせないフォルダを止めるCLI

Claude Code が命令を実行する直前に呼ばれる（PreToolUse フック）。確認を全部省く設定にしていても、ここで止まる。
どこを止めるかは、AIではなく自分が guard.json で決める。

止められるのは、命令の文字を見て分かるものだけ。スクリプトの中に隠れた削除や、別の名前にした命令は見抜けない。
だから、バックアップは必ず別に取っておくこと。
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

SETTINGS = Path(os.environ.get("ONE_CHAT_GUARD", Path(__file__).resolve().parent / "guard.json"))
HOME = Path.home()
ALWAYS = [
    (r"\bmkfs(\.\w+)?\b", "ディスクを初期化する命令"),
    (r"\bdiskutil\s+(\w+\s+)?(erase|partition|reformat|zeroDisk|secureErase)", "ディスクを消す命令"),
    (r"\bdd\b[^|;&]*\bof=/dev/", "ディスクに直接書き込む命令"),
    (r">\s*/dev/(disk|sd|nvme|rdisk)", "ディスクに直接書き込む命令"),
    (r"\bfind\s+(/|~|\$HOME|\"\$HOME\")/?\s[^|;&]*(-delete|-exec\s+rm)", "広い範囲をまとめて消す命令"),
    (r"\bgit\s+push\b[^|;&]*(\s-f\b|--force(?!-with-lease))", "ほかの人の作業を上書きする送信"),
]


def place(word, cwd):
    """命令に書かれた場所を、本当の場所に直す"""
    word = re.sub(r"/\*+$", "", os.path.expanduser(os.path.expandvars(word))) or "/"
    return Path(os.path.realpath(os.path.join(cwd, word)))


def too_wide(target):
    """自分のフォルダ全体か、それより上か、パソコンの根元のすぐ下か"""
    return target == HOME or target in HOME.parents or len(target.parts) <= 2


def words(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return command.split()


def check_command(command, cwd, blocked):
    for pattern, why in ALWAYS:
        if re.search(pattern, command):
            return why
    parts = words(command)
    for i, word in enumerate(parts):
        if os.path.basename(word) != "rm":
            continue
        rest = []
        for w in parts[i + 1:]:
            if re.fullmatch(r"[;&|()<>]+", w):
                break
            rest.append(w)
        flags = "".join(w for w in rest if w.startswith("-"))
        for target in (w for w in rest if not w.startswith("-")):
            if "r" not in flags.lower() and "recursive" not in flags:
                continue
            if "$" in os.path.expandvars(target):
                return f"{target} の中身が分からないまま、フォルダごと消そうとしている"
            if too_wide(place(target, cwd)):
                return f"{target} は範囲が広すぎる"
    for word in parts:
        for piece in re.split(r"[=:]", word):
            if piece.startswith(("/", "~", "$HOME", ".")) and inside(place(piece, cwd), blocked):
                return f"{piece} は、触らせないと決めたフォルダの中にある"
    for folder in blocked:     # cd してから触る書き方や、途中に書かれた場所も見る
        if str(folder) in command or str(folder).replace(str(HOME), "~", 1) in command:
            return f"{folder} は、触らせないと決めたフォルダ"
    return None


def inside(target, blocked):
    return any(target == folder or folder in target.parents for folder in blocked)


def check(event, settings):
    """止める理由。止めないなら None"""
    given, cwd = event.get("tool_input") or {}, event.get("cwd") or os.getcwd()
    blocked = [Path(os.path.realpath(os.path.expanduser(f))) for f in settings.get("blocked_folders", [])]
    if inside(Path(os.path.realpath(cwd)), blocked):
        return "今いる場所が、触らせないと決めたフォルダの中"
    for key in ("file_path", "path", "notebook_path"):
        if given.get(key) and inside(place(given[key], cwd), blocked):
            return f"{given[key]} は、触らせないと決めたフォルダの中にある"
    command = given.get("command")
    if not isinstance(command, str):
        return None
    for pattern in settings.get("also_block", []):
        if re.search(pattern, command):
            return f"guard.json で止めると決めた命令（{pattern}）"
    return check_command(command, cwd, blocked)


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason":
          f"止めました: {reason}。別の書き方で同じことをしようとせず、消す範囲を狭めるか、本人に確かめてください。"}}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        why = check(json.load(sys.stdin), json.loads(SETTINGS.read_text(encoding="utf-8")))
    except Exception as error:   # 確かめられなかったときは、通さない
        why = f"安全かどうかを確かめられなかった（{error}）"
    if why:
        deny(why)
