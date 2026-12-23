"""Persistent PM scope and evidence checks for attached build supervisors.

Hashes detect stale verification; the reviewer still has to inspect the evidence
and decide whether the observed result actually satisfies the user's request.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import subprocess
import fcntl
import tempfile
import datetime as dt
import copy
from pathlib import Path


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def board_location(cwd):
    root = os.environ.get("PM_ROOT")
    if not root:
        result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                                capture_output=True, text=True)
        root = result.stdout.strip() if result.returncode == 0 else cwd
    root = Path(root).resolve()
    return root, Path(os.environ.get("PM_FILE") or root / ".one-chat-kit/pm/project.json")


def snapshot(root, patterns):
    files = {}
    for pattern in patterns:
        matches = [Path(p) for p in glob.glob(str(Path(root) / os.path.expanduser(pattern)), recursive=True)
                   if Path(p).is_file()]
        if not matches:
            raise ValueError("no evidence files: " + pattern)
        for path in matches:
            files[str(path.resolve())] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def verify_item(root, task, number, observed, tracked):
    specs = task.get("spec", [])
    if number < 1 or number > len(specs):
        raise ValueError("spec number must be between 1 and " + str(len(specs)))
    spec = specs[number - 1]
    _, _, evidence = spec.partition("|")
    if not evidence.strip() or not observed.strip() or not tracked:
        raise ValueError("need spec evidence, the check + observed result, and --out implementation/input paths")
    patterns = list(dict.fromkeys([evidence.strip(), *tracked]))
    task.setdefault("verification", {})[str(number)] = {
        "spec": spec, "observed": observed, "patterns": patterns,
        "files": snapshot(root, patterns),
    }


def _supersession_requests(requests):
    parsed = json.loads(requests)
    if not isinstance(parsed, list) or not parsed or not all(isinstance(r, str) for r in parsed):
        raise ValueError("supersession requires a nonempty JSON list of user requests")
    return parsed


def supersession_graph(task, requests):
    """Only traced, versioned replacements count; legacy notes alone never waive work."""
    request_list = _supersession_requests(requests)
    specs = task.get("spec", [])
    graph, errors = {}, []
    for record in task.get("superseded_specs", []):
        if record.get("schemaVersion") != 1:
            continue
        old, new, request_number = (record.get(k) for k in
                                    ("specNumber", "replacementSpecNumber", "requestNumber"))
        try:
            if any(type(n) is not int for n in (old, new, request_number)):
                raise ValueError("spec/request numbers must be integers")
            if not (1 <= old <= len(specs) and 1 <= new <= len(specs)) or old == new:
                raise ValueError("old and replacement must be distinct existing criteria")
            if record.get("old") != specs[old - 1] or record.get("replacement") != specs[new - 1]:
                raise ValueError("original or replacement criterion text changed")
            if not (1 <= request_number <= len(request_list)):
                raise ValueError("authorizing request does not exist")
            request = request_list[request_number - 1]
            quote = record.get("quote")
            if (not isinstance(quote, str) or not quote.strip() or quote not in request
                    or record.get("request") != request):
                raise ValueError("user quote/request does not match the request archive")
            if not isinstance(record.get("reason"), str) or not record["reason"].strip():
                raise ValueError("replacement reason is required")
            dt.date.fromisoformat(record.get("date", ""))
            if old in graph:
                raise ValueError("duplicate active supersession")
            graph[old] = new
        except (ValueError, TypeError) as exc:
            errors.append(f"invalid supersession #{old}: {exc}")
    for start in graph:
        seen, current = set(), start
        while current in graph:
            if current in seen:
                errors.append(f"supersession cycle from #{start}")
                break
            seen.add(current)
            current = graph[current]
    return ({} if errors else graph), errors


def supersede_spec(board, task_id, old_number, replacement_number, requests,
                   request_number, quote, reason, requests_file):
    """Preserve both criteria and record the user's exact, auditable scope change."""
    task = next(t for t in board["tasks"] if t["id"] == task_id)
    specs = task.get("spec", [])
    if not (1 <= old_number <= len(specs) and 1 <= replacement_number <= len(specs)):
        raise ValueError("old and replacement numbers must refer to existing criteria")
    request_list = _supersession_requests(requests)
    if not (1 <= request_number <= len(request_list)):
        raise ValueError("authorizing request does not exist")
    record = dict(schemaVersion=1, specNumber=old_number,
                  replacementSpecNumber=replacement_number, old=specs[old_number - 1],
                  replacement=specs[replacement_number - 1], requestNumber=request_number,
                  request=request_list[request_number - 1], quote=quote, reason=reason,
                  date=dt.date.today().isoformat(), requestsFile=str(Path(requests_file).resolve()))
    candidate = copy.deepcopy(task)
    previous = [r for r in candidate.get("superseded_specs", []) if r.get("old") == record["old"]]
    candidate["superseded_specs"] = [r for r in candidate.get("superseded_specs", [])
                                    if r.get("old") != record["old"]] + [record]
    _, errors = supersession_graph(candidate, requests)
    if errors:
        raise ValueError("; ".join(errors))
    if previous == [record]:
        return record
    candidate.setdefault("supersession_history", []).extend(previous)
    task.update(candidate)
    return record


