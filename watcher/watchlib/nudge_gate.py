"""Who may attach Nudge: only the user, by typing it, or a launch they explicitly asked for.

A program can start a chat with `/nudge` as its first message, and the transcript cannot tell that from a person
typing it. So this gate looks at the session's own process instead:

- a session whose launch command line carries `/nudge` or `$nudge` was started by a program with Nudge on. It
  may attach only with an explicit grant: a grant recorded by `watcher.py nudge launch --because "<the user's own
  words>"` for that exact prompt, or ONE_CHAT_NUDGE_GRANT=<request ref> in its environment. Every grant is logged.
- headless sessions and sub-agents (claude -p / --print, SDK entrypoints, codex exec) never attach.
- a Claude Remote Control chat looks headless but is not:
  it may attach when `/nudge` is a later message, not the chat's opening prompt (see remote_control).
- `watcher.py nudge launch` refuses a second chat for the same task within 30 minutes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

DUPLICATE_WINDOW_S = 30 * 60
GRANT_TTL_S = 30 * 60
NUDGE_IN_LAUNCH = re.compile(r"(?:^|\s)['\"]?[/$]nudge(?=\s|['\"]|$)", re.I)
HEADLESS = re.compile(r"(?:^|\s)(?:-p|--print)(?:\s|$)")
SDK_ENTRYPOINTS = ("sdk-cli", "sdk-ts", "sdk-py", "sdk")
REMOTE_WORKER = re.compile(r"(?:^|\s)--sdk-url(?:\s|=)")


def _store(root: Path) -> Path:
    return Path(root) / "nudge-launches.json"


def _load(root: Path) -> dict:
    try:
        data = json.loads(_store(root).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root: Path, data: dict) -> None:
    Path(root).mkdir(parents=True, exist_ok=True)
    tmp = _store(root).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(_store(root))


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def task_hash(agent: str, where: str, task: str) -> str:
    return hashlib.sha256(f"{agent}|{where}|{_norm(task).lower()}".encode()).hexdigest()[:16]


# ── the session's own process ──────────────────────────────────────────────

def _ps(pid: int, field: str, run: Callable = subprocess.run) -> str:
    try:
        res = run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def session_command_line(host: str, session: str, run: Callable = subprocess.run) -> Optional[str]:
    """The command line that started this chat's agent process, or None when it can't be found."""
    if host == "claude":
        from .attach import claude_registry
        entry, _ = claude_registry(session)
        pid = int((entry or {}).get("pid") or 0)
        return _ps(pid, "command", run) or None if pid else None
    pid = os.getppid()  # codex: walk up from this shell to the codex process that runs the chat
    for _ in range(12):
        cmd = _ps(pid, "command", run)
        if not cmd:
            return None
        if re.search(r"(?:^|/)codex(?:\s|$)", cmd.split(" --", 1)[0]) or cmd.split()[0].endswith("/codex"):
            return cmd
        parent = _ps(pid, "ppid", run)
        if not parent.isdigit() or int(parent) <= 1:
            return None
        pid = int(parent)
    return None


def remote_control(host: str, session: str, command_line: str, registry: Optional[dict] = None) -> bool:
    """True for a Claude Remote Control chat: the worker `claude rc` starts for a chat the user drives from a
    phone or the web. Its process looks headless (`--print`, entrypoint sdk-cli) but a person is typing into it.
    Evidence is the process and Claude's own registry, not the environment: the worker's `--sdk-url` flag plus a
    registry entry of kind "interactive" that carries a bridgeSessionId. A plain `claude -p` or SDK script has
    neither."""
    if host != "claude" or not REMOTE_WORKER.search(command_line or ""):
        return False
    if registry is None:
        from .attach import claude_registry
        registry, _ = claude_registry(session)
    return bool(registry) and registry.get("kind") == "interactive" and bool(registry.get("bridgeSessionId"))


def is_headless(host: str, command_line: str, env: dict) -> Optional[str]:
    if any(str(env.get("CLAUDE_CODE_ENTRYPOINT") or "").startswith(e) for e in SDK_ENTRYPOINTS):
        return f"SDK entrypoint ({env.get('CLAUDE_CODE_ENTRYPOINT')})"
    if host == "claude" and HEADLESS.search(command_line or ""):
        return "headless claude (-p/--print)"
    if host == "codex" and re.search(r"(?:^|\s)exec(?:\s|$)", command_line or ""):
        return "headless codex exec"
    return None


# ── grants and launches ────────────────────────────────────────────────────

def record_grant(root: Path, *, agent: str, where: str, task: str, prompt: str, because: str, by: str,
                 now: Optional[float] = None) -> dict:
    """Refuse a duplicate (same agent, place and task within 30 min); otherwise record the launch and its grant."""
    because = _norm(because)
    if not because:
        raise ValueError("--because needs the user's own words asking for Nudge on these chats")
    now = now if now is not None else time.time()
    data = _load(root)
    key = task_hash(agent, where, task)
    recent = [l for l in data.get("launches", []) if l.get("hash") == key and now - float(l.get("at", 0)) < DUPLICATE_WINDOW_S]
    if recent:
        raise ValueError(f"duplicate: a chat for this task was launched {int((now - recent[-1]['at']) // 60)} min ago "
                         f"(grant {recent[-1]['grant']}); not launching another within 30 min")
    grant = {"id": "g-" + uuid.uuid4().hex[:10], "prompt": _norm(prompt), "because": because, "by": by,
             "agent": agent, "where": where, "at": now, "used_by": None}
    data.setdefault("grants", []).append(grant)
    data.setdefault("launches", []).append({"hash": key, "at": now, "grant": grant["id"], "task": _norm(task)[:200]})
    data["grants"], data["launches"] = data["grants"][-500:], data["launches"][-500:]
    _save(root, data)
    return grant


def touch_grant(grant_id: str, root: Optional[Path] = None, now: Optional[float] = None) -> bool:
    """Restart a grant's 30-min window when its launch actually starts (a queued launch may start later)."""
    from .attach import STATE_ROOT
    root = Path(root or STATE_ROOT)
    data = _load(root)
    for g in data.get("grants", []):
        if g.get("id") == grant_id:
            g["at"] = now if now is not None else time.time()
            _save(root, data)
            return True
    return False


