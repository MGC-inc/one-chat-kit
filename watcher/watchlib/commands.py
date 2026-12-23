"""Every command of the attached officer, and the installer for its chat commands."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from expertlib import settings

from . import attach, plan_store
from .persona import use_persona

SKILLS = settings.KIT / "watcher" / "skills"
SKILL_NOTE = "<!-- one-chat-kit watcher: installed copy. `watcher.py install` writes it again. -->"
ATTACH_COMMANDS = ("attach", "reset", "nudge", "tell", "attached", "detach", "pause", "play", "mode", "listen", "offs",
                   "handover", "delivery")


def skill_folders() -> list:
    """Where Claude Code and Codex look for your own chat commands; only for the ones you have."""
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return [home / "skills" for home in (claude, codex) if home.is_dir()]


def command_install(args: argparse.Namespace) -> int:
    folders = [Path(args.to).expanduser()] if args.to else skill_folders()
    if not folders:
        raise SystemExit("Claude Code も Codex も見つかりません。どちらかを入れて、一度開いてから、もう一度実行してください。")
    for folder in folders:
        for source in sorted(SKILLS.glob("*/SKILL.md")):
            target = folder / source.parent.name / "SKILL.md"
            if args.remove:
                if target.exists() and SKILL_NOTE in target.read_text(encoding="utf-8"):
                    target.unlink()
                    target.parent.rmdir()
                    print(f"外しました: {target}")
                continue
            if target.exists() and SKILL_NOTE not in target.read_text(encoding="utf-8"):
                print(f"そのまま残しました（同じ名前の、別のものがあります）: {target}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            text = source.read_text(encoding="utf-8").replace("{WATCHER}", f'python3 "{settings.KIT / "watcher" / "watcher.py"}"')
            target.write_text(text.rstrip() + f"\n\n{SKILL_NOTE}\n", encoding="utf-8")
            print(f"入れました: {target}")
    return 0


def command_attach(args: argparse.Namespace) -> int:
    from expertlib.agents import agent_dir, load_agent_manifest
    if getattr(args, "slug", None):
        use_persona(args.slug)
    return attach.run_command(args, load_manifest=load_agent_manifest, agent_dir=agent_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="watcher.py", description="チャットに付いて、止まったり、それたりしたら声をかける見守り役")
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser("install", help="Put /nudge and its companions into Claude Code and Codex")
    install.add_argument("--to", help="a skills folder of your choice")
    install.add_argument("--remove", action="store_true", help="take them out again")
    install.set_defaults(func=command_install)
    attach.register_parser(sub)
    for name in ATTACH_COMMANDS:
        sub.choices[name].set_defaults(func=command_attach)
    plan_store.register_parser(sub)
    sub.choices["plan"].set_defaults(func=plan_store.run_command)
    sub.add_parser("pm", help="The checklist of a build: tasks, what was asked, proof (`watcher.py pm --help`)")
    sub.add_parser("learn", help="Turn your corrections of the last day into the officer's lessons (`learn --dry-run` shows them)")
    return parser


def main(argv: list) -> int:
    # These two have their own option lists.
    if argv[0] == "pm":
        return subprocess.run([sys.executable, str(Path(__file__).with_name("pm_tool.py")), *argv[1:]]).returncode
    if argv[0] == "learn":
        from .nudge_learn import main as learn
        return learn(argv[1:])
    args = build_parser().parse_args(argv)
    return args.func(args) or 0
