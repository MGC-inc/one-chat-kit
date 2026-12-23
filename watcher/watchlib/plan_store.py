"""Session execution overlay in the existing PM store.

This module never launches workers. Its durable launch requests are consumed by the
supervising session's native worker API; results need explicit reviewer acceptance.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ACTIVE = {"claimed", "launch_intent", "running", "review", "dispatch_unknown"}
STATES = ACTIVE | {"pending", "accepted", "failed", "cancelled"}


class PlanError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_root(root=None) -> Path:
    if root or os.environ.get("PM_ROOT"):
        return Path(root or os.environ["PM_ROOT"]).expanduser().resolve()
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(r.stdout.strip() if r.returncode == 0 else os.getcwd()).resolve()


def store_path(root) -> Path:
    # Honor the existing PM_FILE override, so both PM interfaces address one store.
    return Path(os.environ.get("PM_FILE") or resolve_root(root) / ".one-chat-kit/pm/project.json")


def identity(host=None, session=None):
    if host is None:
        if session:
            raise PlanError("Explicit --host required with explicit --session")
        if os.environ.get("CODEX_THREAD_ID"):
            host, session = "codex", os.environ["CODEX_THREAD_ID"]
        elif os.environ.get("CLAUDE_CODE_SESSION_ID"):
            host, session = "claude", os.environ["CLAUDE_CODE_SESSION_ID"]
    else:
        env_key = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}.get(host)
        session = session or (os.environ.get(env_key) if env_key else None)
    if not session or host not in {"codex", "claude"}:
        raise PlanError("Explicit --host and --session required when matching native session environment is absent")
    return host, session


def key(host, session, mission):
    if not mission:
        raise PlanError("--mission is required")
    return f"{host}:{session}:{mission}"


def _load(path):
    if not path.exists():
        return {"phases": [], "tasks": [], "zatsumu": []}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise PlanError("PM store must be a JSON object")
    return data


def validate(plan):
    tasks = plan["tasks"]
    ids = [t["id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise PlanError("Duplicate task IDs")
    by_id = {t["id"]: t for t in tasks}
    visited, visiting = set(), set()
    def visit(task_id):
        if task_id not in by_id:
            raise PlanError(f"Missing dependency: {task_id}")
        if task_id in visiting:
            raise PlanError(f"Dependency cycle at {task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dep in by_id[task_id].get("deps", []):
            visit(dep)
        visiting.remove(task_id)
        visited.add(task_id)
    for t in tasks:
        if t.get("state") not in STATES:
            raise PlanError(f"Invalid state for {t['id']}")
        visit(t["id"])


def read_plan(root, host, session, mission):
    host, session = identity(host, session)
    data = _load(store_path(root))
    plan = data.get("execution_plans", {}).get(key(host, session, mission))
    if plan is None:
        raise PlanError("No execution plan for this session and mission")
    validate(plan)
    projection = copy.deepcopy(plan)
    projection["readiness"] = readiness(plan, data.get("execution_plans", {}).values())
    return projection


def _mutate(root, host, session, mission, operation):
    path = store_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _load(path)
        plans = data.setdefault("execution_plans", {})
        plan_key = key(host, session, mission)
        plan = plans.get(plan_key)
        result, plan = operation(plan, plans)
        validate(plan)
        plan["revision"] = (plans.get(plan_key) or {}).get("revision", 0) + 1
        plan["updated_at"] = now()
        plans[plan_key] = plan
        fd, tmp = tempfile.mkstemp(prefix="project.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as out:
                json.dump(data, out, ensure_ascii=False, indent=2)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return copy.deepcopy(result if result is not None else plan)


def _task(plan, task_id):
    if plan is None:
        raise PlanError("Initialize this session plan first")
    for task in plan["tasks"]:
        if task["id"] == task_id:
            return task
    raise PlanError(f"Unknown task: {task_id}")


def readiness(plan, plans=None):
    if plans is None and "readiness" in plan:
        return copy.deepcopy(plan["readiness"])
    validate(plan)
    by_id = {t["id"]: t for t in plan["tasks"]}
    all_plans = list(plans) if plans is not None else [plan]
    occupied = {}
    active = 0
    for peer in all_plans:
        for task in peer.get("tasks", []):
            if task["state"] not in ACTIVE:
                continue
            if (peer["host"], peer["session"]) == (plan["host"], plan["session"]):
                active += 1
            for resource in task.get("resources", []):
                occupied[resource] = {"task": task["id"], "mission": peer["mission"], "session": peer["session"], "host": peer["host"]}
    ready, blocked = [], []
    for t in plan["tasks"]:
        if t["state"] != "pending":
            continue
        unmet = [dep for dep in t.get("deps", []) if by_id[dep]["state"] != "accepted"]
        conflicts = {r: occupied[r] for r in t.get("resources", []) if r in occupied}
        if unmet or conflicts or t.get("external_wait"):
            entry = {"id": t["id"], "dependencies": unmet, "resources": conflicts}
            if t.get("external_wait"):
                entry.update(reason="external_wait", wait_condition=t.get("wait_condition", ""), last_checked_at=t.get("last_checked_at"))
            blocked.append(entry)
        else:
            ready.append(t["id"])
    return {"revision": plan["revision"], "session": plan["session"], "mission": plan["mission"], "ready": ready,
            "blocked": blocked, "active": active}


def _csv(value):
    return list(dict.fromkeys(x.strip() for x in (value or "").split(",") if x.strip()))


def _attempt(task, attempt):
    if not task.get("attempts") or task["attempts"][-1]["id"] != attempt:
        raise PlanError("Attempt does not match the task's current durable attempt")
    return task["attempts"][-1]


def _event(task, action, **details):
    task.setdefault("history", []).append({"at": now(), "action": action, **details})


def execute(args):
    host, session = identity(args.host, args.session)
    action, mission, root = args.plan_action, args.mission, args.root
    if action in {"show", "ready"}:
        plan = read_plan(root, host, session, mission)
        return readiness(plan) if action == "ready" else plan
    def operation(plan, plans):
        if action == "init":
            if plan:
                if args.title and args.title != plan["title"]:
                    raise PlanError("Plan already exists; init does not overwrite it")
                return None, plan
            return None, {"version": 1, "revision": 0, "host": host, "session": session, "mission": mission,
                          "title": args.title or mission, "external_project_id": args.external_project_id,
                          "tasks": [], "created_at": now()}
        if plan is None:
            raise PlanError("Initialize this session plan first")
        if action == "task":
            try:
                t = _task(plan, args.id)
            except PlanError:
                t = None
            if t and t["state"] != "pending":
                raise PlanError("Only pending task definitions may be edited")
            t = t or {"id": args.id, "state": "pending", "pct": 0, "attempts": []}
            if not args.title or not args.acceptance or not args.brief:
                raise PlanError("Task requires title, acceptance, and executable brief")
            resources = t.get("resources", []) if args.resources is None else _csv(args.resources)
            t.update(title=args.title, deps=_csv(args.deps), resources=resources, owner=args.owner,
                     acceptance=args.acceptance, brief=args.brief, external_task_id=args.external_task_id,
                     estimate_minutes=args.estimate_minutes)
            if args.estimate_minutes is not None and (not math.isfinite(args.estimate_minutes) or args.estimate_minutes <= 0):
                raise PlanError("Estimate must be positive or omitted (unknown)")
            if t not in plan["tasks"]:
                plan["tasks"].append(t)
            _event(t, "defined")
            return t, plan
        t = _task(plan, args.id)
        if action == "details":
            fields = ("estimate_min_minutes", "estimate_max_minutes", "estimate_basis", "estimate_confidence",
                      "wait_condition", "last_checked_at", "recorded_completed_at", "gate_done", "gate_total")
            changes = {field: getattr(args, field) for field in fields if getattr(args, field) is not None}
            if args.resources is not None:
                if t["state"] != "pending":
                    raise PlanError("Resource metadata may change only while task is pending")
                changes["resources"] = _csv(args.resources)
            if args.external_wait is not None:
                changes["external_wait"] = args.external_wait
            if args.source_ref is not None:
                if not all(ref.strip() for ref in args.source_ref):
                    raise PlanError("Source references must be nonempty")
                changes["source_refs"] = args.source_ref
            if not changes:
                raise PlanError("Details requires at least one provided metadata field")
            merged = {**t, **changes}
            if any(field in changes for field in ("estimate_min_minutes", "estimate_max_minutes")):
                lower, upper = merged.get("estimate_min_minutes"), merged.get("estimate_max_minutes")
                if lower is None or upper is None or not all(math.isfinite(v) and v > 0 for v in (lower, upper)) or lower > upper:
                    raise PlanError("Estimate range requires finite positive min <= max")
                changes["estimate_minutes"] = lower / 2 + upper / 2
            if any(field in changes for field in ("gate_done", "gate_total")):
                done, total = merged.get("gate_done"), merged.get("gate_total")
                if done is None or total is None or not 0 <= done <= total:
                    raise PlanError("Gate counters require 0 <= done <= total")
            for field in ("last_checked_at", "recorded_completed_at"):
                if field in changes:
                    try:
                        datetime.fromisoformat(changes[field].replace("Z", "+00:00"))
                    except ValueError:
                        raise PlanError(field.replace("_", "-") + " must be an ISO timestamp") from None
            t.update(changes)
            _event(t, "details", changes=changes)
            return t, plan
        if action == "adopt":
            matching_env = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}[host]
            if os.environ.get(matching_env) != session:
                raise PlanError("Adoption must address the current actual native session")
            if not re.fullmatch(r"/[a-z0-9_]+(?:/[a-z0-9_]+)+", args.worker_id):
                raise PlanError("Adoption requires an existing native canonical worker name")
            proof = Path(args.evidence).expanduser()
            if not proof.is_absolute():
                proof = resolve_root(root) / proof
            if not proof.is_file() or proof.stat().st_size == 0:
                raise PlanError("Adoption requires a nonempty existing local receipt file")
            proof_bytes = proof.read_bytes()
            try:
                inventory = json.loads(proof_bytes)
            except ValueError:
                raise PlanError("Adoption requires a structured actual-native-agent-inventory/1 receipt") from None
            if not isinstance(inventory, dict) or inventory.get("schema") != "actual-native-agent-inventory/1":
                raise PlanError("Adoption requires a structured actual-native-agent-inventory/1 receipt")
            if inventory.get("fixedSession") != session:
                raise PlanError("Native inventory receipt belongs to a different session")
            if not isinstance(inventory.get("agents"), list):
                raise PlanError("Native inventory receipt requires an agents list")
            matching_workers = [entry for entry in inventory["agents"] if isinstance(entry, dict) and entry.get("worker_id") == args.worker_id]
            if len(matching_workers) != 1:
                raise PlanError("Native inventory must identify exactly one matching worker")
            observed = matching_workers[0]
            if observed.get("status") not in {"running", "completed"}:
                raise PlanError("Unknown/failed worker status requires explicit failure reconciliation")
            observed_state = "review" if observed["status"] == "completed" else "running"
            if observed_state == "review" and not str(observed.get("actualLatestResult", "")).strip():
                raise PlanError("Completed native inventory requires its actual latest result")
            if not args.reason.strip():
                raise PlanError("Adoption requires a current-owner verification reason")
            if args.started_at is not None:
                try:
                    datetime.fromisoformat(args.started_at.replace("Z", "+00:00"))
                except ValueError:
                    raise PlanError("started-at must be an ISO timestamp") from None
            if args.capacity < 1:
                raise PlanError("Capacity must be the actual positive native host limit")
            if t["state"] in ACTIVE:
                current = t.get("attempts", [])[-1] if t.get("attempts") else {}
                if current.get("mode") == "adopted" and current.get("worker_id") == args.worker_id:
                    if observed_state == "review" and t["state"] == "running":
                        raise PlanError("Native inventory reports completed; record the actual result with plan report before acceptance")
                    return {"task": t, "attempt": current, "reused": True}, plan
                raise PlanError("Cannot adopt replacement for an active or uncertain attempt")
            if t["state"] != "pending":
                raise PlanError("Adoption requires a pending task")
            for peer in plans.values():
                if (peer.get("host"), peer.get("session")) != (host, session):
                    continue
                for other in peer.get("tasks", []):
                    if other["state"] in ACTIVE and other.get("attempts") and other["attempts"][-1].get("worker_id") == args.worker_id:
                        raise PlanError("Worker is already active on another task in this session")
            ready = readiness(plan, plans.values())
            if t["id"] not in ready["ready"]:
                raise PlanError("Task is not ready for adoption; inspect dependencies/resources/external wait")
            if ready["active"] >= args.capacity:
                raise PlanError("Native worker capacity exhausted")
            attempt = {"id": f"{t['id']}:adopt:{len(t['attempts']) + 1}", "mode": "adopted", "state": observed_state,
                       "worker_id": args.worker_id, "task_name": args.worker_id.rsplit("/", 1)[-1],
                       "main_session": session, "host": host, "resources": t["resources"], "brief": t["brief"],
                       "adopted_at": now(), "source_evidence": str(proof.resolve()),
                       "source_evidence_sha256": hashlib.sha256(proof_bytes).hexdigest(), "adoption_reason": args.reason,
                       "progress_known": False}
            if args.started_at is not None:
                attempt["started_at"] = args.started_at
            if observed_state == "review":
                attempt.update(result=observed["actualLatestResult"], evidence=[str(proof.resolve())], reported_at=now())
            t["attempts"].append(attempt)
            t["state"] = observed_state
            t["progress_known"] = False
            _event(t, "adopt", attempt=attempt["id"], worker_id=args.worker_id)
            return {"task": t, "attempt": attempt, "reused": False}, plan
        if action == "claim":
            if t.get("external_wait"):
                raise PlanError("Task is externally waiting; explicit details --clear-external-wait required before claim")
            if args.capacity < 1:
                raise PlanError("Capacity must be the actual positive native host limit")
            if t["state"] in ACTIVE:
                return {"task": t, "attempt": t["attempts"][-1], "reused": True}, plan
            ready = readiness(plan, plans.values())
            if t["id"] not in ready["ready"]:
                raise PlanError("Task is not ready; inspect plan ready for dependencies/resources")
            if ready["active"] >= args.capacity:
                raise PlanError("Native worker capacity exhausted")
            attempt_id = f"{t['id']}:{len(t['attempts']) + 1}"
            suffix = hashlib.sha256(f"{host}:{session}:{mission}:{attempt_id}".encode()).hexdigest()[:12]
            stem = re.sub(r"[^a-z0-9_]", "_", t["id"].lower())[:30]
            attempt = {"id": attempt_id, "task_name": f"plan_{stem}_{suffix}", "state": "claimed", "claimed_at": now(),
                       "main_session": session, "host": host, "brief": t["brief"], "resources": t["resources"]}
            t["attempts"].append(attempt)
            t["state"] = "claimed"
            _event(t, "claimed", attempt=attempt_id)
            return {"task": t, "attempt": attempt, "reused": False}, plan
        a = _attempt(t, args.attempt)
        if action == "intent":
            if t["state"] not in {"claimed", "launch_intent"}:
                raise PlanError("Launch intent requires claimed task")
            t["state"] = a["state"] = "launch_intent"
            a.setdefault("intent_at", now())
        elif action == "started":
            if args.main:
                if t.get("owner") not in {"orchestrator", "main"}:
                    raise PlanError("Main execution is restricted to orchestrator/main owned tasks")
                matching_env = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}[host]
                if os.environ.get(matching_env) != session:
                    raise PlanError("Main execution must address the current actual native session")
                worker_id = "main:" + session
            else:
                worker_id = args.worker_id
                if not worker_id.startswith("/") or worker_id.rsplit("/", 1)[-1] != a["task_name"]:
                    raise PlanError("Native canonical worker identity must match this attempt task_name")
            if t["state"] not in {"launch_intent", "dispatch_unknown", "running"}:
                raise PlanError("Record durable launch intent before worker startup")
            if a.get("worker_id") and a["worker_id"] != worker_id:
                raise PlanError("Attempt already belongs to a different worker")
            t["state"] = a["state"] = "running"
            a["worker_id"] = worker_id
            a["executor"] = "main" if args.main else "native_worker"
            a.setdefault("started_at", now())
        elif action == "progress":
            if t["state"] not in {"running", "review"}:
                raise PlanError("Progress requires a known running worker")
            if not 0 <= args.pct <= 90 or not args.note.strip():
                raise PlanError("Progress requires pct 0..90 and a nonempty note; acceptance owns 100")
            t["pct"] = args.pct
            t["progress_known"] = True
            t["progress"] = args.note
        elif action == "report":
            if t["state"] not in {"running", "review"}:
                raise PlanError("Results require a known running worker")
            if not args.result.strip() or not all(x.strip() for x in args.evidence):
                raise PlanError("Report needs nonempty result and evidence")
            t["state"] = a["state"] = "review"
            t["pct"] = 90
            a.update(result=args.result, evidence=args.evidence, reported_at=now())
        elif action == "accept":
            if t["state"] != "review" or not a.get("evidence"):
                raise PlanError("Acceptance requires reviewed result with evidence")
            if not args.reason.strip():
                raise PlanError("Acceptance requires the orchestrator's review reason")
            t["state"] = a["state"] = "accepted"
            t["pct"] = 100
            t["progress_known"] = True
            a.update(review_reason=args.reason, accepted_at=now())
        elif action == "reject":
            if not args.reason.strip() or not args.next_action.strip():
                raise PlanError("Failure requires reason and concrete next action")
            if t["state"] != "review":
                raise PlanError("Reject requires a reviewed worker result; unresolved launch/running work cannot free slots")
            t["state"] = a["state"] = "failed"
            a.update(review_reason=args.reason, next_action=args.next_action, failed_at=now())
            t["next_action"] = args.next_action
        elif action == "fail":
            if t["state"] != "running":
                raise PlanError("Confirmed terminal failure requires known running worker; uncertain launch must reconcile")
            if not args.reason.strip() or not args.next_action.strip() or not all(e.strip() for e in args.evidence):
                raise PlanError("Terminal failure requires nonempty proof, reason, and next action")
            t["state"] = a["state"] = "failed"
            a.update(failure_evidence=args.evidence, failure_reason=args.reason, next_action=args.next_action, failed_at=now())
            t["next_action"] = args.next_action
        elif action == "retry":
            if t["state"] != "failed":
                raise PlanError("Retry requires a resolved failed attempt, not unknown dispatch")
            t["state"] = "pending"
            t["brief"] = args.brief or t["brief"]
        elif action == "reconcile":
            if not args.reason.strip():
                raise PlanError("Reconciliation requires observed evidence/reason")
            if t["state"] not in {"claimed", "launch_intent", "running", "dispatch_unknown"}:
                raise PlanError("Only unfinished dispatch can be reconciled")
            if args.worker_id:
                if not args.worker_id.startswith("/") or args.worker_id.rsplit("/", 1)[-1] != a["task_name"]:
                    raise PlanError("Native canonical worker identity must match this attempt task_name")
                if a.get("worker_id") and a["worker_id"] != args.worker_id:
                    raise PlanError("Cannot replace known worker identity")
                a["worker_id"] = args.worker_id
                t["state"] = a["state"] = "running"
            elif t["state"] == "claimed":
                # No launch intent exists; this claim can safely be returned to pending.
                t["state"] = "pending"
                a["state"] = "released_before_launch"
            else:
                t["state"] = a["state"] = "dispatch_unknown"
            a["reconciliation"] = args.reason
        else:
            raise PlanError(f"Unknown operation: {action}")
        _event(t, action, attempt=a["id"])
        return t, plan
    return _mutate(root, host, session, mission, operation)


def register_parser(sub):
    parser = sub.add_parser("plan", help="Session execution graph, durable worker claims, and review")
    actions = parser.add_subparsers(dest="plan_action", required=True)
    for name in ("init", "task", "details", "show", "ready", "claim", "adopt", "intent", "started", "progress", "report", "accept", "reject", "fail", "retry", "reconcile"):
        p = actions.add_parser(name)
        p.add_argument("--root")
        p.add_argument("--host", choices=["codex", "claude"])
        p.add_argument("--session")
        p.add_argument("--mission", required=True)
        p.add_argument("--json", action="store_true", help="Output is always structured JSON")
        if name == "init":
            p.add_argument("--title")
            p.add_argument("--external-project-id")
        elif name not in {"show", "ready"}:
            p.add_argument("--id", required=True)
        if name == "task":
            for field in ("title", "deps", "resources", "owner", "acceptance", "brief", "external-task-id"):
                p.add_argument("--" + field, default=None if field == "resources" else "")
            p.add_argument("--estimate-minutes", type=float)
        if name == "details":
            p.add_argument("--resources", default=None, help="Comma-separated exclusive resources; empty explicitly clears, pending tasks only")
            p.add_argument("--estimate-min-minutes", type=float)
            p.add_argument("--estimate-max-minutes", type=float)
            p.add_argument("--estimate-basis")
            p.add_argument("--estimate-confidence", choices=["low", "medium", "high"])
            p.add_argument("--wait-condition")
            p.add_argument("--last-checked-at")
            p.add_argument("--recorded-completed-at")
            p.add_argument("--gate-done", type=int)
            p.add_argument("--gate-total", type=int)
            p.add_argument("--source-ref", action="append")
            wait = p.add_mutually_exclusive_group()
            wait.add_argument("--external-wait", dest="external_wait", action="store_const", const=True, default=None)
            wait.add_argument("--clear-external-wait", dest="external_wait", action="store_const", const=False)
        if name in {"claim", "adopt"}:
            p.add_argument("--capacity", type=int, required=True)
        if name == "adopt":
            p.add_argument("--worker-id", required=True)
            p.add_argument("--evidence", required=True, help="Structured actual-native-agent-inventory/1 JSON receipt from the supervising session")
            p.add_argument("--reason", required=True)
            p.add_argument("--started-at", help="Actual known ISO start time; omitted means unknown")
        if name in {"intent", "started", "progress", "report", "accept", "reject", "fail", "retry", "reconcile"}:
            p.add_argument("--attempt", required=True)
        if name == "started":
            executor = p.add_mutually_exclusive_group(required=True)
            executor.add_argument("--worker-id")
            executor.add_argument("--main", action="store_true", help="Execute an orchestrator-owned step in this exact native main session")
        if name == "progress":
            p.add_argument("--pct", type=int, required=True)
            p.add_argument("--note", required=True)
        if name == "report":
            p.add_argument("--result", required=True)
            p.add_argument("--evidence", action="append", required=True)
        if name in {"accept", "reject", "fail", "reconcile"}:
            p.add_argument("--reason", required=True)
        if name in {"reject", "fail"}:
            p.add_argument("--next-action", required=True)
        if name == "fail":
            p.add_argument("--evidence", action="append", required=True)
        if name == "retry":
            p.add_argument("--brief")
        if name == "reconcile":
            p.add_argument("--worker-id")
    return parser


def run_command(args):
    try:
        print(json.dumps({"ok": True, "data": execute(args)}, ensure_ascii=False))
        return 0
    except (PlanError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    register_parser(parser.add_subparsers(dest="command", required=True))
    raise SystemExit(run_command(parser.parse_args()))
