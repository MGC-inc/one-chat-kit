#!/usr/bin/env python3
"""setup: ガードを Claude Code と Codex につなぐCLI

  setup.py show                         今つながっているガードと、足りないもの。何も変えない
  setup.py install                      guard.py と keep.py をつなぐ。dcg が入っていれば、それも
  setup.py install --download           GitHubから受け取る前のウイルス検査も（ClamAV が要る）
  setup.py install --only claude        Claude Code だけに（codex、gemini も選べる）
  setup.py remove                       このキットのガードを外す。ほかのフックには触らない

書き換える前の設定は、同じ場所に .before-one-chat-kit という名前で残る。
Codex は、新しいフックを初めて使うときに「信頼するか」を聞く。それには、あなたが中身を見て答える。
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
EDIT = {"claude": "Edit|Write|NotebookEdit", "codex": "apply_patch|Edit|Write", "gemini": "replace|write_file"}
SHELL = {"claude": "Bash|PowerShell|Monitor", "codex": "Bash", "gemini": "run_shell_command"}


def files(home=None):
    """provider -> its settings file, for the tools this person has"""
    home = Path(home or Path.home())
    folders = {"claude": Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
               "codex": Path(os.environ.get("CODEX_HOME") or home / ".codex"), "gemini": home / ".gemini"}
    names = {"claude": "settings.json", "codex": "hooks.json", "gemini": "settings.json"}
    return {p: folder / names[p] for p, folder in folders.items() if folder.is_dir()}


def atomic_write(path, text, original):
    if text == original:
        return
    path = path.resolve()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp_path = Path(stream.name)
        try:
            if path.exists():
                os.chmod(temp_path, stat.S_IMODE(path.stat().st_mode))
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if path.exists() and path.read_text(encoding="utf-8") != original:
                raise RuntimeError(f"{path} changed during the setup. Run it again.")
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def command(name, *args):
    return " ".join(["python3", shlex.quote(str(HERE / name)), *args])


def wanted(provider, download, dcg):
    """[(matcher, command, timeout in seconds)]"""
    shell, edit = SHELL[provider], EDIT[provider]
    out = [(shell, shlex.quote(dcg), 10)] if dcg else []
    out += [(f"{shell}|Read|{edit}" if provider == "claude" else shell, command("guard.py"), 10), (edit, command("keep.py", "hook"), 10)]
    if download:
        out.append((shell, command("download.py", "hook"), 10))
    return out


def ours(handler):
    return str(HERE) in handler.get("command", "")


def merge(data, provider, items):
    """Add what is missing, renew what is ours, leave everything else and its order as it is."""
    groups = data.setdefault("hooks", {}).setdefault("BeforeTool" if provider == "gemini" else "PreToolUse", [])
    for matcher, line, seconds in items:
        handler = {"type": "command", "command": line, "timeout": seconds * 1000 if provider == "gemini" else seconds}
        if provider == "claude" and str(HERE) in line:
            handler["onFailure"] = "block"
        for group in groups:
            found = [h for h in group.get("hooks", []) if h.get("command") == line]
            if found:
                found[0].update(handler)
                if ours(found[0]) and len(group["hooks"]) == 1:
                    group["matcher"] = matcher
                break
        else:
            groups.append({"matcher": matcher, "hooks": [handler]})
    return data


def take_out(data):
    for event, groups in list(data.get("hooks", {}).items()):
        for group in groups:
            group["hooks"] = [h for h in group.get("hooks", []) if not ours(h)]
        data["hooks"][event] = [g for g in groups if g["hooks"]]
        if not data["hooks"][event]:
            del data["hooks"][event]
    return data


def change(path, how):
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(original) if original.strip() else {}
    before = json.dumps(data, ensure_ascii=False)
    data = how(data)
    if json.dumps(data, ensure_ascii=False) == before:
        return False
    if original:
        backup = path.with_name(path.name + ".before-one-chat-kit")
        if not backup.exists():
            shutil.copy2(path, backup)
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", original)
    return True


def dcg_path():
    return shutil.which("dcg") or ""


def dcg_settings():
    """A starting config for dcg, only when this person has none. dcg itself is never installed or updated from here."""
    target = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "dcg" / "config.toml"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(HERE / "dcg.example.toml", target)
        print(f"dcg の設定を置きました: {target}")


def show(found):
    dcg = dcg_path()
    print(f"dcg: {dcg or '入っていません（なくても guard.py が働きます。入れ方は guards/README.md）'}")
    missing = [n for n in ("clamscan", "freshclam") if not shutil.which(n)]
    print("ウイルス検査: " + (f"{'、'.join(missing)} がありません（brew install clamav）" if missing else "使えます"))
    for provider, path in found.items():
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        on = [n for n in ("guard.py", "keep.py", "download.py") if str(HERE / n) in text] + (["dcg"] if "dcg" in text else [])
        print(f"{provider}: {'、'.join(on) or 'まだ何もつながっていません'}  {path}")
    if not found:
        print("Claude Code も Codex も、まだこのパソコンにありません")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("do", choices=("show", "install", "remove"))
    parser.add_argument("--only", action="append", choices=("claude", "codex", "gemini"))
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--no-dcg", action="store_true")
    args = parser.parse_args(argv)
    found = {p: f for p, f in files().items() if not args.only or p in args.only}
    if args.do == "show":
        show(found)
        return 0
    if args.do == "remove":
        for provider, path in found.items():
            if path.exists() and change(path, take_out):
                print(f"外しました: {path}")
        return 0
    if args.download and not (shutil.which("clamscan") and shutil.which("freshclam")):
        print("先に ClamAV を入れてください（Mac: brew install clamav、Linux: apt install clamav）", file=sys.stderr)
        return 2
    dcg = "" if args.no_dcg else dcg_path()
    if dcg:
        subprocess.run([dcg, "--version"], check=True, timeout=10, capture_output=True)
        dcg_settings()
    for provider, path in found.items():
        done = change(path, lambda data: merge(data, provider, wanted(provider, args.download, dcg)))
        print(f"{'つなぎました' if done else 'もうつながっています'}: {path}")
    if not found:
        print("Claude Code か Codex を、先に入れてください", file=sys.stderr)
        return 2
    print("新しいチャットから働きます。試すには: このフォルダの README の「確かめる」")
    return 0


if __name__ == "__main__":
    sys.exit(main())
