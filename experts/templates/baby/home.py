#!/usr/bin/env python3
"""Where this agent is allowed to live.

An ejected agent runs on its own, wherever it was deployed — but it does not run just anywhere.
It claims a home once, records a signed fingerprint of that home, and from then on refuses to
start if the fingerprint no longer matches. A copy of this folder dropped on another box, or a
clone of its repo pulled somewhere it was never authorized, will not run.

    python3 bin/home.py --claim        # first run on the target machine: bind here
    python3 bin/home.py --status       # what home is recorded, and does this place match
    python3 bin/home.py --declare      # refresh the check-in the parent reads
    python3 bin/home.py --claim --token <T>   # re-home after `expert.py rehome <slug>`

THREAT MODEL — say it plainly. The signing secret ships with the agent (AGENT_HOME_SECRET), so
anyone with full read access to this folder can forge a claim. This is tamper-EVIDENCE and
accident-prevention, not DRM: it stops a stray copy, a forgotten staging clone, or a restored
backup from quietly running as the real agent, and it makes an unauthorized move visible to the
parent at its next verification. It does not stop a determined operator who holds the files.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import platform
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDENTITY = ROOT / "home.json"           # issued by the parent, committed
LOCK = ROOT / "home.lock.json"          # written on claim, committed — the binding itself
DECLARATION = ROOT / ".agent-home" / "declaration.json"   # what the parent reads back
SECRET_ENV = "AGENT_HOME_SECRET"

EXIT_NOT_HOME = 78                      # EX_CONFIG — this machine is not this agent's home


class HomeError(RuntimeError):
    pass


# ---- identity + secret -----------------------------------------------------

def identity() -> dict:
    if not IDENTITY.exists():
        raise HomeError(f"missing {IDENTITY.name} — this folder was not produced by `expert.py eject`")
    return json.loads(IDENTITY.read_text(encoding="utf-8"))


def secret() -> bytes:
    raw = os.environ.get(SECRET_ENV, "").strip()
    if not raw:
        env_file = ROOT / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == SECRET_ENV:
                    raw = value.strip().strip('"').strip("'")
                    break
    if not raw:
        raise HomeError(
            f"{SECRET_ENV} is not set. It was printed when this agent was ejected; put it in .env "
            "or the environment. Without it this agent cannot prove where it lives.")
    return raw.encode("utf-8")


def sign(payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(secret(), body.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(payload: dict, signature: str) -> bool:
    return hmac.compare_digest(sign(payload), signature or "")


# ---- fingerprint -----------------------------------------------------------

def git_remote() -> str:
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                              capture_output=True, text=True, timeout=15)
    except Exception:
        return ""
    url = done.stdout.strip() if done.returncode == 0 else ""
    # git@host:owner/repo.git and https://host/owner/repo are the same home.
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    if url.startswith("git@"):
        url = "https://" + url[4:].replace(":", "/", 1)
    return url.lower()


def fingerprint() -> dict:
    """What identifies this place. Deliberately coarse — a machine reinstall or a repo move is
    meant to trip the check and require a human decision, not be papered over."""
    return {
        "host": socket.gethostname().lower(),
        "path": str(ROOT),
        "remote": git_remote(),
        "platform": f"{platform.system()}/{platform.machine()}".lower(),
    }


def policy_fields() -> list:
    fields = (identity().get("policy") or {}).get("fields")
    if isinstance(fields, list) and fields:
        return [f for f in fields if isinstance(f, str)]
    return ["host", "path", "remote"]


# ---- claim / enforce -------------------------------------------------------

def load_lock() -> dict:
    if not LOCK.exists():
        return {}
    try:
        return json.loads(LOCK.read_text(encoding="utf-8"))
    except Exception:
        return {}


def mismatches(lock: dict, current: dict) -> list:
    claimed = lock.get("fingerprint") or {}
    out = []
    for field in policy_fields():
        want, got = claimed.get(field, ""), current.get(field, "")
        # An empty claimed value means the field was unknowable at claim time (e.g. no git remote
        # yet). Treat it as "not part of the binding" rather than as a mismatch on every run.
        if want and want != got:
            out.append(f"{field}: claimed {want!r}, running in {got!r}")
    return out


def claim(token: str = "") -> dict:
    ident = identity()
    lock = load_lock()
    if lock:
        if not token:
            raise HomeError(
                f"{ident['slug']} already claimed a home at {(lock.get('fingerprint') or {}).get('host')}:"
                f"{(lock.get('fingerprint') or {}).get('path')}.\n"
                "Moving it needs the parent's authorization: run "
                f"`expert.py rehome {ident['slug']}` and pass the token with --token.")
        check_rehome_token(ident, token)
    current = fingerprint()
    payload = {"agent_id": ident["agent_id"], "claimed_at": iso_now(), "fingerprint": current}
    lock = {**payload, "sig": sign(payload)}
    LOCK.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    declare(claimed=lock)
    return lock


def check_rehome_token(ident: dict, token: str) -> None:
    """A re-home token is issued by the parent and burned here, so one token moves the agent once."""
    try:
        nonce, expires, sig = token.split(".", 2)
        expires_at = int(expires)
    except Exception:
        raise HomeError("re-home token is malformed")
    if not hmac.compare_digest(sign({"rehome": ident["agent_id"], "nonce": nonce, "expires": expires_at}), sig):
        raise HomeError("re-home token is not signed by this agent's parent")
    if expires_at < int(time.time()):
        raise HomeError("re-home token has expired — issue a new one")
    used = ROOT / ".agent-home" / "used-tokens.json"
    seen = json.loads(used.read_text(encoding="utf-8")) if used.exists() else []
    if nonce in seen:
        raise HomeError("re-home token has already been used")
    used.parent.mkdir(parents=True, exist_ok=True)
    used.write_text(json.dumps(sorted(set(seen) | {nonce}), indent=2) + "\n", encoding="utf-8")


def enforce() -> dict:
    """Called by run.py before any work. Raises SystemExit when this is not the agent's home."""
    ident = identity()
    lock = load_lock()
    if not lock:
        raise SystemExit(
            f"[{ident['slug']}] no home claimed yet. This agent will not run until it is told where "
            f"it lives:\n    python3 bin/home.py --claim")
    payload = {k: lock.get(k) for k in ("agent_id", "claimed_at", "fingerprint")}
    if not verify(payload, lock.get("sig", "")):
        raise SystemExit(
            f"[{ident['slug']}] home.lock.json does not verify against {SECRET_ENV}. Either the lock "
            "was edited, or this copy holds the wrong secret. Refusing to run.")
    if lock.get("agent_id") != ident.get("agent_id"):
        raise SystemExit(f"[{ident['slug']}] home lock belongs to a different agent. Refusing to run.")
    bad = mismatches(lock, fingerprint())
    if bad:
        raise SystemExit(
            f"[{ident['slug']}] this is not where this agent lives:\n  " + "\n  ".join(bad) +
            "\nIf the move is intentional: `expert.py rehome " + ident["slug"] +
            "` on the parent, then `python3 bin/home.py --claim --token <T>` here." )
    return lock