def release_grant(grant_id: str, root: Optional[Path] = None) -> bool:
    """A queued launch that was cancelled never started: its launch no longer counts for the 30-min duplicate guard,
    so pressing ▶ again works."""
    if not grant_id:
        return False
    from .attach import STATE_ROOT
    root = Path(root or STATE_ROOT)
    data = _load(root)
    before = len(data.get("launches", []))
    data["launches"] = [l for l in data.get("launches", []) if l.get("grant") != grant_id]
    if len(data["launches"]) == before:
        return False
    _save(root, data)
    return True


def claim_grant(root: Path, command_line: str, session: str, now: Optional[float] = None) -> Optional[dict]:
    """The unused, unexpired grant whose launch prompt is in this chat's command line; marked used by `session`."""
    now = now if now is not None else time.time()
    data = _load(root)
    line = _norm(command_line)
    for g in reversed(data.get("grants", [])):
        if g.get("used_by") in (None, session) and now - float(g.get("at", 0)) < GRANT_TTL_S and g.get("prompt") \
                and g["prompt"] in line:
            g["used_by"] = session
            _save(root, data)
            return g
    return None


def typed_after_launch(path, host: str, session: str) -> bool:
    """True when the latest Nudge control message in the chat is not its first user message. A launcher's
    `/nudge` is always the first message; a later `/nudge` (or `/nudge reset`) is the user typing it."""
    from .attach_consent import latest_control
    if not path:
        return False
    latest = latest_control(path, host, session, "nudge")
    if not latest or latest["action"] != "on":
        return False
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        payload = rec.get("payload") or {}
        first_user = (rec.get("type") == "user" and not rec.get("isMeta") and not rec.get("isSidechain")
                      and not any(isinstance(c, dict) and c.get("type") == "tool_result"
                                  for c in ((rec.get("message") or {}).get("content") or []) if isinstance(c, dict))) \
            or (payload.get("type") == "message" and payload.get("role") == "user")
        if first_user:
            return hashlib.sha256(line.encode()).hexdigest() != latest["event"]
    return False


def check(host: str, session: str, root: Path, state: dict, env: Optional[dict] = None,
          command_line: Optional[str] = None, now: Optional[float] = None, typed_later: bool = False,
          registry: Optional[dict] = None) -> dict:
    """{'ok', 'reason', 'grant'} for attaching Nudge to this session. A pass is remembered in the session's
    state (state['launch_gate']) so the watcher's own restarts do not need a second grant."""
    env = env if env is not None else dict(os.environ)
    if (state.get("launch_gate") or {}).get("session") == session:
        grant = state["launch_gate"].get("grant")  # stored as the grant id only
        return {"ok": True, "reason": "already passed for this session", "grant": {"id": grant} if grant else None}
    if command_line is None:
        command_line = session_command_line(host, session) or ""
    if remote_control(host, session, command_line, registry):
        # A person is in this chat, but a program can also create a remote chat with `/nudge` as its opening
        # prompt, and the transcript cannot tell those apart. So the opening message alone is not enough.
        if typed_later:
            return {"ok": True, "reason": "the user typed /nudge in a Remote Control chat", "grant": None}
        ref = _norm(env.get("ONE_CHAT_NUDGE_GRANT") or "")
        if ref:
            return {"ok": True, "reason": "Remote Control chat with an explicit grant (ONE_CHAT_NUDGE_GRANT)",
                    "grant": {"id": "env", "because": ref}}
        return {"ok": False, "grant": None,
                "reason": ("this Remote Control chat opened with /nudge, which a program can also set when it "
                           "creates the chat. Send /nudge again as a later message and it attaches.")}
    headless = is_headless(host, command_line, env)
    if headless:
        return {"ok": False, "reason": f"sub-agents and headless runs never attach Nudge: {headless}", "grant": None}
    if not NUDGE_IN_LAUNCH.search(command_line.split(None, 1)[1] if " " in command_line else ""):
        return {"ok": True, "reason": "the user's own /nudge in the chat (not in the launch command)", "grant": None}
    if typed_later:
        return {"ok": True, "reason": "the user typed /nudge after the launch", "grant": None}
    ref = _norm(env.get("ONE_CHAT_NUDGE_GRANT") or "")
    if ref:
        return {"ok": True, "reason": "launched with an explicit grant (ONE_CHAT_NUDGE_GRANT)",
                "grant": {"id": "env", "because": ref}}
    grant = claim_grant(root, command_line, session, now)
    if grant:
        return {"ok": True, "reason": "launched by `watcher.py nudge launch` with the user's words", "grant": grant}
    return {"ok": False, "grant": None,
            "reason": ("this chat was started by another program with /nudge in its launch command, and no grant "
                       "says the user asked for Nudge on it. Default launches are Nudge-off; to launch with Nudge, use "
                       "`watcher.py nudge launch --because \"<the user's own words>\"`.")}
