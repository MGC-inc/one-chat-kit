#!/usr/bin/env python3
"""download: GitHubのファイルを、ウイルス検査をしてから受け取るCLI

  download.py get https://github.com/owner/repo 置き場所    いったん別の場所に落とし、検査に通ったものだけを渡す
  download.py hook                                          検査を通らない受け取り方を止める（PreToolUse フック）

検査には無料の ClamAV を使う（Mac: brew install clamav のあと freshclam）。
見つけられるのは、すでに知られているウイルスだけ。検査に通っても、安全だという証明にはならない。
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+?(?:\.git)?/?")
TAKES = re.compile(r"\bgit\s+(?:-\S+\s+)*clone\b|\bgh\s+(?:repo\s+clone|release\s+download)\b"
                   r"|\b(?:curl|wget|pip3?|pipx|uvx?|npm|npx|pnpm|yarn|bunx?)\b[^;&]*(?:github\.com|githubusercontent\.com|github:)")


def scan(folder):
    """(通ったか, 説明)"""
    if not shutil.which("clamscan"):
        return False, "検査のソフトがありません。brew install clamav のあと freshclam を実行してください"
    done = subprocess.run(["clamscan", "--recursive", "--infected", "--no-summary", str(folder)], capture_output=True, text=True)
    if done.returncode == 0:
        return True, "見つかったものはありません"
    return False, (done.stdout or done.stderr).strip()[-600:] or "検査が終わりませんでした"


def get(address, destination, scan=scan):
    if not REPO.fullmatch(address):
        raise SystemExit("https://github.com/持ち主/名前 の形で書いてください")
    destination = Path(destination).expanduser()
    if destination.exists():
        raise SystemExit(f"{destination} はもうあります")
    with tempfile.TemporaryDirectory(prefix="download-") as waiting:
        copy = Path(waiting) / "files"
        done = subprocess.run(["git", "clone", "--depth", "1", "--quiet", "--config", "core.hooksPath=/dev/null", address, str(copy)])
        if done.returncode:
            raise SystemExit("受け取れませんでした")
        clean, said = scan(copy)
        if not clean:
            raise SystemExit(f"渡しませんでした。\n{said}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(copy), str(destination))
    print(f"検査に通りました: {destination}")


def hook(event):
    command = (event.get("tool_input") or {}).get("command")
    if isinstance(command, str) and TAKES.search(command):
        return f"GitHubから受け取るときは検査を通す: python3 {Path(__file__).resolve()} get <アドレス> <置き場所>"
    return None


if __name__ == "__main__":
    if sys.argv[1:2] == ["get"] and len(sys.argv) == 4:
        get(sys.argv[2], sys.argv[3])
    elif sys.argv[1:] == ["hook"]:
        why = hook(json.load(sys.stdin))
        if why:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": why}}, ensure_ascii=False))
    else:
        raise SystemExit(__doc__)