# ---- declaration (what the parent reads) -----------------------------------

def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def declare(claimed: dict = None, ran_at: str = "") -> dict:
    """Write the signed check-in. The parent reads this — from the repo remote or the path it
    knows — to confirm the agent is alive and still living where it said it would."""
    ident = identity()
    lock = claimed or load_lock()
    payload = {
        "agent_id": ident["agent_id"],
        "slug": ident["slug"],
        "runtime_version": ident.get("runtime_version", ""),
        "claimed_at": lock.get("claimed_at", ""),
        "fingerprint": lock.get("fingerprint") or fingerprint(),
        "declared_at": iso_now(),
        "last_run_at": ran_at or (load_declaration().get("last_run_at") or ""),
    }
    record = {**payload, "sig": sign(payload)}
    DECLARATION.parent.mkdir(parents=True, exist_ok=True)
    DECLARATION.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if os.environ.get("AGENT_CHECKIN_PUSH", "").strip() in ("1", "true", "yes"):
        push_declaration(ident)
    return record


def load_declaration() -> dict:
    if not DECLARATION.exists():
        return {}
    try:
        return json.loads(DECLARATION.read_text(encoding="utf-8"))
    except Exception:
        return {}


def push_declaration(ident: dict) -> bool:
    """Commit and push the check-in. Git is the transport on purpose: the parent needs no inbound
    network path to this machine, and the push is itself evidence of where the agent is running."""
    rel = str(DECLARATION.relative_to(ROOT))
    try:
        subprocess.run(["git", "-C", str(ROOT), "add", rel], check=True, capture_output=True, timeout=30)
        status = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", rel],
                                capture_output=True, text=True, timeout=30)
        if not status.stdout.strip():
            return True                       # nothing changed; already declared
        subprocess.run(["git", "-C", str(ROOT), "commit", "-q", "-m",
                        f"{ident['slug']}: check-in {iso_now()}"], check=True, capture_output=True, timeout=30)
        pushed = subprocess.run(["git", "-C", str(ROOT), "push", "-q"], capture_output=True, text=True, timeout=120)
        if pushed.returncode != 0:
            # First push from a fresh clone/eject has no upstream yet — set it rather than making
            # the operator run one manual git command before check-ins start working.
            branch = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--abbrev-ref", "HEAD"],
                                    capture_output=True, text=True, timeout=30).stdout.strip() or "main"
            subprocess.run(["git", "-C", str(ROOT), "push", "-q", "-u", "origin", branch],
                           check=True, capture_output=True, timeout=120)
        return True
    except Exception as exc:
        print(f"[{ident['slug']}] check-in push failed: {exc}", file=sys.stderr)
        return False


# ---- cli -------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Home binding for this agent")
    parser.add_argument("--claim", action="store_true", help="Bind this agent to the machine it is on now")
    parser.add_argument("--token", default="", help="Re-home token from `expert.py rehome <slug>`")
    parser.add_argument("--status", action="store_true", help="Show the claimed home and whether this place matches")
    parser.add_argument("--declare", action="store_true", help="Rewrite the signed check-in")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        if args.claim:
            lock = claim(args.token)
            fp = lock["fingerprint"]
            print(f"claimed: {fp['host']}:{fp['path']}" + (f" ({fp['remote']})" if fp["remote"] else ""))
            return 0
        if args.declare:
            record = declare()
            print(json.dumps(record, indent=2) if args.json else f"declared at {record['declared_at']}")
            return 0
        lock, current = load_lock(), fingerprint()
        bad = mismatches(lock, current) if lock else ["no home claimed yet"]
        if args.json:
            print(json.dumps({"claimed": lock.get("fingerprint"), "current": current, "issues": bad}, indent=2))
        else:
            print(f"claimed: {lock.get('fingerprint') or '(none)'}")
            print(f"current: {current}")
            print("home OK" if lock and not bad else "NOT AT HOME: " + "; ".join(bad))
        return 0 if lock and not bad else 1
    except HomeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_NOT_HOME


if __name__ == "__main__":
    raise SystemExit(main())
