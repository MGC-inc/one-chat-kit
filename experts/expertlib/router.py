"""Runs a prompt on your own `claude` or `codex` login, or on an AI on your own computer (`local:<model>`). Nothing here talks to any other service.

A mode (fast, proper, deep ...) is a list of routes tried in order; see settings.py to change it. A login that is not
installed is skipped, and one that just hit its limit is left alone for ten minutes.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import settings

CLAUDE_BIN = os.environ.get("ONE_CHAT_CLAUDE_BIN") or shutil.which("claude") or "claude"
CODEX_BIN = os.environ.get("ONE_CHAT_CODEX_BIN") or shutil.which("codex") or "codex"
PROVIDERS = ("claude", "codex", "local")
MODE_CANDIDATES = settings.modes()
HEALTH_FILE = settings.EXPERT_DATA / "login-health.json"
HEAVY_LEDGER = settings.EXPERT_DATA / "heavy-calls.jsonl"
COOLDOWN_SECONDS = 600
COOLDOWN_CATEGORIES = {"rate_limit", "quota", "auth", "overloaded", "subscription_disabled"}


@dataclass
class CommandResult:
    code: int
    stdout: str
    stderr: str
    duration_seconds: float


@dataclass
class Candidate:
    provider: str
    model: str
    effort: Optional[str] = None

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass
class AttemptResult:
    candidate: Candidate
    status: str
    code: int
    output_text: str
    stderr: str
    category: Optional[str]
    duration_seconds: float
    metadata: Dict[str, Any]


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat()


def parse_iso(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def json_print(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


CWD_MISSING_PREFIX = "one-chat-kit: working directory does not exist: "


def fnf_message(exc: FileNotFoundError, cwd: Optional[Path]) -> str:
    """Tell "the binary is gone" apart from "the working directory is gone".

    subprocess raises the SAME FileNotFoundError for both, and both read
    `[Errno 2] No such file or directory: '<path>'`. Only `exc.filename` says which.

    """
    if cwd is not None and exc.filename and str(exc.filename) == str(cwd):
        return f"{CWD_MISSING_PREFIX}{cwd}"
    return str(exc)


def run_command(
    args: Sequence[str],
    *,
    input_text: Optional[str] = None,
    cwd: Optional[Path] = None,
    timeout: int = 120,
    env: Optional[Dict[str, str]] = None,
    tee_dir: Optional[Path] = None,
) -> CommandResult:
    start = time.perf_counter()
    if tee_dir is not None:
        tee_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = tee_dir / "stdout.log"
        stderr_path = tee_dir / "stderr.log"
        try:
            with stdout_path.open("w", encoding="utf-8") as stdout_file, stderr_path.open("w", encoding="utf-8") as stderr_file:
                proc = subprocess.Popen(
                    list(args),
                    stdin=subprocess.PIPE if input_text is not None else None,
                    text=True,
                    cwd=str(cwd) if cwd else None,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=env,
                )
                try:
                    proc.communicate(input=input_text, timeout=timeout)
                    code = proc.returncode
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    code = 124
            stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
            stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
            if code == 124:
                stderr += f"\nTimed out after {timeout}s"
            return CommandResult(code, stdout, stderr, time.perf_counter() - start)
        except FileNotFoundError as exc:
            detail = fnf_message(exc, cwd)
            stdout_path.touch(exist_ok=True)
            stderr_path.write_text(detail, encoding="utf-8")
            return CommandResult(127, "", detail, time.perf_counter() - start)
    try:
        proc = subprocess.run(
            list(args),
            input=input_text,
            text=True,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr, time.perf_counter() - start)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return CommandResult(124, stdout, stderr + f"\nTimed out after {timeout}s", time.perf_counter() - start)
    except FileNotFoundError as exc:
        return CommandResult(127, "", fnf_message(exc, cwd), time.perf_counter() - start)


def partial_text(attempts: Sequence["AttemptResult"]) -> str:
    """The best half-finished answer from a run that failed.

    The model streams its reply as it writes, so a run killed by a timeout has usually produced
    real, useful text before it stopped. We used to throw that away and tell the user "took too
    long", which wasted the work and told them nothing. This hands back the longest partial we got.

    Deliberately kept OUT of `output_text`: that field must stay empty on failure so existing
    callers (which read it without checking `status`) can't mistake half an answer for a finished
    one. Callers that want the partial ask for it by name.
    """
    best = ""
    for attempt in attempts:
        text = (attempt.output_text or "").strip()
        if len(text) > len(best):
            best = text
    return best


def classify_error(stderr: str, stdout: str = "") -> str:
    text = f"{stderr}\n{stdout}".lower()
    # Must precede every provider-health rule below: this is OUR side being broken, not theirs.
    if "working directory does not exist" in text:
        return "config_error"
    if "prefill_memory_" in text or "prefill memory guard" in text or "memory guard aborted" in text:
        return "overloaded"
    if "overloaded" in text or "capacity" in text or "503" in text or "temporarily unavailable" in text:
        return "overloaded"
    if "organization has disabled claude subscription access" in text:
        return "subscription_disabled"
    if "subscription access" in text and "disabled" in text:
        return "subscription_disabled"
    if "rate limit" in text or "429" in text or "too many requests" in text:
        return "rate_limit"
    if "quota" in text or "usage limit" in text or "resource_exhausted" in text:
        return "quota"
    if "credit" in text or "insufficient balance" in text:
        return "credits"
    if "billing" in text or "payment required" in text or "402" in text:
        return "billing"
    if "not logged in" in text or "please run /login" in text or "oauth" in text:
        return "auth"
    if "unauthorized" in text or "invalid api key" in text or "api key" in text and "invalid" in text:
        return "auth"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "context" in text and ("overflow" in text or "too large" in text or "exceeded" in text):
        return "context_overflow"
    if "unsupported model" in text or "model not found" in text or "model_unavailable" in text:
        return "model_unavailable"
    if "no such file" in text or "enoent" in text or "command not found" in text:
        return "binary_missing"
    if "tool use" in text and ("forbidden" in text or "attempted" in text):
        return "tool_use_forbidden"
    if "schema" in text and ("invalid" in text or "failed" in text):
        return "schema_invalid"
    if "rollback" in text and ("failed" in text or "left" in text):
        return "rollback_failed"
    if "econnrefused" in text or "econnreset" in text or "enotfound" in text or "dns" in text:
        return "network"
    return "unknown"


def routes(mode: str) -> List["Candidate"]:
    found: List[Candidate] = []
    for route in MODE_CANDIDATES.get(mode) or MODE_CANDIDATES["proper"]:
        name, _, effort = str(route).partition("@")
        provider, _, model = name.partition(":")
        found.append(Candidate(provider.strip(), model.strip() or "default", effort.strip() or None))
    return found


def parse_prefer(value: Optional[str], mode: str) -> List[Candidate]:
    """One route or an ordered list: "claude:opus@low,codex:gpt-6-astra@low" (@effort optional)."""
    if not value:
        return []
    if "," in value:
        return [c for part in value.split(",") if part.strip() for c in parse_prefer(part, mode)]
    if "@" in value:
        value, effort = value.rsplit("@", 1)
        return [Candidate(c.provider, c.model, effort.strip() or None) for c in parse_prefer(value, mode)]
    if ":" in value:
        provider, model = value.split(":", 1)
        return [Candidate(provider.strip(), model.strip())]
    provider = value.strip()
    for candidate in routes(mode):
        if candidate.provider == provider:
            return [candidate]
    if provider not in PROVIDERS:   # a bare model name: Claude's own names, otherwise Codex
        claude = provider.startswith("claude-") or provider in ("haiku", "sonnet", "opus", "fable")
        return [Candidate("claude" if claude else "codex", provider)]
    return [Candidate(provider, "default")]


def reviewer_session(env_extra: Optional[Dict[str, str]], provider: str) -> Optional[str]:
    raw = (env_extra or {}).get(f"ONE_CHAT_REVIEWER_{provider.upper()}_SESSION")
    if not raw:
        return None
    return str(uuid.UUID(raw))


HEAVY_WINDOW_SECONDS = 600


HEAVY_MAX_FRESH = 20


def _is_heavy(candidate: Candidate) -> bool:
    model = (candidate.model or "").lower()
    if candidate.provider == "claude":
        return "opus" in model or "fable" in model
    if candidate.provider == "codex":
        return "astra" in model or "sol" in model or (candidate.effort or "").lower() in ("high", "xhigh")
    return False


def heavy_repeat_refusal(candidate: Candidate, prompt: str, resumed: bool) -> Optional[str]:
    """Heavy-model repeat guard: a loop that keeps starting fresh Opus runs re-sends its whole history every time and
    empties the weekly limit. More than HEAVY_MAX_FRESH fresh heavy runs that start with the same prompt within
    HEAVY_WINDOW_SECONDS are refused; resumed sessions don't count. ONE_CHAT_HEAVY_REPEAT_OK="<reason>" overrides."""
    if not _is_heavy(candidate):
        return None
    now = time.time()
    key = hashlib.sha256(prompt[:400].encode("utf-8", "ignore")).hexdigest()[:16]
    override = os.environ.get("ONE_CHAT_HEAVY_REPEAT_OK", "").strip()
    recent = 0
    try:
        if HEAVY_LEDGER.exists():
            with HEAVY_LEDGER.open(encoding="utf-8") as f:
                for line in f.readlines()[-3000:]:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("key") == key and not row.get("resumed") and now - float(row.get("t", 0)) < HEAVY_WINDOW_SECONDS:
                        recent += 1
    except OSError:
        pass
    refuse = not resumed and recent >= HEAVY_MAX_FRESH and not override
    try:
        HEAVY_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        with HEAVY_LEDGER.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": now, "key": key, "model": candidate.key, "effort": candidate.effort, "resumed": resumed,
                                "refused": refuse, "override": override or None, "head": prompt[:60]}, ensure_ascii=False) + "\n")
    except OSError:
        pass
    if not refuse:
        return None
    return (f"one-chat-kit heavy-repeat guard: {recent} fresh {candidate.key} runs with the same prompt start in the last "
            f"{HEAVY_WINDOW_SECONDS // 60} min (limit {HEAVY_MAX_FRESH}). Keep one session and send only the new text "
            "(run --keep <name>), or use a lighter model. Override only with a reason: "
            "ONE_CHAT_HEAVY_REPEAT_OK=\"<reason>\".")


