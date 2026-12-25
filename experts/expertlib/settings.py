"""Every place and choice that belongs to you, not to the kit.

Settings:  ~/.config/one-chat-kit/settings.json   (ONE_CHAT_KIT_CONFIG=<folder> to move it)
Records:   ~/.local/share/one-chat-kit/           (ONE_CHAT_KIT_DATA=<folder> to move it)

settings.json is optional. The keys, all optional:

    {
      "user_name": "",                     // what the watcher calls you; empty = "the user"
      "ai": "claude",                      // which login to try first: claude or codex
      "modes": {"deep": ["claude:opus", "codex:default"]},   // replace a line of MODES below
      "local_url": "http://127.0.0.1:11434/v1",   // an AI on your own computer, for the route local:<model>
      "use_api_keys": false,               // true: an API key left in your environment is used (and billed)
      "people": "~/my-experts",            // where your experts live (default: experts/people)
      "full_access": false,                // true: --write runs without any limit (commands, every folder)
      "notify": ["my-notify", "send"],     // a command that takes one message as its last argument
      "project_registry": "",              // YAML list of your projects, used by the watcher's briefing
      "projects_cmd": [],                  // a command that prints your project list, one per line:
                                           //   1a2b3c4d  My project  [active]
      "claude_homes": [],                  // more Claude Code folders, if you keep several accounts
      "correction_words": []               // words you use when an agent got it wrong (`watcher.py learn`)
    }
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

EXPERTS = Path(__file__).resolve().parents[1]
KIT = EXPERTS.parent
CONFIG = Path(os.environ.get("ONE_CHAT_KIT_CONFIG") or Path.home() / ".config" / "one-chat-kit").expanduser()
DATA = Path(os.environ.get("ONE_CHAT_KIT_DATA") or Path.home() / ".local" / "share" / "one-chat-kit").expanduser()
EXPERT_DATA = DATA / "experts"
PROTOCOL = EXPERTS / "_protocol"

# mode -> the routes to try, in order. "default" = whatever model your own login uses.
MODES: Dict[str, List[str]] = {
    "instant": ["claude:haiku", "codex:default"],
    "cheap": ["claude:haiku", "codex:default"],
    "fast": ["claude:haiku", "codex:default"],
    "proper": ["claude:sonnet", "codex:default"],
    "deep": ["claude:opus", "codex:default@high"],
    "chat": ["claude:sonnet", "codex:default"],
}


def load() -> Dict[str, Any]:
    try:
        data = json.loads((CONFIG / "settings.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise SystemExit(f"設定ファイルが読めません: {CONFIG / 'settings.json'} ({exc})")
    return data if isinstance(data, dict) else {}


def get(key: str, default: Any = None) -> Any:
    value = load().get(key)
    return default if value in (None, "", []) else value


def people_dir() -> Path:
    return Path(os.environ.get("ONE_CHAT_KIT_PEOPLE") or get("people") or EXPERTS / "people").expanduser().resolve()


def modes() -> Dict[str, List[str]]:
    merged = {**MODES, **{k: list(v) for k, v in (get("modes") or {}).items()}}
    first = str(os.environ.get("ONE_CHAT_AI") or get("ai") or "").strip()
    if first:   # the chosen login first, the other one still behind it
        merged = {k: sorted(v, key=lambda route: route.split(":")[0] != first) for k, v in merged.items()}
    return merged


def notify(text: str) -> bool:
    """Hand one message to the command in settings.json `notify`. No command = nothing is sent anywhere."""
    command = get("notify")
    if not command:
        return False
    command = [command] if isinstance(command, str) else [str(part) for part in command]
    try:
        return subprocess.run([*command, text], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
