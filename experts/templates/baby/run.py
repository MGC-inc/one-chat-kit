#!/usr/bin/env python3
"""Run this agent. No one-chat-kit required — this folder is the whole agent.

    python3 bin/run.py "your prompt"
    echo "your prompt" | python3 bin/run.py --stdin
    python3 bin/run.py "..." --json          # machine-readable result
    python3 bin/run.py "..." --slack         # also post the answer to Slack

The prompt this agent runs on is AGENT.md plus everything captured in references/ — the same
material it had inside one-chat-kit. What is NOT here is the router: this calls Claude directly,
so the only credential it needs is ANTHROPIC_API_KEY.

It will not start away from the home it claimed — see bin/home.py.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# Load the sibling home.py by path, not by name: `import home` would bind to whatever else
# is called "home" on sys.path, and the home binding is the one thing that must not be
# shadowable by an unrelated module in the operator's environment.
import importlib.util as _importlib_util

_spec = _importlib_util.spec_from_file_location(
    "agent_home", str(Path(__file__).resolve().parent / "home.py"))
home = _importlib_util.module_from_spec(_spec)
_spec.loader.exec_module(home)

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"

DEFAULT_MODEL = "claude-opus-5"
DEFAULT_MAX_TOKENS = 16000
DEFAULT_EFFORT = "high"


def load_manifest() -> dict:
    import yaml
    path = ROOT / "agent.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"agent.yaml is not a mapping: {path}")
    return data


def system_prompt(with_refs: bool = True) -> str:
    parts = [(ROOT / "AGENT.md").read_text(encoding="utf-8").strip()]
    refs = ROOT / "references"
    if with_refs and refs.is_dir():
        for path in sorted(refs.glob("*")):
            if path.is_file() and path.name != ".gitkeep":
                parts.append(f"===== reference: {path.name} =====\n"
                             + path.read_text(encoding="utf-8", errors="ignore").strip())
    return "\n\n".join(parts)


def answer(client, *, model: str, system: str, prompt: str, max_tokens: int, effort: str) -> dict:
    """One turn. Streaming so a long answer can't hit an HTTP timeout, and with a server-side
    fallback so a safety-classifier refusal is retried on another model instead of coming back
    empty. The fallback beta is degraded gracefully — an older SDK still works, just without it."""
    request = dict(
        model=model,
        max_tokens=max_tokens,
        system=system,
        output_config={"effort": effort},
        messages=[{"role": "user", "content": prompt}],
    )
    try:
        with client.beta.messages.stream(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **request
        ) as stream:
            message = stream.get_final_message()
    except TypeError:
        with client.messages.stream(**request) as stream:
            message = stream.get_final_message()
    except Exception as exc:                      # older SDK / beta unavailable → plain call
        if "fallback" not in str(exc).lower():
            raise
        with client.messages.stream(**request) as stream:
            message = stream.get_final_message()

    if message.stop_reason == "refusal":
        detail = getattr(getattr(message, "stop_details", None), "explanation", "") or ""
        return {"ok": False, "refused": True, "text": "", "detail": detail, "model": message.model}
    text = "\n".join(b.text for b in message.content if getattr(b, "type", "") == "text").strip()
    return {
        "ok": True, "refused": False, "text": text, "model": message.model,
        "usage": {"input": message.usage.input_tokens, "output": message.usage.output_tokens},
    }


def post_to_slack(text: str, manifest: dict) -> bool:
    import urllib.request
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    channel = os.environ.get("AGENT_SLACK_CHANNEL", "").strip()
    if not token or not channel:
        print("--slack: SLACK_BOT_TOKEN / AGENT_SLACK_CHANNEL not set — skipped", file=sys.stderr)
        return False
    body = json.dumps({"channel": channel, "text": f"*{manifest.get('name', '')}*\n{text}"}).encode("utf-8")
    request = urllib.request.Request(
        "https://slack.com/api/chat.postMessage", data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return bool(json.loads(response.read().decode("utf-8")).get("ok"))
    except Exception as exc:
        print(f"--slack: post failed: {exc}", file=sys.stderr)
        return False


def log_run(record: dict) -> None:
    RUNS.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with (RUNS / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run this agent against a prompt")
    parser.add_argument("prompt", nargs="?", default="")
    parser.add_argument("--stdin", action="store_true", help="Read the prompt from stdin")
    parser.add_argument("--model", help=f"Override the model (default: agent.yaml, else {DEFAULT_MODEL})")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--no-refs", action="store_true", help="Skip references/ in the system prompt")
    parser.add_argument("--slack", action="store_true", help="Also post the answer to Slack")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    prompt = sys.stdin.read().strip() if args.stdin else (args.prompt or "").strip()
    if not prompt:
        raise SystemExit("nothing to run: pass a prompt, or --stdin")

    home.enforce()                    # not at home → exits before any work or spend
    manifest = load_manifest()
    runtime = manifest.get("runtime") or {}
    model = args.model or runtime.get("model") or DEFAULT_MODEL
    effort = args.effort or runtime.get("effort") or DEFAULT_EFFORT
    max_tokens = args.max_tokens or runtime.get("max_tokens") or DEFAULT_MAX_TOKENS

    try:
        import anthropic
    except ImportError:
        raise SystemExit("the anthropic SDK is not installed: pip install -r requirements.txt")
    if not (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
        raise SystemExit("ANTHROPIC_API_KEY is not set — this agent talks to Claude directly.")

    started = time.time()
    result = answer(
        anthropic.Anthropic(), model=model, system=system_prompt(not args.no_refs),
        prompt=prompt, max_tokens=max_tokens, effort=effort,
    )
    result["seconds"] = round(time.time() - started, 1)
    result["slug"] = manifest.get("slug", "")

    log_run({"at": home.iso_now(), "prompt": prompt[:2000], **{k: v for k, v in result.items() if k != "text"},
             "text": result["text"][:8000]})
    home.declare(ran_at=home.iso_now())

    if args.slack and result["ok"]:
        result["slack_posted"] = post_to_slack(result["text"], manifest)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["refused"]:
        print(f"refused by safety classifiers. {result['detail']}", file=sys.stderr)
    else:
        print(result["text"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
