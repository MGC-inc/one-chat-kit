#!/usr/bin/env python3
"""download: GitHubのファイルを、ウイルス検査をしてから受け取るCLI

  download.py get https://github.com/owner/repo 置き場所     いったん別の場所に落とし、検査に通ったものだけを渡す
  download.py clone owner/repo 置き場所 --ref v1.2           get と同じ。版を選べる
  download.py download https://github.com/... 置き場所       ファイル一つを受け取る
  download.py hook                                           検査を通らない受け取り方を止める（PreToolUse フック）

検査には無料の ClamAV を使う（Mac: brew install clamav、Linux: apt install clamav）。ウイルスの一覧は一日一回、自動で新しくする。
見つけられるのは、すでに知られているウイルスだけ。検査に通っても、安全だという証明にはならない。
"""

import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:      # Windows
    fcntl = None

STATE = Path(os.environ.get("ONE_CHAT_KIT_DATA", Path.home() / ".local/share/one-chat-kit")) / "github-scan"
SIGNATURES = STATE / "signatures"
TRUSTED_BIN_DIRS = (Path("/opt/homebrew/bin"), Path("/usr/bin"), Path("/usr/local/bin"),
                    Path("/usr/local/clamav/bin"))


def trusted_tool(name, required=True):
    for directory in TRUSTED_BIN_DIRS:
        executable = directory / name
        if os.access(executable, os.X_OK) and executable.is_file():
            return str(executable)
    if required:
        raise RuntimeError(f"{name} がありません。Macなら brew install clamav git、Linuxなら apt install clamav git で入れてください")
    return None


ASSET_HOSTS = {"github.com", "www.github.com", "raw.githubusercontent.com", "gist.github.com",
               "gist.githubusercontent.com", "codeload.github.com", "api.github.com",
               "objects.githubusercontent.com", "release-assets.githubusercontent.com"}


def github_repo(source):
    if "/" in source and "://" not in source and not source.startswith(("git@", "git+", "github:", "gh:")):
        slug = source
    else:
        slug = source.removeprefix("github:").removeprefix("gh:")
        slug = re.sub(r"^(?:git\+)?(?:https://(?:www\.)?github\.com/|git@github\.com:)", "", slug)
    slug = slug.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"(?!(?:\.|\.\.)/)[\w.-]+/(?!\.{1,2}$)[\w.-]+", slug, re.ASCII):
        raise ValueError("Use OWNER/REPO or an HTTPS GitHub repository URL.")
    return "https://github.com/" + slug + ".git"


def update_signatures():
    SIGNATURES.mkdir(mode=0o700, parents=True, exist_ok=True)
    conf = STATE / "freshclam.conf"
    if not conf.exists():
        conf.write_text("DatabaseMirror database.clamav.net\nChecks 1\n", encoding="utf-8")
    with (STATE / "refresh.lock").open("a") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = STATE / "refreshed"
        if stamp.exists() and time.time() - stamp.stat().st_mtime < 86400:
            return
        freshclam = trusted_tool("freshclam")
        try:
            result = subprocess.run([freshclam, f"--config-file={conf}", f"--datadir={SIGNATURES}"],
                                    timeout=120, text=True, capture_output=True)
            if not result.returncode:
                stamp.touch()
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 7 * 86400:
            raise RuntimeError("ウイルスの一覧を新しくできなかったので、渡しませんでした。つながりを確かめて、もう一度実行してください。")
        print("Using the last successful ClamAV update because the refresh failed.", flush=True)