def supersession_inputs(task):
    paths = {r.get("requestsFile") for r in task.get("superseded_specs", [])
             if r.get("schemaVersion") == 1}
    if not paths:
        return {}, []
    if len(paths) != 1 or None in paths:
        return {}, ["supersession request archive must be a single existing file"]
    try:
        return supersession_graph(task, Path(next(iter(paths))).read_text())
    except (OSError, ValueError, TypeError) as exc:
        return {}, ["cannot verify supersession request archive: " + str(exc)]


def verification_failure(root, task, number):
    spec = task.get("spec", [])[number - 1]
    record = task.get("verification", {}).get(str(number), {})
    if record.get("spec") != spec or not record.get("observed") or not record.get("files"):
        return "not individually verified"
    try:
        if snapshot(root, record["patterns"]) != record["files"]:
            return "stale verification: implementation, inputs or evidence changed; recheck this item"
    except (OSError, ValueError, KeyError) as exc:
        return str(exc)
    return ""


def audit(root, board, key, requests):
    """Check every scoped item, including closed/archived tasks; never execute board commands."""
    issues, rows = [], []
    scope = board.get("missions", {}).get(key)
    if not scope or not scope.get("tasks"):
        return ["mission has no PM checklist: register every requirement with pm mission"], rows
    if scope.get("requests_sha256") != fingerprint(requests):
        issues.append("request history changed: reconcile ALL requests with PM specs, then refresh pm mission")
    tasks = {t["id"]: t for t in board.get("tasks", [])}
    for index, request in enumerate(json.loads(requests), 1):
        links = scope.get("coverage", {}).get(str(index), [])
        valid = [link for link in links if link.get("request") == request
                 and link.get("reason") and link.get("task") in scope["tasks"]
                 and link.get("spec") in tasks.get(link.get("task"), {}).get("spec", [])]
        if not valid:
            issues.append(f"request #{index}: no explicit link to a current acceptance criterion (pm cover)")
    for task_id in scope["tasks"]:
        task = tasks.get(task_id)
        if not task:
            issues.append(task_id + ": task disappeared")
            continue
        specs = task.get("spec", [])
        previous = scope.get("specs", {}).get(task_id, [])
        if any(spec not in specs for spec in previous):
            issues.append(task_id + ": original requirements were removed")
        if not specs:
            issues.append(task_id + ": no acceptance criteria")
        if task.get("status") != "完了" and not (
                task.get("status") == "アーカイブ済み" and task.get("archived_completion")):
            issues.append(task_id + ": not complete (waiting/dropped/partial is not done)")
        graph, supersession_errors = supersession_graph(task, requests)
        issues.extend(task_id + ": " + error for error in supersession_errors)
        failures = {n: verification_failure(root, task, n) for n in range(1, len(specs) + 1)
                    if n not in graph}
        for number, spec in enumerate(specs, 1):
            label = f"{task_id}#{number}"
            if number in graph:
                terminal = graph[number]
                while terminal in graph:
                    terminal = graph[terminal]
                failure = failures[terminal]
                result = (f"replacement #{terminal} pending: {failure}" if failure
                          else f"replacement #{terminal} verified")
                rows.append(f"{label} SUPERSEDED | {spec} | {result}; original text retained")
                if failure:
                    issues.append(label + ": " + result)
                continue
            failure = failures[number]
            observed = task.get("verification", {}).get(str(number), {}).get("observed", "")
            rows.append(f"{label} {'FAIL' if failure else 'PASS'} | {spec} | {failure or observed}")
            if failure:
                issues.append(label + ": " + failure)
    return issues, rows