def codex_run(prompt: str, candidate: Candidate, cwd: Path, timeout: int, write: bool = False, web: bool = False, env_extra: Optional[Dict[str, str]] = None, tee_dir: Optional[Path] = None, images: Optional[Sequence[Dict[str, Any]]] = None) -> AttemptResult:
    review_prompt = (env_extra or {}).get("ONE_CHAT_REVIEWER_PROMPT")
    session = reviewer_session(env_extra, "codex")
    refusal = heavy_repeat_refusal(candidate, prompt, resumed=bool(session))
    if refusal:
        return AttemptResult(candidate, "failed", 1, "", refusal, "policy", 0.0, {"model": candidate.model})
    final_file = tempfile.NamedTemporaryFile(prefix="one-chat-kit-codex-", suffix=".txt", delete=False)
    final_path = Path(final_file.name)
    final_file.close()
    args = [CODEX_BIN]
    if no_tools_requested(env_extra) and not (web or write):
        args += codex_no_tools_args()
    if web:
        args.append("--search")
    codex_effort = candidate.effort or (env_extra or {}).get("ONE_CHAT_CODEX_REASONING_EFFORT") or os.environ.get("ONE_CHAT_CODEX_REASONING_EFFORT")
    if codex_effort:
        args += ["-c", f'model_reasoning_effort="{codex_effort}"']
    if claude_lean_requested(env_extra):
        args += ["-c", "project_doc_max_bytes=0"]  # lean: no AGENTS.md project docs in the context
    args += ["exec", "resume"] if session else ["exec", "--cd", str(cwd)]
    args += ["--skip-git-repo-check"]
    if write and settings.get("full_access"):
        args += ["--dangerously-bypass-approvals-and-sandbox"]
    else:   # --write: files in the working folder only; the web search of --web needs no more than reading
        sandbox = "workspace-write" if write else "read-only"
        args += ["-c", f'sandbox_mode="{sandbox}"'] if session else ["--sandbox", sandbox]
    if review_prompt is not None:
        args += ["--json"]
    elif os.environ.get("ONE_CHAT_KEEP_SESSION") != "1":  # kept runs land in ~/.codex/sessions like any chat
        args += ["--ephemeral"]
    if not session:
        args += ["--color", "never"]
    args += ["--output-last-message", str(final_path)]
    if candidate.model and candidate.model not in {"default", "codex-default"}:
        args.extend(["--model", candidate.model])
    schema_file = (env_extra or {}).get("ONE_CHAT_SCHEMA_FILE")
    if schema_file:
        args += ["--output-schema", schema_file]
    for image in images or []:
        args += ["--image", image["path"]]
    if images:
        args.append("--")   # --image takes any number of files, so the prompt has to be set apart
    if session:
        args.append(session)
    args.append(review_prompt if session and review_prompt is not None else prompt)
    # Empty stdin (immediate EOF) so `codex exec` never blocks on "Reading additional input from stdin...".
    result = run_command(args, cwd=cwd, timeout=timeout, input_text="",
                         env=worker_environment({**os.environ, **(env_extra or {})}), tee_dir=tee_dir)
    output_text = final_path.read_text(encoding="utf-8").strip() if final_path.exists() else result.stdout.strip()
    try:
        final_path.unlink(missing_ok=True)
    except Exception:
        pass
    category = None if result.code == 0 else classify_error(result.stderr, result.stdout)
    metadata: Dict[str, Any] = {"command": args[:2]}
    if schema_file and result.code == 0:
        try:
            metadata["structured_output"] = json.loads(output_text)
        except ValueError:
            pass
    if review_prompt is not None:
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "thread.started" and event.get("thread_id"):
                metadata["session_id"] = event["thread_id"]
                break
    if session and result.code and re.search(r"(?:no rollout found|thread not found|no session found)", result.stderr, re.I):
        metadata["missing_reviewer_session"] = session
        category = "reviewer_session_missing"
    return AttemptResult(candidate, "ok" if result.code == 0 else "failed", result.code, output_text, result.stderr, category, result.duration_seconds, metadata)


