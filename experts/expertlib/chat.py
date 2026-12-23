"""A conversation with an expert that continues across calls (expert.py chat --session-id ...)."""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

from . import settings
from .router import AttemptResult, Candidate, claude_run, codex_run, iso_now, json_print, run_with_router

SESSION_DIR = settings.EXPERT_DATA / "sessions"
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def execute_tool_http(name: str, inputs: Dict[str, Any], endpoint: str, timeout: int = 30) -> str:
    payload = json.dumps(inputs, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
        data = json.loads(body)
        return str(data.get("result", body))
    except Exception as exc:
        return f"tool_error: {exc}"


def _session_path(session_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "-", session_id)[:160]
    return SESSION_DIR / f"{safe}.json"


def load_session(session_id: str) -> List[Dict[str, Any]]:
    path = _session_path(session_id)
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("messages", [])
    except Exception:
        return []


def save_session(session_id: str, messages: List[Dict[str, Any]]) -> None:
    path = _session_path(session_id)
    existing: Dict[str, Any] = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "created_at": existing.get("created_at") or iso_now(),
                "updated_at": iso_now(),
                "messages": messages,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def load_tools_config(path_str: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Load tools.json. Returns (tool_schemas_for_api, {name: endpoint_url}).
    The 'endpoint' key is stripped from each schema before passing to the API."""
    data = json.loads(Path(path_str).expanduser().read_text(encoding="utf-8"))
    tools_raw = data.get("tools", []) if isinstance(data, dict) else data
    schemas: List[Dict[str, Any]] = []
    endpoints: Dict[str, str] = {}
    for t in tools_raw:
        if not isinstance(t, dict):
            continue
        t_copy = {k: v for k, v in t.items() if k != "endpoint"}
        endpoint = t.get("endpoint")
        schemas.append(t_copy)
        if endpoint and t_copy.get("name"):
            endpoints[t_copy["name"]] = endpoint
    return schemas, endpoints


def _build_chat_prompt(
    messages: List[Dict[str, Any]],
    system: str,
    tool_schemas: List[Dict[str, Any]],
) -> str:
    parts: List[str] = []

    if system:
        parts.append(f"SYSTEM:\n{system}")

    if tool_schemas:
        tool_lines = ["AVAILABLE TOOLS (call with <tool_call>JSON</tool_call>):"]
        for t in tool_schemas:
            props = t.get("input_schema", {}).get("properties", {})
            required = t.get("input_schema", {}).get("required", [])
            param_desc = ", ".join(
                f"{k}{'*' if k in required else ''}: {v.get('type', '?')}"
                for k, v in props.items()
            )
            tool_lines.append(f"  {t['name']}({param_desc}) — {t.get('description', '')}")
        tool_lines.append("When calling a tool output ONLY: <tool_call>{\"name\": \"...\", \"inputs\": {...}}</tool_call>")
        tool_lines.append("Wait for the TOOL_RESULT before continuing. Do not call multiple tools at once.")
        parts.append("\n".join(tool_lines))

    for msg in messages:
        role = "USER" if msg.get("role") == "user" else "ASSISTANT"
        content = msg.get("content", "")
        if isinstance(content, list):
            content = " ".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
        parts.append(f"{role}:\n{content}")

    parts.append("ASSISTANT:")
    return "\n\n".join(parts)


def _chat_loop(
    messages: List[Dict[str, Any]],
    system: str,
    tool_schemas: List[Dict[str, Any]],
    endpoints: Dict[str, str],
    candidate: Candidate,
    cwd: Path,
    timeout: int,
) -> AttemptResult:
    current = [dict(m) for m in messages]
    start = time.perf_counter()

    for _turn in range(20):
        prompt = _build_chat_prompt(current, system, tool_schemas)
        attempt = (claude_run if candidate.provider == "claude" else codex_run)(prompt, candidate, cwd, timeout)
        if attempt.status != "ok":
            return AttemptResult(candidate, attempt.status, attempt.code, attempt.output_text, attempt.stderr, attempt.category, time.perf_counter() - start, {"messages": current})

        output = attempt.output_text
        match = _TOOL_CALL_RE.search(output)
        if match:
            try:
                call = json.loads(match.group(1))
                name = call["name"]
                inputs = call.get("inputs", {})
            except Exception as exc:
                return AttemptResult(candidate, "failed", 1, "", f"bad tool_call JSON: {exc}", "schema_invalid", time.perf_counter() - start, {"messages": current})

            ep = endpoints.get(name)
            result_str = execute_tool_http(name, inputs, ep, timeout=30) if ep else f"tool_error: no endpoint for {name}"
            current.append({"role": "assistant", "content": output})
            current.append({"role": "user", "content": f"TOOL_RESULT for {name}:\n{result_str}"})
            continue

        current.append({"role": "assistant", "content": output})
        return AttemptResult(candidate, "ok", 0, output, "", None, time.perf_counter() - start, {"messages": current})

    return AttemptResult(candidate, "failed", 1, "", "tool loop exceeded 20 turns", "unknown", time.perf_counter() - start, {"messages": current})


def command_chat(args: argparse.Namespace) -> int:
    session_id = args.session_id
    user_text = args.message
    system = ""
    if args.system_prompt:
        sp = Path(args.system_prompt).expanduser()
        if sp.exists():
            system = sp.read_text(encoding="utf-8").strip()
        else:
            raise SystemExit(f"system-prompt file not found: {sp}")
    tool_schemas: List[Dict[str, Any]] = []
    endpoints: Dict[str, str] = {}
    if args.tools:
        tool_schemas, endpoints = load_tools_config(args.tools)

    messages = load_session(session_id)
    messages.append({"role": "user", "content": user_text})

    cwd = Path(args.cwd or ".").expanduser().resolve()
    result = run_with_router(
        "", mode=args.mode, prefer=args.prefer, cwd=cwd, timeout=args.timeout, force=args.force,
        run=lambda candidate: _chat_loop(messages, system, tool_schemas, endpoints, candidate, cwd, args.timeout),
    )

    updated_messages = result.get("messages") or messages
    save_session(session_id, updated_messages)

    if args.json:
        json_print({**{k: v for k, v in result.items() if k != "messages"}, "session_id": session_id})
    else:
        if result.get("fallback", {}).get("used"):
            actual = result.get("actual") or {}
            print(f"[expert] fallback: {actual.get('provider')}:{actual.get('model')}", file=sys.stderr)
        print(result.get("output_text") or result.get("partial_text") or "")
    return 0 if result.get("status") == "ok" else 1
