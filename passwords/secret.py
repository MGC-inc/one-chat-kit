#!/usr/bin/env python3
"""secret: パスワードを、AIにも画面にも見せずに作って、しまって、使うCLI（Mac）

  secret.py new shop-admin tanaka                          強いパスワードを作ってしまう
  secret.py run shop-admin SHOP_PASSWORD -- ./login.sh     そのCLIにだけ渡す。出力に混ざったら伏せる
  secret.py paste openai                                   コピーしたAPIキーを、見せずにしまう
  secret.py list ／ secret.py guide                        しまったものの名前 ／ AI向けの説明

Make, save and use account passwords without the agent ever seeing them. Any agent (Claude, Codex, scripts) can call it:

  web form    fill   types into a box of the automation Chrome by its agent-browser ref (@e4),
                     after checking the open page belongs to the site
  anything    run    hands the password to a command as an env variable or on stdin, and masks it
  else               in the command's output (CLIs, APIs, config, installers)

Storage: macOS login Keychain, generic password, service "one-chat-kit:<site>", account = the
login. Index of what exists (no secrets): ~/.local/share/one-chat-kit/secrets.json. The password is
never printed, never on a command line (stdin only) and never returned to the agent.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import string
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))   # browser.py and clipboard.py live beside this file

INDEX_PATH = Path(os.environ.get("ONE_CHAT_KIT_DATA", Path.home() / ".local/share/one-chat-kit")) / "secrets.json"   # names only
SERVICE_PREFIX = "one-chat-kit:"
# No quotes, backslash, backtick, $ or space: safe for `security -i` and for every form we have met.
SYMBOLS = "!#%*+-=_@^&"


class PasswordError(RuntimeError):
    pass


def site_key(site: str) -> str:
    """'https://www.Example.com/signup' -> 'example.com'. A bare name stays as given (lowercased)."""
    s = site.strip().lower()
    host = urlparse(s if "//" in s else f"//{s}").hostname or s
    return host[4:] if host.startswith("www.") else host


def same_site(page_host: str, site: str) -> bool:
    """accounts.example.com belongs to example.com; example.com.evil.net does not."""
    h = site_key(page_host)
    return h == site or h.endswith("." + site)


def generate(length: int = 24, symbols: bool = True) -> str:
    groups = [string.ascii_lowercase, string.ascii_uppercase, string.digits] + ([SYMBOLS] if symbols else [])
    alphabet = "".join(groups)
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if all(any(c in g for c in pw) for g in groups):
            return pw


# ---------------------------------------------------------------- Keychain

def _service(site: str) -> str:
    return SERVICE_PREFIX + site


def _security_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def keychain_save(site: str, username: str, password: str, note: str) -> None:
    for value in (site, username, note, password):
        if "\n" in value:
            raise PasswordError("site, username, note and password may not contain newlines")
    # `security -i` reads the command from stdin, so the password never appears in `ps`.
    line = (f"add-generic-password -U -s {_security_quote(_service(site))} -a {_security_quote(username)} "
            f"-l {_security_quote('one-chat-kit: ' + site)} -j {_security_quote(note)} "
            f"-w {_security_quote(password)}\n")
    res = subprocess.run(["/usr/bin/security", "-i"], input=line, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or "error" in (res.stderr + res.stdout).lower():
        raise PasswordError("Keychain refused to save the password (is the login keychain unlocked?)")
    if keychain_read(site, username) != password:
        raise PasswordError("Keychain save could not be read back; nothing was typed")


def keychain_read(site: str, username: str) -> Optional[str]:
    res = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", _service(site), "-a", username, "-w"],
                         capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        return None
    return res.stdout.rstrip("\n")


def keychain_delete(site: str, username: str) -> None:
    if keychain_read(site, username) is None:
        return
    res = subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", _service(site), "-a", username],
                         capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise PasswordError(f"the Keychain did not delete {site} / {username}")


# ---------------------------------------------------------------- index (no secrets)

def load_index() -> Dict[str, Dict[str, Any]]:
    if not INDEX_PATH.exists():
        return {}
    data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    if isinstance(data.get("accounts"), dict):
        return data["accounts"]
    # the first version of this tool kept {site: username}
    return {_index_key(site, user): {"site": site, "username": user} for site, user in data.items()}


def _index_key(site: str, username: str) -> str:
    return f"{site} {username}"


def save_index(entry: Dict[str, Any]) -> None:
    index = load_index()
    key = _index_key(entry["site"], entry["username"])
    index[key] = {**index.get(key, {}), **entry}
    _write_index(index)


def _write_index(index: Dict[str, Dict[str, Any]]) -> None:
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.write_text(json.dumps({"accounts": index}, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    INDEX_PATH.chmod(0o600)


def find_username(site: str, username: Optional[str]) -> str:
    if username:
        return username
    matches = [v["username"] for v in load_index().values() if v["site"] == site]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise PasswordError(f"no saved password for {site}; use `secret.py new` first "
                            "(see `secret.py list`)")
    raise PasswordError(f"{site} has several logins ({', '.join(matches)}); pass --username")


def _saved(site: str, username: Optional[str]) -> tuple:
    known = {v["site"] for v in load_index().values()}
    site = site if site in known else site_key(site)       # a name saved by the first version stays as it was typed
    username = find_username(site, username)
    password = keychain_read(site, username)
    if password is None:
        raise PasswordError(f"the Keychain has no password for {site} / {username}")
    return site, username, password


# ---------------------------------------------------------------- delivery: automation Chrome

def automation_conn(profile_query: str) -> Dict[str, Any]:
    """The automation browser the agent is already using. Never (re)start it here: that would
    throw away the half-filled form."""
    import browser
    alias, profile = browser.resolve(profile_query)
    port = int(profile["port"])
    if not browser._port_open(port):
        raise PasswordError(f"the automation browser for {alias} is not running; "
                            f"`browser.py connect {alias}` and open the form first")
    return {"alias": alias, "email": profile.get("email", ""), "session": f"auto-{alias}", "port": port,
            "dir": str(browser.automation_dir(alias))}


def _agent_browser(conn: Dict[str, Any], commands: List[List[str]]) -> List[Dict[str, Any]]:
    """Run commands through agent-browser batch with the command list on stdin (not argv)."""
    from browser import AGENT_BROWSER
    res = subprocess.run([AGENT_BROWSER, "--session", conn["session"], "--cdp", str(conn["port"]), "batch",
                          "--json", "--bail"], input=json.dumps(commands), capture_output=True, text=True, timeout=60)
    try:
        out = json.loads(res.stdout or "[]")
    except ValueError:
        out = []
    if res.returncode != 0 or not isinstance(out, list) or len(out) != len(commands) \
            or not all(isinstance(r, dict) and r.get("success", True) for r in out):
        # Never echo stdout/stderr: a failed fill could repeat the value.
        raise PasswordError(f"agent-browser could not complete the fill (exit {res.returncode}); "
                            "check the ref with `snapshot -i` and retry")
    return out


def _read_value(result: Dict[str, Any]) -> Optional[str]:
    data = result.get("result", result)
    if isinstance(data, dict):
        for key in ("value", "url", "result", "text"):
            if isinstance(data.get(key), str):
                return data[key]
    return data if isinstance(data, str) else None


def _page_host(conn: Dict[str, Any]) -> str:
    page = urlparse(_read_value(_agent_browser(conn, [["get", "url"]])[0]) or "")
    if page.scheme != "https" and page.hostname not in ("localhost", "127.0.0.1"):
        raise PasswordError("the open page is not https; refusing to type a password where it can be read on the way")
    return page.hostname or ""


def fill_fields(conn: Dict[str, Any], fields: List[str], secret: str, site: Optional[str]) -> Dict[str, Any]:
    if site:
        host = _page_host(conn)
        if not same_site(host, site):
            raise PasswordError(f"the open page is {host or 'unknown'}, not {site}; refusing to type its password")
    commands: List[List[str]] = []
    for ref in fields:
        commands.append(["fill", ref, secret])
        commands.append(["get", "value", ref])
    out = _agent_browser(conn, commands)
    verified = [_read_value(out[i + 1]) == secret for i in range(0, len(out), 2)]
    return {"via": f"automation Chrome {conn['alias']}", "filled": fields, "verified": all(verified)}


# ---------------------------------------------------------------- delivery: commands

def run_with_secret(secret: str, cmd: List[str], env_name: Optional[str], stdin: bool) -> int:
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise PasswordError("give the command after --")
    if not env_name and not stdin:
        raise PasswordError("say how the command gets the password: --env NAME and/or --stdin")
    env = dict(os.environ)
    if env_name:
        env[env_name] = secret
    res = subprocess.run(cmd, env=env, input=(secret + "\n") if stdin else None, capture_output=True, text=True)
    for stream, text in ((sys.stdout, res.stdout), (sys.stderr, res.stderr)):
        stream.write(text.replace(secret, "********"))
    return res.returncode


# ---------------------------------------------------------------- commands

def _report(site: str, username: str, extra: Dict[str, Any]) -> Dict[str, Any]:
    return {"site": site, "username": username, "saved_in": "macOS login Keychain",
            "keychain_service": _service(site), **extra,
            "note": "the password is never shown to you on purpose; it went straight from the Keychain to its target"}


def _deliver(args: argparse.Namespace, site: str, secret: str) -> Dict[str, Any]:
    if getattr(args, "field", None):
        if not args.profile:
            raise PasswordError("--field needs --profile (the automation Chrome the form is open in)")
        return fill_fields(automation_conn(args.profile), args.field, secret, site)
    return {}


def cmd_new(args: argparse.Namespace) -> Dict[str, Any]:
    site = site_key(args.site)
    username = args.username or args.user
    if not username and args.profile:
        username = automation_conn(args.profile)["email"] if args.field else _profile_email(args.profile)
    if not username:
        raise PasswordError("pass --username (the login/email for the account)")
    if keychain_read(site, username) is not None and not args.replace:
        raise PasswordError(f"{site} already has a saved password for {username}; use `secret.py fill` or `run` "
                            "to use it, or --replace to make a new one")
    password = generate(args.length, symbols=not args.no_symbols)
    created = time.strftime("%Y-%m-%d %H:%M")
    # Save before typing: if the sign-up then fails half-way, the password is not lost.
    keychain_save(site, username, password, f"made by one-chat-kit {created} for {args.url or site}")
    save_index({"site": site, "username": username, "url": args.url or "", "profile": args.profile or "",
                "created": created, "status": "saved, not yet submitted"})
    return _report(site, username, {"created": True, **_deliver(args, site, password)})


def _profile_email(query: str) -> str:
    import browser
    return browser.resolve(query)[1].get("email", "")


def cmd_fill(args: argparse.Namespace) -> Dict[str, Any]:
    site, username, password = _saved(args.site, args.username)
    return _report(site, username, _deliver(args, site, password))


def cmd_mark(args: argparse.Namespace) -> Dict[str, Any]:
    site, username, _ = _saved(args.site, args.username)
    entry = {"site": site, "username": username, "status": args.status, "updated": time.strftime("%Y-%m-%d %H:%M")}
    save_index(entry)
    return entry


def cmd_delete(args: argparse.Namespace) -> Dict[str, Any]:
    known = {v["site"] for v in load_index().values()}
    site = args.site if args.site in known else site_key(args.site)
    username = find_username(site, args.username)
    keychain_delete(site, username)
    index = load_index()
    index.pop(_index_key(site, username), None)
    _write_index(index)
    return {"site": site, "username": username, "deleted": True}


def cmd_list() -> List[Dict[str, Any]]:
    rows = []
    for entry in load_index().values():
        rows.append({**entry, "in_keychain": keychain_read(entry["site"], entry["username"]) is not None})
    return sorted(rows, key=lambda r: (r["site"], r["username"]))


def command_password(args: argparse.Namespace) -> int:
    try:
        action = args.password_command
        if action == "list":
            rows = cmd_list()
            if args.json:
                print(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2))
            elif not rows:
                print("no saved passwords yet")
            else:
                for r in rows:
                    print(f"{r['site']:<28} {r['username']:<36} {r.get('status', ''):<26} "
                          f"{'keychain ok' if r['in_keychain'] else 'MISSING from keychain'}")
            return 0
        if action == "guide":
            print(GUIDE)
            return 0
        if action == "paste":
            import clipboard
            return clipboard.command(args)
        if action == "run":
            _, _, password = _saved(args.site, args.username)
            return run_with_secret(password, args.cmd, args.env, args.stdin)
        handler = {"new": cmd_new, "fill": cmd_fill, "mark": cmd_mark, "delete": cmd_delete}[action]
        print(json.dumps(handler(args), ensure_ascii=False, indent=2))
        return 0
    except PasswordError as exc:
        print(f"secret: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="secret.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    psub = p.add_subparsers(dest="password_command", required=True)

    def targets(q: argparse.ArgumentParser, plain_type: bool = False) -> None:
        q.add_argument("--profile", help="automation Chrome profile alias (with --field)")
        q.add_argument("--field", action="append", default=[], help="box ref from `agent-browser snapshot -i` "
                                                                    "(repeat for a confirm box)")

    q = psub.add_parser("new", help="make a strong password, save it in the Keychain, optionally fill/type it")
    q.add_argument("site", help="site, app or service the account is for (URL or name, e.g. example.com)")
    q.add_argument("user", nargs="?", help="login/email, same as --username")
    q.add_argument("--username", help="login/email (default: the profile's email)")
    q.add_argument("--url", help="sign-up URL, kept as a note")
    q.add_argument("--length", type=int, default=24)
    q.add_argument("--no-symbols", action="store_true", help="letters and digits only, for picky sites")
    q.add_argument("--replace", action="store_true", help="overwrite the saved password (password change)")
    targets(q)

    q = psub.add_parser("fill", help="fill a saved password into automation-Chrome boxes")
    q.add_argument("site")
    q.add_argument("--username", help="only when the site has several saved logins")
    targets(q)

    q = psub.add_parser("run", help="run a command with the password as an env variable and/or on stdin, "
                                    "masked in its output")
    q.add_argument("site")
    q.add_argument("--username")
    q.add_argument("--env", help="environment variable name to put the password in")
    q.add_argument("--stdin", action="store_true", help="also/instead write the password to the command's stdin")
    q.add_argument("cmd", nargs="*", help="after --: the command and its arguments")

    q = psub.add_parser("mark", help="record what happened, e.g. --status 'account created'")
    q.add_argument("site")
    q.add_argument("--username")
    q.add_argument("--status", required=True)

    q = psub.add_parser("delete", help="delete a saved password from the Keychain")
    q.add_argument("site")
    q.add_argument("--username", help="only when the site has several saved logins")

    q = psub.add_parser("paste", help="save the API key you just copied, without showing it")
    q.add_argument("name", nargs="?", help="what the key is for, e.g. openai (left out: choose in a window)")
    q.add_argument("--description", help="one short line about what it is used for (not the key)")
    q.add_argument("--dry-run", action="store_true", help="only check that the clipboard holds one API key")

    for name_, help_ in (("list", "saved accounts (never the passwords)"), ("guide", "how agents use this")):
        q = psub.add_parser(name_, help=help_)
    for q in psub.choices.values():
        q.add_argument("--json", action="store_true", help="(output is JSON already, except list)")
        q.set_defaults(func=command_password)
    return p


GUIDE = """secret.py: passwords for the user's accounts without ever seeing them (any agent)

