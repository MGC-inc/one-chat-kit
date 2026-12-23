#!/usr/bin/env python3
"""recheck: 直したものが、あとになっても直ったままかを確かめに戻るCLI

一度直っても、次の日の自動の仕事で元に戻ることがある。何が問題で、何を見れば直ったと言えるかを一枚のメモ（case）に書いておくと、
決めた時刻に自分の Claude か Codex が見に行き、だめなら直して、また後で確かめる。書き方は case-template.md。

  recheck.py arm 名前 --brief メモ.md --at "2027-01-07 15:00" [--recheck 1d] [--max-attempts 5]
  recheck.py status [名前]     予定と結果
  recheck.py run 名前          時刻を待たずに、今すぐ
  recheck.py cancel 名前
  recheck.py install | uninstall   15分おきに、時刻の来たものを動かす（due がその一回分）

次にどうするかは、AIではなく、このプログラムが決める。
- fixed（直っている）      終わり。もう戻らない
- repaired（直した）       --recheck のあとで、もう一度確かめる
- not_fixed（直らない）    知らせて、--recheck のあとで、もう一度
- 答えがない               一回と数え、--retry のあとで、もう一度
- --max-attempts に達した  人を呼んで、終わり
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helper import DATA, HERE, ask, last_json, log, notify as post, now, schedule, too_wide  # noqa: E402

STATE_DIR = DATA / "cases"
LOCK_PATH = DATA / "due.lock"
VERDICTS = ("fixed", "repaired", "not_fixed")
OPEN = ("armed",)

def iso(value: dt.datetime) -> str:
    return value.astimezone().isoformat(timespec="seconds")


def parse_when(text: str) -> dt.datetime:
    text = text.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(text, fmt).astimezone()
        except ValueError:
            pass
    parsed = dt.datetime.fromisoformat(text)
    return parsed.astimezone()


def parse_duration(text: str) -> dt.timedelta:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhd])\s*", text or "")
    if not m:
        raise SystemExit(f"bad duration {text!r}; use e.g. 30m, 6h, 1d")
    amount, unit = float(m.group(1)), m.group(2)
    return {"m": dt.timedelta(minutes=amount), "h": dt.timedelta(hours=amount), "d": dt.timedelta(days=amount)}[unit]


def case_path(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""):
        raise SystemExit(f"invalid case name: {name!r}")
    return STATE_DIR / f"{name}.json"


def load_case(name: str) -> dict[str, Any]:
    path = case_path(name)
    if not path.is_file():
        raise SystemExit(f"no such case: {name}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_case(case: dict[str, Any]) -> None:
    path = case_path(case["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    case["updated_at"] = iso(now())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(case, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def all_cases() -> list[dict[str, Any]]:
    if not STATE_DIR.is_dir():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(STATE_DIR.glob("*.json"))]


def brief_text(case: dict[str, Any]) -> str:
    return Path(case["brief"]).read_text(encoding="utf-8")


# --- prompt / verdict ----------------------------------------------------------------

def build_prompt(case: dict[str, Any]) -> str:
    keys = ("at", "verdict", "cause", "changes", "next", "summary_ja")
    history = [{k: a.get(k) for k in keys} for a in case.get("attempts", [])]
    return (
        f"{(HERE / 'recheck-agent.md').read_text(encoding='utf-8')}\n\n# Case `{case['name']}`: attempt {len(case.get('attempts', [])) + 1} "
        f"of at most {case['max_attempts']}. Follow the procedure above: run the checks first; change "
        "nothing if they pass; otherwise repair inside the allowed scope and re-check. "
        "End with the one JSON object.\n\n"
        f"## Case brief\n\n{brief_text(case)}\n\n"
        f"## Earlier attempts on this case\n\n{json.dumps(history, ensure_ascii=False, indent=1) if history else '(none)'}\n"
    )


def run_agent(case: dict[str, Any], prompt: str) -> str:
    return ask(prompt, Path(case["cwd"]), case["ai"], case["minutes"], case["allow"])


# --- the chain --------------------------------------------------------------------------

def apply_result(case: dict[str, Any], verdict: dict[str, Any] | None, raw_tail: str,
                 *, notify: Callable[[str], None]) -> dict[str, Any]:
    """Record one attempt and decide the case's next state. Pure apart from `notify`."""
    stamp = now()
    attempt = {"at": iso(stamp), "verdict": (verdict or {}).get("verdict") or "error"}
    if verdict:
        attempt.update({k: verdict.get(k) for k in ("checks", "cause", "changes", "next", "summary_ja")})
    else:
        attempt["error"] = raw_tail[-1500:]
    case.setdefault("attempts", []).append(attempt)
    title = case.get("title") or case["name"]
    used = len(case["attempts"])

    if attempt["verdict"] == "fixed":
        case["status"] = "fixed"
        case["closed_at"] = iso(stamp)
        case["next_check_at"] = None
        log(f"{case['name']}: fixed on attempt {used}; case closed, nothing re-armed")
        return case

    if used >= case["max_attempts"]:
        case["status"] = "escalated"
        case["closed_at"] = iso(stamp)
        case["next_check_at"] = None
        notify(f"修理確認「{title}」: {used}回確認しても直っていません。手動対応が必要です。\n"
               f"最新: {attempt.get('summary_ja') or attempt.get('error', '')[:300]}\n"
               f"次の手順: {attempt.get('next') or '-'}")
        log(f"{case['name']}: escalated after {used} attempts")
        return case

    delay = parse_duration(case["retry"] if attempt["verdict"] == "error" else case["recheck"])
    case["status"] = "armed"
    case["next_check_at"] = iso(stamp + delay)
    if attempt["verdict"] == "repaired":
        notify(f"修理確認「{title}」: 直っていなかったため修理しました。{case['next_check_at'][:16]} にもう一度確認します。\n"
               f"{attempt.get('summary_ja') or ''}")
    elif attempt["verdict"] == "not_fixed":
        notify(f"修理確認「{title}」: まだ直っていません（{used}/{case['max_attempts']}回目）。{case['next_check_at'][:16]} に再確認します。\n"
               f"{attempt.get('summary_ja') or ''}\n次の手順: {attempt.get('next') or '-'}")
    log(f"{case['name']}: {attempt['verdict']} on attempt {used}; re-armed for {case['next_check_at']}")
    return case