# Lean Claude: none of your own setup (CLAUDE.md, MCP, skills, hooks) is loaded, for small one-shot calls.
CLAUDE_LEAN_ARGS = ["--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
                    "--no-session-persistence"]


CLAUDE_LEAN_SYSTEM = ("You are a precise assistant. Follow the user's instructions exactly and "
                      "return only what they ask for.")


CLAUDE_LEAN_ENV = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
}


CODEX_NO_TOOLS_FEATURES = ["shell_tool", "unified_exec", "code_mode_host", "browser_use", "browser_use_external",
                           "computer_use", "apps", "plugins", "multi_agent", "image_generation", "view_image", "hooks",
                           "skill_search", "tool_suggest", "goals", "sleep_tool", "in_app_browser"]


def no_tools_requested(env_extra: Optional[Dict[str, str]] = None) -> bool:
    value = (env_extra or {}).get("ONE_CHAT_NO_TOOLS") or os.environ.get("ONE_CHAT_NO_TOOLS") or ""
    return value.strip().lower() in ("1", "true", "yes")


def codex_no_tools_args() -> List[str]:
    args = ["-c", 'web_search="disabled"']
    for feature in CODEX_NO_TOOLS_FEATURES:
        args += ["--disable", feature]
    return args


def claude_lean_requested(env_extra: Optional[Dict[str, str]] = None) -> bool:
    value = (env_extra or {}).get("ONE_CHAT_LEAN") or os.environ.get("ONE_CHAT_LEAN") or ""
    return value.strip().lower() in ("1", "true", "yes")