Never type a password yourself, never ask for one, never read one out of the Keychain.

New account (a strong password is made, saved in the Keychain FIRST, then used):
  web form: open it in the automation Chrome (`browser.py connect <profile>`), then
    secret.py new <site> --username EMAIL --profile <alias> --field @e4 --field @e5
    (@e5 = the "confirm password" box). Password forms always go through the automation Chrome,
    also when you otherwise drive the real Chrome.
  no web form (API, CLI, config): secret.py new <site> --username NAME
    then use it with `secret.py run` below.
Use a saved one:
  secret.py fill <site> --profile <alias> --field @e4         log in on a web form
  secret.py run <site> --env DB_PASSWORD -- psql ...           command gets it as env var
  secret.py run <site> --stdin -- some-cli login               command gets it on stdin
After the site confirms: secret.py mark <site> --status "account created"
See what exists:        secret.py list

If a site needs something only the user can do (an SMS code, a CAPTCHA), stop and ask the user in the chat. Never try
to get past a CAPTCHA. Accept a site's terms only when the user asked for the account.

An API key the user copied:   secret.py paste <name>          then   secret.py run <name> --env API_KEY -- <command>
"""


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(__doc__)
        return 0
    # the short form of the first version: run SITE VARIABLE -- command
    if argv[0] == "run" and len(argv) > 4 and argv[3] == "--" and not argv[2].startswith("-"):
        argv[2:3] = ["--env", argv[2]]
    # everything after -- belongs to the command, whatever it looks like
    cut = argv.index("--") if argv[0] == "run" and "--" in argv else len(argv)
    args = build_parser().parse_args(argv[:cut])
    if argv[cut + 1:]:
        args.cmd = argv[cut + 1:]
    if sys.platform != "darwin" and args.password_command != "guide":
        print("secret: Macのキーチェーンを使うため、今はMacだけで動きます", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
