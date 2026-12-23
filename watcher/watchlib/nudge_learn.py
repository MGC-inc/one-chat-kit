"""watcher.py learn: turn the user's last-24h corrections into Nudge wiki lessons.

Flow: history files -> correction filter -> assistant's preceding message (transcripts)
-> ONE cheap model call (lesson text, dedupe vs existing facts) -> `expert.py wiki nudge add`
-> wiki/learned/<date>.md summary in the persona's folder.

    watcher.py learn [--dry-run] [--since HOURS] [--max N]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from expertlib import settings

from .attach import EXPERT_CMD
from .persona import NUDGE, use_persona

LEARNED_DIR = NUDGE / "wiki" / "learned"

HOME = Path(os.path.expanduser("~"))
PAGE = "nudge-corrections"
MAX_PER_DAY = 40

SKIP_MARKERS = (".bridgespace", "follow every instruction", "[nudge]", "[peer]")
# Common ways of telling an agent it got something wrong. Add your own in settings.json `correction_words`.
CORRECTION_RE = re.compile(
    r"(?<!\w)(stop\b|why are you|why the|why did you|dont\b|don'?t\b|do not\b|shouldn'?t|should not|"
    r"i said|i told you|like i said|like i asked|again\b|omg\b|wtf\b|what the f|not what i|"
    r"how many times|every (fucking )?time|stop (asking|assuming|being)|dont assume|"
    r"properly\b|lazy\b|bullshit|fucking|fuck\b|fucksake|for god|forgod|"
    r"you do it|do it yourself|hurry up|not tomorrow|not later|umm+\b|"
    r"use your brain|common sense|happen again|making stuff up|lying to me|"
    r"勝手に|ちゃんと|何度|また\b)",
    re.I,
)
QUESTION_ONLY_RE = re.compile(r"^\s*\?{2,}\s*$")


def is_correction(text: str) -> bool:
    """True if a typed prompt looks like the user correcting/venting at an agent."""
    t = (text or "").strip()
    if len(t) < 6 or len(t) > 1500:
        return False
    low = t.lower()
    if any(str(w).lower() in low for w in settings.get("correction_words") or []):
        return True
    if any(m in low for m in SKIP_MARKERS):
        return False
    if t.startswith("/") or t.startswith("<"):
        return False
    if QUESTION_ONLY_RE.match(t):
        return False
    if re.search(r"\?\?+", t) and len(t) < 40:
        return True
    return bool(CORRECTION_RE.search(t))


def _ts(v: Any) -> float:
    v = float(v)
    return v / 1000 if v > 1e11 else v


def read_prompts(since_hours: float, now: Optional[float] = None, home: Path = HOME) -> List[Dict[str, Any]]:
    now = now or time.time()
    cutoff = now - since_hours * 3600
    out: List[Dict[str, Any]] = []
    for rel, kind in ((".claude/history.jsonl", "claude"), (".codex/history.jsonl", "codex")):
        p = home / rel
        if not p.exists():
            continue
        with p.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                raw = d.get("timestamp", d.get("ts"))
                if raw is None:
                    continue
                ts = _ts(raw)
                if ts < cutoff:
                    continue
                text = d.get("display") or d.get("text") or ""
                out.append({"ts": ts, "text": text.strip(), "kind": kind,
                            "session": d.get("sessionId") or d.get("session_id") or "",
                            "project": d.get("project") or ""})
    out.sort(key=lambda x: x["ts"])
    return out


def filter_corrections(prompts: List[Dict[str, Any]], cap: int = MAX_PER_DAY) -> List[Dict[str, Any]]:
    seen = set()
    keep = []
    for p in prompts:
        if not is_correction(p["text"]):
            continue
        key = p["text"].lower()[:120]
        if key in seen:
            continue
        seen.add(key)
        keep.append(p)
    return keep[-cap:]


def _iso_ts(s: str) -> float:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _blocks_text(content: Any, kinds=("text", "output_text")) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") in kinds and b.get("text"):
            parts.append(b["text"])
    return "\n".join(parts)


def last_assistant_before(session: str, ts: float, kind: str, home: Path = HOME) -> str:
    """Best effort: the assistant's last text message before `ts` in that session ('' if unknown)."""
    if not session:
        return ""
    if kind == "claude":
        files = glob.glob(str(home / ".claude/projects/*" / f"{session}.jsonl"))
    else:
        files = glob.glob(str(home / ".codex/sessions/*/*/*" / f"*{session}*.jsonl"))
    if not files:
        return ""
    best = ""
    try:
        with open(files[0], encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                t = _iso_ts(d.get("timestamp") or "")
                if t and t >= ts:
                    break
                if kind == "claude" and d.get("type") == "assistant":
                    txt = _blocks_text((d.get("message") or {}).get("content"))
                elif kind == "codex" and (d.get("payload") or {}).get("role") == "assistant":
                    txt = _blocks_text(d["payload"].get("content"))
                else:
                    continue
                if txt.strip():
                    best = txt.strip()
    except OSError:
        return ""
    return best[-900:]


def existing_lessons(cands: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for c in cands:
        q = (c.get("assistant") or "")[-200:] + " " + c["text"][:200]
        r = subprocess.run([*EXPERT_CMD, "wiki", "nudge", "lookup", q.strip(), "--json", "-n", "3"],
                           capture_output=True, text=True, timeout=120)
        try:
            for x in json.loads(r.stdout):
                found[x["id"]] = {"id": x["id"], "page": x["page"], "text": x["text"][:400]}
        except ValueError:
            pass
    return found


PROMPT = """You maintain the lesson wiki of Nudge, a supervisor that pushes coding agents the way the user would.
Below are the user's corrections from the last day (each: id, date, session, the agent's last message before it, the exact words) and EXISTING lessons.
For each correction decide:
- "skip": not a real correction of agent behaviour (venting, one-off typo, unrelated), or already covered by an existing lesson (then also give "dup_of": the existing id).
- "add": a new reusable lesson. Write "text" in exactly this form, max 450 chars:
  Agent <situation, in the words an agent would use about its own work> -> <what the user wants instead, concrete>. '<their exact quote, verbatim>' (<YYYY-MM-DD>, session:<session8>)
- "supersede": an existing lesson is wrong/outdated/narrower; give new "text" as above and "supersedes": [existing ids].
Merge corrections that describe the same behaviour into ONE lesson (list their ids in "from"). Never write near-copies: if an existing lesson already states the same behaviour (even with a different quote or date), use "skip" with dup_of; use "supersede" only when you can make it strictly more accurate.
Output ONLY a JSON array of {"from":[ids],"action":..., "text":..., "supersedes":[...], "dup_of":...}.

CORRECTIONS:
%s

EXISTING LESSONS:
%s
"""


def build_prompt(cands: List[Dict[str, Any]], existing: Dict[str, Dict[str, Any]]) -> str:
    cs = []
    for i, c in enumerate(cands):
        d = datetime.fromtimestamp(c["ts"]).strftime("%Y-%m-%d")
        cs.append(f"[{i}] {d} session:{c['session'][:8]}\nAGENT SAID: {c.get('assistant') or '(unknown)'}\nUSER: {c['text']}")
    ex = [f"({e['id']}) {e['text']}" for e in existing.values()]
    return PROMPT % ("\n\n".join(cs), "\n".join(ex) or "(none)")


def call_model(prompt: str) -> str:
    """One light call on your own login, no tools."""
    from expertlib.router import run_with_router
    d = run_with_router(prompt, mode="cheap")
    if d.get("status") != "ok":
        raise RuntimeError(f"model run failed: {str(d)[:300]}")
    return d["output_text"]


def parse_lessons(raw: str) -> List[Dict[str, Any]]:
    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except ValueError:
        return []
    out = [a for a in arr if isinstance(a, dict) and a.get("action") in ("add", "supersede", "skip")]
    for a in out:
        if isinstance(a.get("keywords"), list):
            a["keywords"] = "|".join(str(k) for k in a["keywords"])
    return out


def write_lesson(l: Dict[str, Any]) -> str:
    cmd = [*EXPERT_CMD, "wiki", "nudge", "add", PAGE, l["text"]]
    if l.get("action") == "supersede" and l.get("supersedes"):
        cmd += ["--supersedes", *map(str, l["supersedes"])]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env={**os.environ, "AGENT": "nudge"})
    return (r.stdout + r.stderr).strip()[-300:]


COMPACT_PROMPT = """You maintain Nudge's wiki page of past corrections. Rewrite the page below as ONE compiled page:
- first line: '# ' + the page title (keep it)
- then one '- ' bullet per distinct lesson: situation -> what the user wants instead, with the short quote,
  date (YYYY-MM-DD) and session:<id8> kept from the source
- merge duplicates and near-duplicates into one bullet (keep the newest date and the clearest quote)
- drop bullets that a newer bullet contradicts
- total under 8000 characters; no other text
PAGE:
%s"""


def compact_page() -> str:
    """The corrections page hit its size limit: merge it with the cheap model, then replace it (reversible, in git)."""
    pfile = NUDGE / "wiki" / "pages" / f"{PAGE}.md"
    out = call_model(COMPACT_PROMPT % pfile.read_text(encoding="utf-8"))
    body = out[out.find("# "):].strip() if "# " in out else ""
    if not body:
        return "compact failed: no page in model output"
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"nudge-compact-{os.getpid()}.md"
    tmp.write_text(body + "\n", encoding="utf-8")
    r = subprocess.run([*EXPERT_CMD, "wiki", "nudge", "compact", PAGE, "--from", str(tmp), "--why", "watcher.py learn: page full"],
                       capture_output=True, text=True, timeout=300, env={**os.environ, "AGENT": "nudge"})
    tmp.unlink(missing_ok=True)
    return (r.stdout + r.stderr).strip()[-300:]


def refused(res: str) -> bool:
    return "REFUSED" in res or "error" in res.lower()


def main(argv: Optional[List[str]] = None) -> int:
    use_persona()
    ap = argparse.ArgumentParser(prog="watcher.py learn")
    ap.add_argument("--dry-run", action="store_true", help="no writes; print lessons")
    ap.add_argument("--since", type=float, default=24, help="hours of history to read")
    ap.add_argument("--max", type=int, default=MAX_PER_DAY)
    a = ap.parse_args(argv)

    prompts = read_prompts(a.since)
    cands = filter_corrections(prompts, a.max)
    print(f"prompts={len(prompts)} corrections={len(cands)}", file=sys.stderr)
    if not cands:
        print("nothing to learn")
        return 0
    for c in cands:
        c["assistant"] = last_assistant_before(c["session"], c["ts"], c["kind"])
    lessons = parse_lessons(call_model(build_prompt(cands, existing_lessons(cands))))
    new = [l for l in lessons if l["action"] in ("add", "supersede") and l.get("text")]
    skipped = [l for l in lessons if l["action"] == "skip"]

    if a.dry_run:
        for l in new:
            print(f"[{l['action']}] {l['text']}"
                  + (f"\n   supersedes: {l.get('supersedes')}" if l.get("supersedes") else ""))
        print(f"-- {len(new)} lessons would be written, {len(skipped)} skipped (duplicate or not a correction)")
        return 0

    today = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# Nudge learned {today}", "", f"{len(prompts)} prompts read, {len(cands)} corrections, {len(new)} lessons written, {len(skipped)} skipped.", "", "## Lessons"]
    compacted = False
    for l in new:
        res = write_lesson(l)
        if "is full" in res and not compacted:  # page at its size limit: compact once, then retry
            compacted = True
            lines.insert(4, f"Compacted {PAGE} first (it was full): {compact_page()}")
            res = write_lesson(l)
        lines += [f"- {l['text']}", f"  - wiki: {res or 'ok'}"]
    lines += ["", "## Skipped"] + [f"- {s.get('dup_of') or 'n/a'}: {s.get('text') or ''}".rstrip(": ") for s in skipped]
    LEARNED_DIR.mkdir(parents=True, exist_ok=True)
    (LEARNED_DIR / f"{today}.md").write_text("\n".join(lines) + "\n")
    print(f"wrote {len(new)} lessons -> {LEARNED_DIR / (today + '.md')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
