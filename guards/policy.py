#!/usr/bin/env python3
"""policy: 命令を止めるガードを、まとめて一度に確かめるCLI

Claude Code と Codex のほかの、自分の道具やAIから使うためのもの。標準入力で {"tool_input": {"command": 命令}} を渡すと、
dcg（入れてあれば）、guard.py、download.py の順に聞き、一つでも止めたら {"action": "block", "message": 理由} を出す。
何も出なければ、通してよい。
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def check(payload):
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return "Shell guard received no usable command."
    scripts = Path(__file__).resolve().parent
    dcg = os.environ.get("ONE_CHAT_DCG", shutil.which("dcg") or "")
    guards = [("dcg", [dcg])] if dcg else []
    guards += [("guard.py", [sys.executable, str(scripts / "guard.py")]),
               ("download.py", [sys.executable, str(scripts / "download.py"), "hook"])]
    request = json.dumps({"tool_name": "Bash", "turn_id": "one-chat-kit-policy",
                          "dcg_explicit_verdict": True, "cwd": payload.get("cwd") or os.getcwd(),
                          "tool_input": {"command": command}})
    for name, guard in guards:
        result = subprocess.run(guard, input=request, text=True, capture_output=True,
                                cwd=payload.get("cwd") or None, timeout=10)
        if result.returncode != 0:
            return f"{name} failed to check the shell command."
        if name != "dcg" and not result.stdout.strip():
            continue
        verdict = json.loads(result.stdout)
        if verdict.get("dcg_verdict") == "allow":
            continue
        hook = verdict["hookSpecificOutput"]
        if hook["permissionDecision"] in {"deny", "ask"}:
            return hook["permissionDecisionReason"]
        if hook["permissionDecision"] != "allow":
            return f"{name} returned an unknown decision."
    return None


try:
    reason = check(json.load(sys.stdin))
except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
    reason = "Shell guard could not verify the command."
if reason:
    print(json.dumps({"action": "block", "message": reason}, ensure_ascii=False))