def register(board, key, requests, task_ids):
    parsed = json.loads(requests)
    if not isinstance(parsed, list) or not parsed or not all(isinstance(r, str) for r in parsed):
        raise ValueError("request archive must be a nonempty JSON list of user messages")
    tasks = {t["id"]: t for t in board.get("tasks", [])}
    if not task_ids or any(i not in tasks for i in task_ids):
        raise ValueError("mission needs existing PM task IDs")
    scope = board.setdefault("missions", {}).setdefault(key, {"tasks": [], "specs": {}})
    scope["requests_sha256"] = fingerprint(requests)
    for task_id in task_ids:
        if task_id not in scope["tasks"]:
            scope["tasks"].append(task_id)
        saved = scope["specs"].setdefault(task_id, [])
        for spec in tasks[task_id].get("spec", []):
            if spec not in saved:
                saved.append(spec)


def cover(board, key, requests, request_number, task_id, spec_number, reason):
    """Explicit, reviewable traceability; registering a new request is not coverage."""
    scope = board["missions"][key]
    request_list = json.loads(requests)
    task = next(t for t in board["tasks"] if t["id"] == task_id)
    if task_id not in scope["tasks"] or not reason.strip():
        raise ValueError("need a scoped task and coverage rationale")
    if not (1 <= request_number <= len(request_list) and 1 <= spec_number <= len(task.get("spec", []))):
        raise ValueError("request and spec numbers must refer to existing 1-based entries")
    link = {"request": request_list[request_number - 1], "task": task_id,
            "spec": task["spec"][spec_number - 1], "reason": reason}
    links = scope.setdefault("coverage", {}).setdefault(str(request_number), [])
    if link not in links:
        links.append(link)


def audit_signature(board, key, requests):
    scope = {k: v for k, v in board["missions"][key].items()
             if k not in ("audit_receipt", "final_done")}
    tasks = [t for t in board["tasks"] if t["id"] in scope["tasks"]]
    return fingerprint(json.dumps([scope, tasks, requests], sort_keys=True, ensure_ascii=False))


def confirm_audit(board, key, requests, token):
    board["missions"][key]["audit_receipt"] = {
        "token": token, "signature": audit_signature(board, key, requests)}


def confirmed_audit(board_path, key, requests, token):
    try:
        board = json.loads(Path(board_path).read_text())
        receipt = board["missions"][key].get("audit_receipt", {})
        return (bool(token) and receipt.get("token") == token
                and receipt.get("signature") == audit_signature(board, key, requests))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def read_audit(root, board_path, key, requests):
    try:
        return audit(root, json.loads(Path(board_path).read_text()), key, requests)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return ["PM checklist unavailable: " + str(exc)], []


def record_final_done(root, board_path, key, request_file, token=None):
    """Called by the watcher only after confirmed-DONE delivery, never by pm done/audit."""
    board_path = Path(board_path)
    with open(str(board_path) + ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        board = json.loads(board_path.read_text())
        requests = Path(request_file).read_text()
        issues, _ = audit(root, board, key, requests)
        if issues:
            raise ValueError("final completion changed: " + "; ".join(issues))
        if token and not confirmed_audit(board_path, key, requests, token):
            raise ValueError("final audit receipt changed")
        board["missions"][key]["final_done"] = {
            "request_file": str(Path(request_file).resolve()),
            "signature": audit_signature(board, key, requests),
        }
        fd, tmp = tempfile.mkstemp(prefix="project.", suffix=".tmp", dir=board_path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(board, stream, indent=1, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, board_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def require_final_done(root, board, task_id):
    """Keep rows until every owning mission has delivered its current final DONE."""
    scopes = {key: scope for key, scope in board.get("missions", {}).items()
              if task_id in scope.get("tasks", [])}
    if not scopes:
        raise ValueError("keep completed task visible: no bound mission with confirmed final DONE")
    requests_by_key = {}
    for key, scope in scopes.items():
        receipt = scope.get("final_done", {})
        if not receipt:
            raise ValueError(f"keep task visible: {key} has not reached confirmed final DONE")
        requests = Path(receipt["request_file"]).read_text()
        if receipt.get("signature") != audit_signature(board, key, requests):
            raise ValueError(f"keep task visible: {key} changed since final DONE")
        issues, _ = audit(root, board, key, requests)
        if issues:
            raise ValueError("keep task visible: " + "; ".join(issues))
        requests_by_key[key] = requests
    return requests_by_key


def retain_final_done_after_archive(board, requests_by_key):
    """Only the checked archive operation may carry final receipts across its own mutation."""
    for key, requests in requests_by_key.items():
        board["missions"][key]["final_done"]["signature"] = audit_signature(board, key, requests)