def run_case(name: str, *, runner=run_agent, notify: Callable[[str], None] = post) -> dict[str, Any]:
    case = load_case(name)
    if case["status"] not in OPEN:
        log(f"{name}: status {case['status']}; not running")
        return case
    prompt = build_prompt(case)
    log(f"{name}: running attempt {len(case.get('attempts', [])) + 1}")
    output = runner(case, prompt)
    verdict = last_json(output, "verdict", VERDICTS)
    if verdict is None:
        log(f"{name}: no usable verdict")
    case = apply_result(case, verdict, output, notify=notify)
    save_case(case)
    return case


# --- commands ---------------------------------------------------------------------------

def cmd_arm(args: argparse.Namespace) -> int:
    brief = Path(args.brief).expanduser().resolve()
    if not brief.is_file():
        raise SystemExit(f"brief not found: {brief}")
    path = case_path(args.name)
    if path.is_file() and load_case(args.name).get("status") in OPEN and not args.replace:
        raise SystemExit(f"case {args.name} is already armed; pass --replace to re-arm it")
    if too_wide(Path(args.cwd)):
        raise SystemExit("--cwd が広すぎます。直してよいフォルダだけを指定してください")
    parse_duration(args.recheck), parse_duration(args.retry)
    case = {
        "name": args.name,
        "title": args.title or args.name,
        "brief": str(brief),
        "cwd": str(Path(args.cwd).expanduser()),
        "ai": args.ai,
        "minutes": args.minutes,
        "allow": args.allow,
        "recheck": args.recheck,
        "retry": args.retry,
        "max_attempts": args.max_attempts,
        "status": "armed",
        "next_check_at": iso(parse_when(args.at)),
        "created_at": iso(now()),
        "attempts": [],
    }
    save_case(case)
    log(f"{args.name}: armed for {case['next_check_at']}")
    print(json.dumps(case, ensure_ascii=False, indent=2))
    return 0


def cmd_due(args: argparse.Namespace) -> int:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # previous tick still working a case
        current = now()
        for case in all_cases():
            if case.get("status") in OPEN and case.get("next_check_at") and parse_when(case["next_check_at"]) <= current:
                try:
                    run_case(case["name"])
                except Exception as exc:  # noqa: BLE001 - one bad case must not stop the others
                    log(f"{case['name']}: runner crashed: {exc}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    case = run_case(args.name)
    print(json.dumps({k: case.get(k) for k in ("name", "status", "next_check_at")} | {"last": case["attempts"][-1] if case.get("attempts") else None},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cases = [load_case(args.name)] if args.name else all_cases()
    for c in cases:
        last = (c.get("attempts") or [{}])[-1]
        print(f"{c['name']:<28} {c['status']:<10} next={c.get('next_check_at') or '-':<26} "
              f"attempts={len(c.get('attempts', []))}/{c['max_attempts']} last={last.get('verdict', '-')}")
    if not cases:
        print("まだありません")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    case = load_case(args.name)
    case["status"] = "cancelled"
    case["next_check_at"] = None
    save_case(case)
    log(f"{args.name}: cancelled")
    print(f"{args.name}: cancelled")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    arm = sub.add_parser("arm", help="schedule a case's first check")
    arm.add_argument("name")
    arm.add_argument("--brief", required=True, help="markdown: problem, checks, allowed scope, never-do")
    arm.add_argument("--at", required=True, help='first check time on this computer, e.g. "2027-01-07 15:00"')
    arm.add_argument("--title", default="")
    arm.add_argument("--cwd", required=True, help="the folder the AI may work in (not your home folder)")
    arm.add_argument("--ai", choices=("claude", "codex"), default="", help="left out: the one in settings.json")
    arm.add_argument("--minutes", type=int, default=40)
    arm.add_argument("--allow", action="append", default=[], help='more the AI may do, e.g. "Bash(python3 check.py)" (Claude)')
    arm.add_argument("--recheck", default="1d", help="next check after a repair or a failed check")
    arm.add_argument("--retry", default="1h", help="next check after a run that gave no verdict")
    arm.add_argument("--max-attempts", type=int, default=5)
    arm.add_argument("--replace", action="store_true")
    sub.add_parser("due", help="run every armed case whose time has come (what install runs)")
    run = sub.add_parser("run", help="run one case now")
    run.add_argument("name")
    st = sub.add_parser("status")
    st.add_argument("name", nargs="?")
    cancel = sub.add_parser("cancel")
    cancel.add_argument("name")
    for name in ("install", "uninstall"):
        sub.add_parser(name)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd in ("install", "uninstall"):
        return schedule("repair-recheck", [str(Path(__file__).resolve()), "due"], 900, stop=args.cmd == "uninstall")
    return {"arm": cmd_arm, "due": cmd_due, "run": cmd_run, "status": cmd_status, "cancel": cmd_cancel}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