def claude_lean_args(write: bool, web: bool, scoped: Optional[List[str]] = None, *, keep_session: bool = False) -> List[str]:
    args = list(CLAUDE_LEAN_ARGS)
    if keep_session or os.environ.get("ONE_CHAT_KEEP_SESSION") == "1":
        args.remove("--no-session-persistence")
    if write:
        # A write run keeps the default tool set unless the caller names a smaller one
        # (ONE_CHAT_LEAN_TOOLS="Bash Read"): built-in tool definitions are most of a lean context.
        tools = (os.environ.get("ONE_CHAT_LEAN_TOOLS") or "").split()
        if tools:
            args += ["--tools", *tools]
    elif web:
        args += ["--tools", "WebSearch", "WebFetch"]
    elif scoped:
        args += scoped
    else:
        args += ["--tools", ""]
    system = CLAUDE_LEAN_SYSTEM + (" Use web search when the task needs live information." if web else "")
    return args + ["--system-prompt", system]


# "It may read this folder and run this one command, nothing else." Claude only: Codex has no rule per folder or per command
# (its read-only sandbox reads the whole disk), so a Codex run with a scope gets no tools at all.
# - your own settings may allow reading everywhere, so they are left out (--setting-sources "");
# - the working folder can always be read, so the run is moved to the first allowed folder, or to an empty one;
# - --permission-mode dontAsk refuses every call that no rule allows.
ALLOW_CMD_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+/-]*$")


def scope_requested(env_extra: Optional[Dict[str, str]] = None) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {"read_dirs": [], "commands": []}
    for key, var in (("read_dirs", "ONE_CHAT_ALLOW_READ"), ("commands", "ONE_CHAT_ALLOW_CMD")):
        try:
            value = json.loads((env_extra or {}).get(var) or "[]")
        except ValueError:
            value = []
        out[key] = [str(v) for v in value if str(v)] if isinstance(value, list) else []
    return out


def claude_scope_args(read_dirs: Sequence[str], commands: Sequence[str], lean: bool = False) -> List[str]:
    tools = (["Read", "Grep", "Glob"] if read_dirs else []) + (["Bash"] if commands else [])
    # `//abs/path` is how Claude Code writes an absolute path in a rule; a Read rule also covers Grep and Glob.
    rules = [f"Read(/{d.rstrip('/')}/**)" for d in read_dirs] + [f"Bash({c}:*)" for c in commands]
    args = [] if lean else ["--strict-mcp-config", "--setting-sources", ""]
    args += ["--tools", *tools, "--allowed-tools", *rules]
    if read_dirs:
        args += ["--add-dir", *read_dirs]
    return args + ["--permission-mode", "dontAsk"]


IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_MAX_COUNT = 8


def _image_media_type(head: bytes) -> Optional[str]:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def load_images(paths: Optional[Sequence[str]]) -> List[Dict[str, Any]]:
    """Checked before anything is asked: the file is there, really is a jpeg/png/webp/gif, and is not too big."""
    paths = [p for p in (paths or []) if p]
    if len(paths) > IMAGE_MAX_COUNT:
        raise ValueError(f"画像が多すぎます: {len(paths)}枚（{IMAGE_MAX_COUNT}枚まで）")
    images = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"画像がありません: {path}")
        if path.stat().st_size > IMAGE_MAX_BYTES:
            raise ValueError(f"画像が大きすぎます（5MBまで）: {path}")
        data = path.read_bytes()
        media_type = _image_media_type(data[:16])
        if not media_type:
            raise ValueError(f"jpeg、png、webp、gif の画像ではありません: {path}")
        images.append({"path": str(path), "media_type": media_type, "data": base64.b64encode(data).decode("ascii")})
    return images


