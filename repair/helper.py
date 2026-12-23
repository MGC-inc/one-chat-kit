"""What watch.py and recheck.py share: the settings, the reader's own AI, telling the person, and the timetable.

Settings (all optional): ~/.config/one-chat-kit/repair/settings.json
  {"ai": "claude" or "codex", "minutes": 40, "notify": "a command that gets the message on its standard input", "codex_network": false}
Without "notify" a Mac shows a notification; every message is also kept in the log.
"""
from __future__ import annotations

import json
import os
import plistlib
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("ONE_CHAT_KIT_CONFIG", Path.home() / ".config/one-chat-kit")) / "repair"
DATA = Path(os.environ.get("ONE_CHAT_KIT_DATA", Path.home() / ".local/share/one-chat-kit")) / "repair"
SHELL = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/sh"
AGENTS = Path.home() / "Library" / "LaunchAgents"
# What the AI may do without asking. A service or a case adds its own with "allow". Files: only inside its folder (--restricted).
# git without free options: "git diff --output=FILE", "git diff --no-index" and "git commit -F FILE" reach files outside the folder.
ALLOW = ["Bash(git status)", "Bash(git diff)", "Bash(git diff --cached)", "Bash(git log --oneline -20)", "Bash(git log -5 --stat)", "Bash(git show)",
         "Bash(git add -A)", "Bash(git add -u)", "Bash(git commit -m *)", "Bash(git push)"]
TOOLS = "Read,Edit,Write,Glob,Grep"


def settings() -> dict:
    file = CONFIG / "settings.json"
    return {"ai": "claude", "minutes": 40, "notify": "", "codex_network": False, **(json.loads(file.read_text(encoding="utf-8")) if file.exists() else {})}


def now() -> datetime:
    return datetime.now().astimezone()


def log(message: str) -> None:
    line = f"{now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (DATA / "log.txt").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def notify(text: str) -> None:
    """Tell the person. A message that cannot be delivered is written down, and never stops the work."""
    log(text.replace("\n", " / "))
    try:
        command = settings()["notify"]
        if command:
            done = subprocess.run([SHELL, "-lc", command], input=text, text=True, capture_output=True, timeout=60)
            if done.returncode:
                log(f"知らせる命令が失敗した: {(done.stderr or done.stdout).strip()[-200:]}")
        elif sys.platform == "darwin" and not os.environ.get("ONE_CHAT_KIT_QUIET"):
            subprocess.run(["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "修復係"', "-e", "end run",
                            text[:300]], capture_output=True, timeout=20)
    except Exception as error:  # noqa: BLE001
        log(f"知らせられなかった: {error}")


def last_json(output: str, key: str, allowed: tuple = ()) -> dict | None:
    """The last JSON object in the answer that has this key."""
    for i in reversed([i for i, letter in enumerate(output) if letter == "{"]):
        try:
            found, _ = json.JSONDecoder().raw_decode(output[i:])
        except ValueError:
            continue
        if isinstance(found, dict) and key in found and (not allowed or found[key] in allowed):
            return found
    return None


def too_wide(folder: Path) -> bool:
    """The home folder, or anything around it, holds keys and mail: never a place to let the AI work."""
    here, home = Path(folder).expanduser().resolve(), Path.home().resolve()
    return here == home or here in home.parents


def ask(prompt: str, cwd: Path, ai: str = "", minutes: int = 0, allow: list | tuple = ()) -> str:
    """One turn of the reader's own Claude Code or Codex, with its own login. Returns everything it said."""
    if too_wide(cwd):
        return f"{cwd} は広すぎます。直してよいフォルダだけを指定してください"
    own = settings()
    # --restricted: file tools stay in this folder, and the person's own wider permissions and connectors (mail, chat) are not loaded.
    command = {"claude": ["claude", "-p", "--restricted", "--strict-mcp-config", "--tools", TOOLS + ",Bash",
                          "--permission-mode", "acceptEdits", "--allowedTools", *ALLOW, *allow],
               # Codex can read the whole disk, so it gets no network unless settings.json says "codex_network": true.
               "codex": ["codex", "exec", "--skip-git-repo-check", "--sandbox", "workspace-write",
                         "-c", f"sandbox_workspace_write.network_access={'true' if own['codex_network'] is True else 'false'}", "-"]}[ai or own["ai"]]
    try:
        done = subprocess.run(command, input=prompt, text=True, capture_output=True, cwd=cwd, timeout=(minutes or own["minutes"]) * 60)
    except FileNotFoundError:
        return f"{command[0]} がありません"
    except subprocess.TimeoutExpired:
        return "時間内に終わらなかった"
    return done.stdout + ("\n" + done.stderr if done.stderr else "")


def schedule(name: str, args: list[str], every: int, stop: bool = False) -> int:
    """Run this program every few minutes, also after a restart."""
    label, line = f"one-chat-kit.{name}", " ".join(shlex.quote(a) for a in ["python3", *args])
    if sys.platform != "darwin":
        print(f"crontab -e で、次の行を{'消してください' if stop else '足してください'}:\n*/{max(every // 60, 1)} * * * * {line}")
        return 0
    file, me = AGENTS / f"{label}.plist", f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{me}/{label}"], capture_output=True)
    if stop:
        file.unlink(missing_ok=True)
        print("自動の見回りを止めました")
        return 0
    AGENTS.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)
    out = str(DATA / f"{name}.out")
    file.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": [SHELL, "-lc", line], "RunAtLoad": True, "StartInterval": every,
                                     "StandardOutPath": out, "StandardErrorPath": out}))
    subprocess.run(["launchctl", "bootstrap", me, str(file)], check=True)
    print(f"{every // 60}分おきに動きます。止めるときは uninstall")
    return 0