def scan(path):
    update_signatures()
    scanner = trusted_tool("clamscan")
    result = subprocess.run([scanner, f"--database={SIGNATURES}", "--recursive", "--infected",
                             "--follow-dir-symlinks=0", "--follow-file-symlinks=0",
                             "--alert-encrypted=yes", "--alert-exceeds-max=yes", "--",
                             str(path)], timeout=900, text=True, capture_output=True,
                            env={**os.environ, "LC_ALL": "C"})
    print(result.stdout.rstrip())
    signatures = re.search(r"(?m)^Known viruses: [1-9]\d*$", result.stdout)
    files = re.search(r"(?m)^Scanned files: [1-9]\d*$", result.stdout)
    if result.returncode != 0 or not (signatures and files):
        if result.stderr.strip():
            print(result.stderr.rstrip(), file=sys.stderr)
        raise RuntimeError("検査に通らなかったので、渡しませんでした。")


def fetch_repo(url, ref, checkout):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")
    command = [trusted_tool("git"), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    gh = trusted_tool("gh", required=False)
    if gh:
        command += ["-c", f"credential.https://github.com.helper=!{gh} auth git-credential"]
    if not ref.startswith("-") and re.fullmatch(r"[\w./-]+", ref):
        subprocess.run([*command, "check-ref-format", "--allow-onelevel", ref], env=env, check=True)
    else:
        raise ValueError("Use a valid branch, tag, or commit for --ref.")
    subprocess.run([*command, "init", "--quiet", str(checkout)], env=env, check=True)
    git = [*command, "-C", str(checkout)]
    subprocess.run([*git, "remote", "add", "origin", url], env=env, check=True)
    subprocess.run([*git, "fetch", "--no-tags", "--depth=1", "origin", ref], env=env, check=True, timeout=180)
    subprocess.run([*git, "checkout", "--quiet", "--detach", "FETCH_HEAD"], env=env, check=True, timeout=120)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], env=env, text=True).strip()


def check_checkout(path):
    for directory, dirs, files in os.walk(path):
        for name in dirs + files:
            entry = Path(directory) / name
            if entry.is_symlink() and not entry.resolve().is_relative_to(path):
                raise ValueError(f"Git checkout contains a symlink outside the repository: {entry.relative_to(path)}")