def claude_image_message(prompt: str, images: Sequence[Dict[str, Any]]) -> str:
    """One stream-json line for stdin: the pictures, then the prompt."""
    content: List[Dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": img["media_type"], "data": img["data"]}} for img in images]
    content.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def parse_claude_stream_result(stdout: str) -> Optional[Dict[str, Any]]:
    """The final {"type":"result"} event of a stream-json run, or None."""
    found = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            found = event
    return found


def _claude_stream_events(stdout: str) -> List[Dict[str, Any]]:
    events = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def claude_stream_reply(stdout: str) -> Tuple[str, int]:
    """The full final reply of a stream-json run, and how many API messages it spans.

    When a reply exceeds the output-token cap, Claude Code injects a user turn ("Output token limit
    hit. Resume directly ...") and the model carries on in a NEW assistant message, often mid-word.
    The result event's `result` (and plain `--output-format text`) holds only that LAST message, so
    a long reply came back cut off at the front. So: concatenate, in order and with no separator, the text blocks of
    every top-level assistant message since the last tool result. A tool result is a real turn
    boundary (text before it is narration, which the text mode never returned either); the
    continuation prompt is plain text, so it does not reset. Subagent messages (parent_tool_use_id)
    and Claude Code's synthetic API-error message are not reply text.
    """
    parts: List[str] = []
    message_ids: List[str] = []
    seen_uuids = set()
    for event in _claude_stream_events(stdout):
        kind = event.get("type")
        if kind not in ("assistant", "user") or event.get("parent_tool_use_id"):
            continue
        uuid = event.get("uuid")
        if uuid:
            if uuid in seen_uuids:
                continue
            seen_uuids.add(uuid)
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        if kind == "user":
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                parts, message_ids = [], []
            continue
        if event.get("is_api_error_message") or message.get("model") == "<synthetic>":
            continue
        texts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        if not any(texts):
            continue
        parts.extend(texts)
        mid = str(message.get("id") or uuid or len(message_ids))
        if mid not in message_ids:
            message_ids.append(mid)
    return "".join(parts), len(message_ids)


def claude_stream_error_text(stdout: str) -> str:
    """What to classify a failed stream-json run by. Never the raw stream: its init/hook/rate-limit
    events carry words like "capacity", "quota", "rate_limit" and "oauth" on every run."""
    event = parse_claude_stream_result(stdout)
    if event is not None:
        bits = [str(event.get(k) or "") for k in ("result", "api_error", "errors")]
        return "\n".join(b for b in bits if b and b != "None")
    # No result event (crash, auth failure before the first turn): any non-JSON output is the error.
    return "\n".join(line for line in stdout.splitlines() if line.strip() and not line.strip().startswith("{"))[-2000:]


# Prompts above this many bytes go to `claude --print` on stdin instead of argv (macOS ARG_MAX is 1 MiB
# for argv + environment together).
CLAUDE_ARGV_PROMPT_MAX = 100_000


def claude_run(prompt: str, candidate: Candidate, cwd: Path, timeout: int, write: bool = False, web: bool = False, env_extra: Optional[Dict[str, str]] = None, tee_dir: Optional[Path] = None, images: Optional[Sequence[Dict[str, Any]]] = None) -> AttemptResult:
    # Always stream-json, never the plain text mode: text mode prints only the final assistant
    # message, so a reply that ran past the output-token cap (and was continued in further
    # messages) came back missing its beginning. See claude_stream_reply.
    args = [CLAUDE_BIN, "--print", "--output-format", "stream-json", "--verbose"]
    session = reviewer_session(env_extra, "claude")
    refusal = heavy_repeat_refusal(candidate, prompt, resumed=bool(session or (env_extra or {}).get("ONE_CHAT_CLAUDE_RESUME")))
    if refusal:
        return AttemptResult(candidate, "failed", 1, "", refusal, "policy", 0.0, {"model": candidate.model})
    if session:
        args += ["--resume", session]
        prompt = (env_extra or {}).get("ONE_CHAT_REVIEWER_PROMPT", prompt)
    # A kept session: started with a fixed id, continued by sending only the new text.
    held_new = (env_extra or {}).get("ONE_CHAT_CLAUDE_SESSION_ID")
    held_resume = (env_extra or {}).get("ONE_CHAT_CLAUDE_RESUME")
    if not session and held_resume:
        args += ["--resume", str(uuid.UUID(held_resume))]
    elif not session and held_new:
        args += ["--session-id", str(uuid.UUID(held_new))]
    if images:
        args += ["--input-format", "stream-json"]
    schema_file = (env_extra or {}).get("ONE_CHAT_SCHEMA_FILE")
    if schema_file:
        args += ["--json-schema", Path(schema_file).read_text(encoding="utf-8")]
    lean = claude_lean_requested(env_extra)
    scope = scope_requested(env_extra) if not (write or web) else {"read_dirs": [], "commands": []}
    scoped = claude_scope_args(scope["read_dirs"], scope["commands"], lean) if scope["read_dirs"] or scope["commands"] else None
    empty = None
    if scoped:
        empty = None if scope["read_dirs"] else tempfile.mkdtemp(prefix="one-chat-kit-scope-")
        cwd = Path(empty or scope["read_dirs"][0])
    if lean:
        args += claude_lean_args(write, web, scoped,
                                 keep_session=bool({"ONE_CHAT_REVIEWER_PROMPT", "ONE_CHAT_CLAUDE_SESSION_ID",
                                                   "ONE_CHAT_CLAUDE_RESUME"} & set(env_extra or {})))
    elif scoped:
        args += scoped
    else:
        # Per-agent trim for a full (non-lean) run: only the built-in tools the agent uses; MCP stays reachable
        # through ToolSearch when listed. Skills off with --disable-slash-commands.
        trim_tools = ((env_extra or {}).get("ONE_CHAT_CLAUDE_TOOLS") or "").split()
        if trim_tools and not no_tools_requested(env_extra):
            args += ["--tools", *trim_tools]
            if "ToolSearch" not in trim_tools:
                # Without ToolSearch every connector tool would load in full, so it gets no MCP at all.
                args += ["--strict-mcp-config"]
        if (env_extra or {}).get("ONE_CHAT_NO_SKILLS") == "1":
            args += ["--disable-slash-commands"]
    if lean or scoped:
        pass
    elif no_tools_requested(env_extra) and not (write or web):
        args += ["--tools", "", "--strict-mcp-config"]
    if write:
        # Headless permission prompts are denied without a word, so a write run has to say up front what it may do:
        # files in its folder, the web when asked, and this kit's own commands. settings.json "full_access": true lifts it.
        if settings.get("full_access"):
            args += ["--permission-mode", "bypassPermissions"]
        else:
            own = [f"Bash(python3 {settings.KIT / name}:*)" for name in ("experts/expert.py", "recall/recall.py", "watcher/watcher.py")]
            args += ["--permission-mode", "acceptEdits", "--allowed-tools", "Read", "Edit", "Write", "Glob", "Grep", *own,
                     *(["WebSearch", "WebFetch"] if web else [])]
    elif web:
        # Same failure as write, one tool set over: headless permission prompts are auto-denied,
        # so a --web run routed here had WebSearch/WebFetch refused and reported "no web tools
        # available" — indistinguishable, in the output, from having searched and found nothing.
        # Allowlisting the two read-only web tools rather than
        # bypassing everything keeps a non-write call unable to edit or shell out.
        args += ["--allowed-tools", "WebSearch", "WebFetch"]
    if candidate.model and candidate.model != "default":
        args.extend(["--model", candidate.model])
    if candidate.effort:
        args.extend(["--effort", candidate.effort])
    input_text = None
    if images:
        input_text = claude_image_message(prompt, images)
    elif len(prompt.encode("utf-8")) > CLAUDE_ARGV_PROMPT_MAX or sys.platform == "win32":
        # too long for one command-line argument: `claude --print` reads it from stdin
        input_text = prompt
    else:
        args += ["--", prompt]   # "--" ends the tool lists, which take any number of names
    env = {**os.environ, **(CLAUDE_LEAN_ENV if lean else {}), **(env_extra or {})}
    result = run_command(args, cwd=cwd, timeout=timeout, env=worker_environment(env), tee_dir=tee_dir, input_text=input_text)
    attempt = _claude_stream_attempt(candidate, result, args)
    if empty:
        shutil.rmtree(empty, ignore_errors=True)
    if session and result.code and "No conversation found with session ID:" in result.stderr:
        attempt.metadata["missing_reviewer_session"] = session
        attempt.category = "reviewer_session_missing"
    if tee_dir is not None:
        _claude_tee_reply(tee_dir, attempt)
    return attempt


def _claude_tee_reply(tee_dir: Path, attempt: AttemptResult) -> None:
    """Keep the raw event stream as stream.jsonl; stdout.log ends up holding the reply text, as it
    did in text mode, so `agent tail` and log readers still see the answer rather than JSON events."""
    stdout_path = tee_dir / "stdout.log"
    try:
        if stdout_path.exists():
            stdout_path.replace(tee_dir / "stream.jsonl")
        stdout_path.write_text(attempt.output_text + ("\n" if attempt.output_text else ""), encoding="utf-8")
    except OSError:
        pass


def _claude_stream_attempt(candidate: Candidate, result: CommandResult, args: Sequence[str]) -> AttemptResult:
    event = parse_claude_stream_result(result.stdout)
    metadata: Dict[str, Any] = {"command": list(args[:2])}
    reply, messages = claude_stream_reply(result.stdout)
    reply = reply.strip()
    if event is None:
        error_text = claude_stream_error_text(result.stdout)
        detail = result.stderr or error_text or result.stdout[-2000:] or "claude stream-json run produced no result event"
        category = classify_error(result.stderr, error_text) if result.code != 0 else "schema_invalid"
        # A run killed mid-reply (timeout) keeps what it streamed, for partial_text.
        return AttemptResult(candidate, "failed", result.code or 1, reply, detail, category, result.duration_seconds, metadata)
    final = str(event.get("result") or "").strip()
    if messages > 1:
        metadata["reply_messages"] = messages  # the reply was continued past the output-token cap
    for key in ("session_id", "total_cost_usd", "usage", "num_turns", "stop_reason"):
        if event.get(key) is not None:
            metadata[key] = event[key]
    if event.get("structured_output") is not None:
        metadata["structured_output"] = event["structured_output"]
    if result.code != 0 or event.get("is_error"):
        detail = result.stderr or final or str(event.get("subtype") or "error")
        error_text = claude_stream_error_text(result.stdout)
        # output_text keeps whatever reply was produced (partial_text shows it); the error is in stderr.
        return AttemptResult(candidate, "failed", result.code or 1, reply or final, detail, classify_error(detail, error_text), result.duration_seconds, metadata)
    # The concatenation is the whole reply; `result` is only its last message. Fall back to `result`
    # only if the stream carried no reply text at all.
    return AttemptResult(candidate, "ok", 0, reply or final, result.stderr, None, result.duration_seconds, metadata)


def local_url() -> str:
    """Where the AI on your own computer answers: Ollama's usual address, or "local_url" in settings.json (LM Studio, oMLX ...)."""
    return str(settings.get("local_url") or "http://127.0.0.1:11434/v1").rstrip("/")


def local_run(prompt: str, candidate: Candidate, cwd: Path, timeout: int, write: bool = False, web: bool = False, env_extra: Optional[Dict[str, str]] = None, tee_dir: Optional[Path] = None, images: Optional[Sequence[Dict[str, Any]]] = None) -> AttemptResult:
    """Text in, text out, from an AI on your own computer. It has no tools, so it is never asked to write, search or look at pictures."""
    start = time.perf_counter()
    body: Dict[str, Any] = {"model": candidate.model, "messages": [{"role": "user", "content": prompt}], "stream": False}
    schema_file = (env_extra or {}).get("ONE_CHAT_SCHEMA_FILE")
    if schema_file:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": json.loads(Path(schema_file).read_text(encoding="utf-8"))}}
    asked = urllib.request.Request(local_url() + "/chat/completions", json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(asked, timeout=timeout) as answer:
            data = json.loads(answer.read())
        text = str(data["choices"][0]["message"]["content"] or "").strip()
    except urllib.error.HTTPError as exc:
        why = exc.read().decode("utf-8", "replace")[-500:]
        return AttemptResult(candidate, "failed", 1, "", why, "model_unavailable" if exc.code == 404 else classify_error(why), time.perf_counter() - start, {})
    except (OSError, ValueError, KeyError, IndexError) as exc:
        why = f"{local_url()} が答えません: {exc}"
        return AttemptResult(candidate, "failed", 1, "", why, "timeout" if "timed out" in str(exc) else "network", time.perf_counter() - start, {})
    metadata: Dict[str, Any] = {"usage": data.get("usage")}
    if schema_file:
        try:
            metadata["structured_output"] = json.loads(text)
        except ValueError:
            pass
    return AttemptResult(candidate, "ok" if text else "failed", 0 if text else 1, text, "" if text else "空の答えでした", None if text else "unknown", time.perf_counter() - start, metadata)


def _read_json_state(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_state(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        pass


API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY")


def worker_environment(env: Dict[str, str]) -> Dict[str, str]:
    """A headless helper: it is not the chat that started it, and the watcher must not watch it.
    A key left over from an old trial would be used without a word and billed apart from the monthly plan, so keys
    are left out unless settings.json says "use_api_keys": true."""
    left = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CLAUDECODE") + (() if settings.get("use_api_keys") else API_KEYS)
    child = {k: v for k, v in env.items() if k not in left}
    child["ONE_CHAT_WORKER"] = "1"
    child["ONE_CHAT_WATCHING"] = "1"
    return child


def provider_available(provider: str) -> Tuple[bool, str]:
    if provider == "local":
        return True, local_url()
    binary = {"claude": CLAUDE_BIN, "codex": CODEX_BIN}.get(provider)
    if not binary:
        return False, f"unknown login: {provider} (claude, codex or local)"
    found = shutil.which(binary)
    return bool(found), found or f"{provider} is not installed"


def cwd_fault(cwd: Optional[Path]) -> Optional[str]:
    return None if cwd is None or Path(cwd).is_dir() else f"{CWD_MISSING_PREFIX}{cwd}"


def cooling_down(candidate: Candidate) -> bool:
    row = _read_json_state(HEALTH_FILE, {}).get(candidate.key) or {}
    return time.time() < float(row.get("until") or 0)


def note_health(candidate: Candidate, category: Optional[str]) -> None:
    table = _read_json_state(HEALTH_FILE, {})
    if category in COOLDOWN_CATEGORIES:
        table[candidate.key] = {"until": time.time() + COOLDOWN_SECONDS, "why": category}
    elif candidate.key in table:
        table.pop(candidate.key)
    else:
        return
    _write_json_state(HEALTH_FILE, table)


def attempt_to_dict(attempt: AttemptResult) -> Dict[str, Any]:
    return {
        "provider": attempt.candidate.provider,
        "model": attempt.candidate.model,
        "status": attempt.status,
        "code": attempt.code,
        "category": attempt.category,
        "duration_seconds": round(attempt.duration_seconds, 6),
        "stderr_tail": attempt.stderr[-500:] if attempt.stderr else "",
        "metadata": {k: v for k, v in attempt.metadata.items() if k != "messages"},
    }


def candidates_for(mode: str, prefer: Optional[str], allow_fallback: bool = True) -> List[Candidate]:
    asked = parse_prefer(prefer, mode)
    if asked and not allow_fallback:
        return asked
    out = list(asked)
    for candidate in routes(mode):
        if candidate.key not in {c.key for c in out}:
            out.append(candidate)
    return out if allow_fallback else out[:1]


def run_with_router(prompt: str, *, mode: str = "proper", prefer: Optional[str] = None, cwd: Optional[Path] = None, timeout: int = 300,
                    force: bool = False, write: bool = False, web: bool = False, allow_fallback: bool = True,
                    env_extra: Optional[Dict[str, str]] = None, tee_dir: Optional[Path] = None,
                    images: Optional[Sequence[Dict[str, Any]]] = None, run=None) -> Dict[str, Any]:
    """Try each route in turn. `run(candidate)` replaces the single call (the chat loop uses it)."""
    cwd = Path(cwd or os.getcwd())
    candidates = candidates_for(mode, prefer, allow_fallback)
    requested = candidates[0]
    attempts: List[AttemptResult] = []
    skipped: List[Dict[str, Any]] = []
    fault = cwd_fault(cwd)
    if fault:
        attempts.append(AttemptResult(requested, "failed", 1, "", fault, "config_error", 0.0, {}))
        candidates = []
    usable = []
    for candidate in candidates:
        there, detail = provider_available(candidate.provider)
        if candidate.provider == "local" and (write or web or images):
            skipped.append({"provider": "local", "model": candidate.model, "reason": "text_only", "message": "local は文章だけに答えます"})
        elif there:
            usable.append(candidate)
        else:
            skipped.append({"provider": candidate.provider, "model": candidate.model, "reason": "not_installed", "message": detail})
    rested = usable if force else [c for c in usable if not cooling_down(c)]
    skipped += [{"provider": c.provider, "model": c.model, "reason": "cooling_down"} for c in usable if c not in rested]
    for candidate in rested or usable:   # every login resting: ask anyway rather than give up
        if run is not None:
            attempt = run(candidate)
        else:
            worker = {"claude": claude_run, "local": local_run}.get(candidate.provider, codex_run)
            attempt = worker(prompt, candidate, cwd, timeout, write=write, web=web, env_extra=env_extra, tee_dir=tee_dir, images=images)
        attempts.append(attempt)
        ok = attempt.status == "ok" and attempt.code == 0
        note_health(candidate, None if ok else attempt.category)
        if ok:
            return {
                "status": "ok", "mode": mode,
                "requested": {"provider": requested.provider, "model": requested.model},
                "actual": {"provider": candidate.provider, "model": candidate.model},
                "fallback": {"used": candidate.key != requested.key, "skipped": skipped},
                "output_text": attempt.output_text,
                **({"structured_output": attempt.metadata["structured_output"]} if "structured_output" in attempt.metadata else {}),
                **({"messages": attempt.metadata["messages"]} if "messages" in attempt.metadata else {}),
                "attempts": [attempt_to_dict(a) for a in attempts],
            }
    if not attempts:
        attempts.append(AttemptResult(requested, "failed", 127, "", "; ".join(str(s.get("message")) for s in skipped), "binary_missing", 0.0, {}))
    return {
        "status": "failed", "mode": mode,
        "requested": {"provider": requested.provider, "model": requested.model},
        "actual": None,
        "fallback": {"used": len(attempts) > 1, "reason": attempts[-1].category, "skipped": skipped},
        "output_text": "", "partial_text": partial_text(attempts),
        "attempts": [attempt_to_dict(a) for a in attempts],
    }


def explain_failure(result: Dict[str, Any]) -> str:
    last = (result.get("attempts") or [{}])[-1]
    why = str(last.get("stderr_tail") or last.get("category") or "").strip()
    return f"AIが答えませんでした（{last.get('provider')}:{last.get('model')} / {last.get('category')}）。{why}"