def publish(staged, target):
    """Publish without replacing a destination created by a concurrent scan."""
    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(staged), os.fsencode(target)
    if sys.platform == "darwin":
        result = libc.renamex_np(source, destination, 4)  # RENAME_EXCL
    elif sys.platform == "linux":
        result = libc.renameat2(-100, source, -100, destination, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        os.rename(staged, target)      # Windows refuses to replace what is there
        return
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


GITHUB = re.compile(r"(?:github\.com|githubusercontent\.com)(?:[/:]|$)|\bgithub:", re.I)
SHORTHAND = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[\w.-]+(?:#[\w./-]+)?$")
DOWNLOADERS = {"curl", "wget"}
INTERPRETERS = {"bash", "sh", "zsh", "fish", "python", "python3", "ruby", "node"}
INSTALLERS = {"npm", "npx", "pnpm", "yarn", "bun", "bunx", "pip", "pip3", "pipx",
              "uv", "uvx", "poetry", "pipenv", "cargo", "go", "brew", "deno"}
INSTALL_ACTIONS = {"install", "i", "add", "get", "dlx", "x", "exec", "tap"}
IMPLICIT_INSTALL = {"npx", "bunx", "uvx"}


def install_attempt(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        # Incomplete quoting should never turn an obvious install into an allow.
        tokens = command.split()
    for index, word in enumerate(tokens):
        tool = Path(word.strip("()")).name.lower()
        if tool not in DOWNLOADERS | INTERPRETERS | INSTALLERS | {"git", "gh"}:
            continue
        end = next((i for i in range(index + 1, len(tokens))
                    if re.fullmatch(r"[;&|]+", tokens[i])), len(tokens))
        args = tokens[index + 1:end]
        sources = [arg for arg in args if GITHUB.search(arg)]
        if tool == "git" and "clone" in args and (sources or any(a.startswith("gh:") for a in args)):
            return True
        piped = end < len(tokens) and "|" in tokens[end]
        if tool == "gh" and (args[:2] in (["repo", "clone"], ["release", "download"]) or
                             args[:2] == ["extension", "install"] and any(
                                 GITHUB.search(arg) or SHORTHAND.fullmatch(arg) for arg in args[2:]
                             ) or args[:1] == ["api"] and (piped or any(">" in a for a in args))):
            return True
        if tool in DOWNLOADERS and sources:
            # GitHub's JSON API is also used for metadata lookups.
            api_lookup = all("://api.github.com/" in source for source in sources)
            if (not api_lookup or any(a in {">", ">>", "-o", "-O", "--output", "--output-document"}
                                     or a.startswith(("--output=", "--output-document=")) for a in args)
                    or piped):
                return True
        if tool in INSTALLERS and (tool in IMPLICIT_INSTALL or INSTALL_ACTIONS.intersection(args)):
            if sources or tool in {"npm", "npx", "pnpm", "yarn", "bun", "bunx", "brew"} and any(
                SHORTHAND.fullmatch(arg) or tool == "brew" and arg.count("/") == 2 and not arg.startswith(("/", "."))
                for arg in args
            ):
                return True
        if tool in INTERPRETERS and sources:
            return True
    return False


def hook(event):
    """Why this command must wait, or None."""
    inputs = event.get("tool_input") or {}
    command = inputs.get("command") or inputs.get("cmd") or ""
    if not isinstance(command, str) or not install_attempt(command):
        return None
    me = shlex.quote(str(Path(__file__).resolve()))
    return (f"GitHubから受け取るときは、先にウイルス検査を通す。リポジトリ: python3 {me} clone 持ち主/名前 置き場所 ／ "
            f"ファイル: python3 {me} download アドレス 置き場所 。検査に通ったら、その場所から入れる")


def run_hook():
    payload = {}
    try:
        payload = json.load(sys.stdin)
        reason = hook(payload)
    except Exception as error:   # 確かめられなかったときは、通さない
        reason = f"受け取り方を確かめられなかった（{error}）"
    if not reason:
        return
    if isinstance(payload, dict) and payload.get("tool_name") in {"run_shell_command", "run-shell-command"}:      # Gemini CLI
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}, ensure_ascii=False))


def get(address, destination):
    """The first version's name for clone; it takes only a full GitHub address."""
    if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+?(?:\.git)?/?", address):
        raise SystemExit("https://github.com/持ち主/名前 の形で書いてください")
    main(["clone", address, str(destination)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("clone", "get", "download"):
        cmd = commands.add_parser(name)
        cmd.add_argument("source")
        cmd.add_argument("destination", type=Path)
        if name != "download":
            cmd.add_argument("--ref", default="HEAD")
    commands.add_parser("hook")
    args = parser.parse_args(argv)
    if args.action == "hook":
        return run_hook()
    target = args.destination.expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    target = target.parent.resolve(strict=True) / target.name
    if os.path.lexists(target):
        raise ValueError(f"Destination already exists: {target}")
    with tempfile.TemporaryDirectory(prefix=".github-scan-", dir=target.parent) as temporary:
        staged = Path(temporary) / target.name
        commit = None
        if args.action != "download":
            commit = fetch_repo(github_repo(args.source), args.ref, staged)
            check_checkout(staged)
        else:
            url = urlsplit(args.source)
            if url.scheme != "https" or url.hostname not in ASSET_HOSTS or url.username or url.password or url.port:
                raise ValueError("Use an HTTPS URL on a GitHub download host.")
            subprocess.run([trusted_tool("curl"), "--disable", "--fail", "--silent", "--show-error",
                            "--location", "--proto", "=https", "--proto-redir", "=https",
                            "--max-time", "180", "--output", str(staged), "--", args.source],
                           check=True, timeout=185)
        scan(staged)
        if os.path.lexists(target):
            raise ValueError(f"Destination appeared during scan: {target}")
        publish(staged, target)
        if commit:
            print(f"受け取った版: {commit}")
        print(f"検査に通りました: {target}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc))
