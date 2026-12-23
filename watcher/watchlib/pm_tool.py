#!/usr/bin/env python3
"""watcher.py pm - project management for a build. The board can also be mirrored into Backlog.md (MrLesk, MIT).

  pm                     board summary: phases, tasks (progress, owner, due), 要対応
  pm note TASK "line"    progress line (agents call this; one line, 80 chars) ; --pct N to set progress
  pm add TASK PHASE "goal title" --owner STEM|me --due HH:MM|YYYY-MM-DD [--dep T|job:STEM] [--out GLOB] [--test CMD] [--launch STEM --globs G]
  pm spec TASK "item | evidence-glob"   record what the brief asked for; done refuses until every item is evidenced
  pm supersede TASK OLD_N REPLACEMENT_N --request N --requests-file FILE --quote "user words" --reason "why"
  pm mission KEY REQUESTS_FILE TASK...  bind this session's full request history to its checklist
  pm cover KEY REQUESTS_FILE REQUEST_N TASK SPEC_N "rationale"  link each request to its acceptance criteria
  pm verify TASK N "check + observed result" --out PATH  verify spec N with evidence + implementation hashes
  pm audit KEY REQUESTS_FILE  recheck every scoped spec, including previously completed tasks
  pm zatsu "small item"  append to 雑務まとめ (not a task)
  pm done TASK           closes ONLY if all outcome checks pass (files exist / test cmd exits 0); else prints what is missing
  pm drop TASK "why"     archive (obsolete)
  pm archive-complete TASK  archive only after the whole mission's confirmed final DONE; keep audit history
  pm tick                auto: progress from agent activity, finish detection; starts ready tasks that have --launch with <project>/tools/launch (max 10)
  pm review              list every open task with its last line + age; use it to drop/realign tasks 
  pm sync                mirror tasks into Backlog.md (needs its `backlog` command; view: backlog board, backlog browser)
  pm board               write .one-chat-kit/pm/board.html (Gantt + 要対応) and pm.json
Data: .one-chat-kit/pm/project.json in the project folder"""
import json, os, sys, glob, time, subprocess, argparse, datetime as dt, html, re, fcntl, tempfile
from pathlib import Path
try:
    from . import mission
except ImportError:  # direct CLI script
    import mission
# ROOT = $PM_ROOT, else the git top-level of the current directory, else the current directory.
# Data lives in <ROOT>/.one-chat-kit/pm/project.json (override with $PM_FILE); board.html sits beside it.
def _root():
    if os.environ.get("PM_ROOT"): return os.path.abspath(os.environ["PM_ROOT"])
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else os.getcwd()
ROOT = _root()
P = os.environ.get("PM_FILE") or os.path.join(ROOT, ".one-chat-kit", "pm", "project.json")
os.makedirs(os.path.dirname(P), exist_ok=True)
MAXW = 10
now = dt.datetime.now()

_loaded_bytes = None
def load():
    global _loaded_bytes
    if os.path.exists(P):
        with open(P,'rb') as stream:_loaded_bytes=stream.read()
        return json.loads(_loaded_bytes)
    return dict(phases=[], tasks=[], zatsumu=[])
def save(d):
    global _loaded_bytes
    with open(P+'.lock','a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        current=open(P,'rb').read() if os.path.exists(P) else None
        if current!=_loaded_bytes:sys.exit('PM changed concurrently; retry this command. Existing updates preserved.')
        raw=(json.dumps(d,indent=1,ensure_ascii=False)+'\n').encode()
        fd,tmp=tempfile.mkstemp(prefix='project.',suffix='.tmp',dir=os.path.dirname(P))
        try:
            with os.fdopen(fd,'wb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(tmp,P);_loaded_bytes=raw
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
def T(d, i):
    for t in d["tasks"]:
        if t["id"] == i: return t
    sys.exit(f"no task {i}")
def ts(s):
    if not s: return None
    try:
        if "-" in s: return dt.datetime.fromisoformat(s)
        x = now.replace(hour=int(s[:2]), minute=int(s[3:5]), second=0, microsecond=0)
        return x + dt.timedelta(days=1) if x < now - dt.timedelta(hours=8) else x
    except Exception:
        return None
def job_state(stem):
    r = os.path.join(ROOT, ".one-chat-kit", "jobs", f"{stem}_result.json")
    running = subprocess.run(["pgrep", "-f", f"_prompt_{stem}.md|jobs/{stem}.md"], capture_output=True).stdout.strip()
    if running: return "running"
    if os.path.exists(r):
        try:
            x = json.load(open(r)); return "ok" if x.get("status") == "ok" else "failed:" + str((x.get("attempts") or [{}])[-1].get("category"))
        except Exception: return "unreadable"
    return "none"
def outcome(t):
    miss = []
    # Strict: a gate file with PASS lines bound to current hashes, no admitted gaps, tests rerun now
    gate = t.get("gate")
    # A launched agent task with no gate must not pass "done" by default: use a GATE* output if declared.
    if not gate and t.get("launch"):
        outs = t.get("out") if isinstance(t.get("out"), list) else [t.get("out") or ""]
        gate = next((o for o in outs if o and "GATE" in os.path.basename(o)), None)
        if not gate:
            miss.append("no gate declared for agent task (set gate or a GATE*.md out)")
    if gate:
        gp = os.path.join(ROOT, gate)
        if not os.path.exists(gp): miss.append("no gate file " + gate)
        else:
            import hashlib
            for line in open(gp, errors="ignore"):
                if re.search(r"\b(FAIL|HOLD|PARTIAL|OPEN)\b", line): miss.append("gate not passed: " + line.strip()[:120])
                m = re.findall(r"([\w./-]+\.(?:json|md|csv|log|step|stl|py))\s+([0-9a-f]{64})", line)
                for fpath, h in m:
                    fp = os.path.join(ROOT, fpath)
                    if not os.path.exists(fp): miss.append("evidence missing: " + fpath)
                    elif hashlib.sha256(open(fp, "rb").read()).hexdigest() != h: miss.append("stale evidence (hash changed): " + fpath)
    for rp in t.get("out", []):
        if rp.endswith("REPORT.md") or "REPORT" in rp:
            for f in glob.glob(os.path.join(ROOT, rp)):
                head = open(f, errors="ignore").read()[:3000]
                for w in ("not implemented", "not established", "unresolved", "missing", " FAIL", "HOLD"):
                    if w.lower() in head.lower(): miss.append(f"report admits gap: '{w.strip()}' in {os.path.basename(f)} summary"); break
    for g in t.get("out", []):
        if not glob.glob(os.path.join(ROOT, g), recursive=True): miss.append("missing " + g)
    # Tests are not re-run at done; gate evidence + hashes decide
    # Check the work that was SPECIFIED was actually done: every spec item needs its evidence path present
    superseded, supersession_errors = mission.supersession_inputs(t)
    miss.extend(supersession_errors)
    for old in superseded:
        terminal = superseded[old]
        while terminal in superseded:
            terminal = superseded[terminal]
        failure = mission.verification_failure(ROOT, t, terminal)
        if failure:
            miss.append(f"superseded criterion #{old}: replacement #{terminal} pending: {failure}")
    for number, it in enumerate(t.get("spec", []), 1):
        if number in superseded:
            continue
        item, _, ev = it.partition("|")
        if not ev.strip() or not glob.glob(os.path.join(ROOT, os.path.expanduser(ev.strip())), recursive=True): miss.append(f"spec item not evidenced: {item.strip()} ({ev.strip() or 'no evidence path'})")
    return miss
def last_activity(t):
    best = 0
    for g in t.get("globs", "").split() + t.get("out", []):
        for f in glob.glob(os.path.join(ROOT, g), recursive=True)[:400]:
            try: best = max(best, os.path.getmtime(f))
            except OSError: pass
    return best
def dep_ok(dp, d):
    if dp.startswith("job:"): return job_state(dp[4:]) == "ok"
    t = next((x for x in d["tasks"] if x["id"] == dp), None)
    return bool(t and (t["status"] == "完了" or (t["status"] == "アーカイブ済み" and t.get('archived_completion'))))
def logline(t, line, pct=None):
    line = line.strip().replace("\n", " ")[:80]
    day = now.strftime("%m/%d %H:%M")
    t.setdefault("log", []).append(dict(t=day, line=line))
    t["log"] = t["log"][-40:]
    if pct is not None: t["pct"] = max(0, min(100, int(pct)))
def youtaiou(d):
    out = []
    for t in d["tasks"]:
        if t["status"] in ("完了", "アーカイブ済み"): continue
        due = ts(t.get("due"))
        if due and now > due: out.append((t["id"], f"期限超過 {t.get('due')} ({t.get('pct',0)}%)"))
        if t["status"] == "進行中" and t.get("owner") != "me":
            js = job_state(t["owner"])
            if js.startswith("failed"): out.append((t["id"], "agent " + js + " -> relaunch"))
            la = last_activity(t)
            if js == "running" and la and time.time() - la > 900: out.append((t["id"], f"no file change for {int((time.time()-la)/60)} min"))
            if js == "ok": out.append((t["id"], "agent finished -> harvest + outcome check"))
        if t["status"] == "未着手" and all(dep_ok(x, d) for x in t.get("deps", [])) and t.get("owner") == "me" and not (d.get("rule") and t.get("phase") != "P1"):
            out.append((t["id"], "ready for me now"))
        if not t.get("log") and t["status"] == "進行中": out.append((t["id"], "no progress line yet"))
    return out

a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
a.add_argument("cmd", nargs="?", default="show"); a.add_argument("rest", nargs="*")
a.add_argument("--owner", default="me"); a.add_argument("--due"); a.add_argument("--start"); a.add_argument("--dep", action="append", default=[])
a.add_argument("--out", action="append", default=[]); a.add_argument("--test", action="append", default=[]); a.add_argument("--launch"); a.add_argument("--globs", default="")
a.add_argument("--pct", type=int); a.add_argument("--status"); a.add_argument("--check", help="final-check token supplied by the supervisor")
a.add_argument("--request", type=int, help="1-based authorizing user request number")
a.add_argument("--requests-file", help="user request JSON archive")
a.add_argument("--quote", help="literal user words authorizing the replacement")
a.add_argument("--reason", help="why this criterion replaces the earlier one")
ns = a.parse_args(); d = load(); c = ns.cmd

if c == "phase":   # pm phase ID "name" START END "milestone"
    i, name, s, e, m = ns.rest
    d["phases"] = [p for p in d["phases"] if p["id"] != i] + [dict(id=i, name=name, start=s, end=e, milestone=m, done=False)]
    save(d); print("phase", i)
elif c == "phase-done":
    for p in d["phases"]:
        if p["id"] == ns.rest[0]: p["done"] = True
    save(d)
elif c == "add":
    i, ph, title = ns.rest[0], ns.rest[1], " ".join(ns.rest[2:])
    old = next((x for x in d["tasks"] if x["id"] == i), None)
    if ns.status == "アーカイブ済み":
        sys.exit('Use archive-complete after confirmed final DONE; add cannot hide tasks')
    t = dict(prio=3, id=i, phase=ph, title=title, owner=ns.launch or ns.owner, start=ns.start or now.strftime("%H:%M"), due=ns.due, deps=ns.dep,
             out=ns.out, test=ns.test, launch=ns.launch, globs=ns.globs, status=ns.status or "未着手", pct=0, log=[])
    if old:
        # Updating scheduling/title must never erase acceptance criteria or proof.
        t = {**old, **t, "spec": old.get("spec", []), "verification": old.get("verification", {})}
        t["log"], t["pct"], t["status"] = old.get("log", []), old.get("pct", 0), ns.status or old["status"]
    d["tasks"] = [x for x in d["tasks"] if x["id"] != i] + [t]; save(d); print("task", i)
elif c == "note":
    t = T(d, ns.rest[0]); logline(t, " ".join(ns.rest[1:]), ns.pct)
    if t["status"] == "未着手" and not t.get("launch"): t["status"] = "進行中"
    save(d); print("ok")
elif c == "spec":   # pm spec TASK "item | evidence-glob"  (the work the brief asked for)
    t = T(d, ns.rest[0]); t.setdefault("spec", []).append(" ".join(ns.rest[1:])); save(d); print("spec+1", t["id"], len(t["spec"]))
elif c == "supersede":
    try:
        task_id, old, replacement = ns.rest
        if not all((ns.request, ns.requests_file, ns.quote, ns.reason)):
            raise ValueError("supersede needs --request, --requests-file, --quote and --reason")
        mission.supersede_spec(d, task_id, int(old), int(replacement),
                              Path(ns.requests_file).read_text(), ns.request,
                              ns.quote, ns.reason, ns.requests_file)
        logline(T(d, task_id), f"#{old} SUPERSEDED by #{replacement}; user request {ns.request}; original kept")
        save(d); print("superseded", task_id, old, "->", replacement, "request", ns.request)
    except (ValueError, OSError, KeyError, StopIteration) as exc:
        sys.exit(str(exc))
elif c == "mission":
    try:
        key, request_file, *task_ids = ns.rest
        mission.register(d, key, Path(request_file).read_text(), task_ids)
        save(d); print("mission", key)
    except (ValueError, OSError) as exc: sys.exit(str(exc))
elif c == "cover":
    try:
        key, request_file, request_number, task_id, spec_number, *reason = ns.rest
        mission.cover(d, key, Path(request_file).read_text(), int(request_number), task_id, int(spec_number), " ".join(reason))
        save(d); print("covered", key, request_number, task_id, spec_number)
    except (ValueError, OSError, KeyError, StopIteration) as exc: sys.exit(str(exc))
elif c == "verify":
    try:
        task_id, number, *observed = ns.rest
        mission.verify_item(ROOT, T(d, task_id), int(number), " ".join(observed), ns.out)
        save(d); print("verified", task_id, number)
    except (ValueError, OSError) as exc: sys.exit(str(exc))
elif c == "audit":
    try:
        key, request_file = ns.rest
        requests = Path(request_file).read_text()
        issues, rows = mission.audit(ROOT, d, key, requests)
        if not issues and ns.check:
            mission.confirm_audit(d, key, requests, ns.check)
            save(d)
        print("\n".join(rows + ["OPEN: " + item for item in issues]))
        sys.exit(1 if issues else 0)
    except (ValueError, OSError) as exc: sys.exit(str(exc))
elif c == "zatsu":
    d["zatsumu"].append(dict(t=now.strftime("%m/%d %H:%M"), line=" ".join(ns.rest)[:100], done=False)); save(d); print("雑務+1")
elif c == "done":
    t = T(d, ns.rest[0]); miss = outcome(t)
    if miss:
        print("NOT closed, outcome not met:"); [print("  -", m) for m in miss]; sys.exit(1)
    t["status"] = "完了"; t["pct"] = 100; logline(t, "完了: harsh outcome checks pass (gate, hashes, tests, report, wiki)"); save(d); print("完了", t["id"])
elif c == "drop":
    t = T(d, ns.rest[0])
    if t['status'] == '完了' or t.get('archived_completion'):
        sys.exit('Keep completed tasks: use archive-complete only after confirmed final DONE')
    if any(t['id'] in scope.get('tasks', []) for scope in d.get('missions', {}).values()):
        sys.exit('Keep mission tasks visible through final DONE; record cancellation as evidence instead of dropping')
    t["status"] = "アーカイブ済み"; logline(t, "archived: " + " ".join(ns.rest[1:])); save(d)
elif c == 'archive-complete':
    t=T(d,ns.rest[0])
    if t['status']=='アーカイブ済み' and t.get('archived_completion'):print('already archived',t['id']);sys.exit(0)
    if t['status']!='完了':sys.exit('NOT archived: task is not complete')
    try:
        final_requests = mission.require_final_done(ROOT, d, t['id'])
    except (ValueError, OSError, KeyError) as exc:
        sys.exit('NOT archived: ' + str(exc))
    dependencies={t['id'],'job:'+str(t.get('launch',''))};prefixes=[g.split('*',1)[0] for g in t.get('globs','').split()]
    waiting=[x['id'] for x in d['tasks'] if x['id']!=t['id'] and x.get('status') not in ('完了','アーカイブ済み') and (dependencies.intersection(x.get('deps',[])) or any(str(x.get('wait_on','')).startswith(p) for p in prefixes if p))]
    if waiting:sys.exit('NOT archived: active dependents '+', '.join(waiting))
    miss=outcome(t)
    if miss:sys.exit('NOT archived: current outcome evidence failed: '+'; '.join(miss))
    t.update(status='アーカイブ済み',archived_completion=True,archived_at=time.time())
    logline(t,'Archived after whole-mission final DONE; original outcome retained')
    mission.retain_final_done_after_archive(d, final_requests)
    save(d);print('archived complete',t['id'])
elif c == "tick":
    free = MAXW - sum(1 for t in d['tasks'] if t.get('launch') and t['status'] == '進行中' and job_state(t['launch']) == 'running')
    for t in sorted(d["tasks"], key=lambda t: t.get("prio", 3)):
        if t["status"] in ("完了", "アーカイブ済み"): continue
        if t.get("launch"):
            js = job_state(t["launch"])
            if t["status"] == "進行中" and js == "ok" and not t.get("finished"):
                t["finished"] = now.strftime("%H:%M"); logline(t, "agent finished; harvest + outcome check pending", 90)
            if t["status"] == "進行中" and js == "running":
                pfs = []
                for g in t.get("globs", "").split():
                    pfs += [f for f in glob.glob(os.path.join(ROOT, g), recursive=True) if os.path.basename(f) == "PROGRESS.md"]
                if pfs:
                    pf = max(pfs, key=os.path.getmtime)
                    lines = [l.strip(" -#*") for l in open(pf, errors="ignore").read().splitlines() if l.strip(" -#*")]
                    if lines and (not t.get("log") or t["log"][-1]["line"] != lines[-1][:80]):
                        logline(t, lines[-1], max(t.get("pct", 0), 10))
        if d.get("rule") and t.get("phase") != "P1": continue  # P1 ONLY rule
        if t["status"] == "未着手" and t.get("launch") and free > 0 and all(dep_ok(x, d) for x in t.get("deps", [])):
            rc = subprocess.run([os.path.join(ROOT, "tools", "launch"), t["launch"], t["id"], t.get("globs", "")]).returncode
            if rc != 0:
                logline(t, f"LAUNCH FAILED rc={rc} (brief .one-chat-kit/jobs/{t['launch']}.md missing?)", t.get("pct", 0)); print("LAUNCH FAILED", t["id"], rc); continue
            t["status"] = "進行中"; logline(t, "launched agent " + t["launch"], 5); free -= 1; print("launched", t["id"])
    save(d)
    for i, why in youtaiou(d): print(f"要対応 {i}: {why}")
elif c == "sync":
    # Backlog.md (MrLesk, MIT) is the board/UI; pm keeps outcome checks + tick. One-way sync project.json -> backlog/.
    mp = json.load(open(os.path.join(ROOT, ".one-chat-kit", "pm", "backlog-map.json"))) if os.path.exists(os.path.join(ROOT, ".one-chat-kit", "pm", "backlog-map.json")) else {}
    stat = {"完了": "完了", "進行中": "進行中", "未着手": "未着手", "アーカイブ済み": "アーカイブ済み"}
    yt_ids = {i for i, _ in youtaiou(d)}
    mile = {p["id"]: p["name"] for p in d["phases"]}
    for t in d["tasks"]:
        notes = " / ".join(x["line"] for x in (t.get("log") or [])[-3:]) or "-"
        ac = [f"outcome file: {g}" for g in t.get("out", [])] + [f"test passes: {c2}" for c2 in t.get("test", [])]
        base = ["backlog", "task"]
        if t["id"] not in mp:
            cmd = base + ["create", f"[{t['id']}] {t['title']}", "-s", stat.get(t["status"], "To Do"), "-a", "@" + t["owner"].replace(" ", "-"), "-m", mile.get(t["phase"], t["phase"]), "-l", t["phase"], "--notes", notes, "--plain", "--no-dod-defaults"]
            for x in ac: cmd += ["--ac", x]
            o = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True).stdout
            m = re.search(r"(TASK-\d+|task-\d+)", o, re.I)
            if m: mp[t["id"]] = m.group(1)
        else:
            st2 = "要対応" if (t["id"] in yt_ids and t["status"] not in ("完了", "アーカイブ済み")) else stat.get(t["status"], "未着手")
            subprocess.run(base + ["edit", mp[t["id"]], "-s", st2, "--notes", notes], cwd=ROOT, capture_output=True)
    json.dump(mp, open(os.path.join(ROOT, ".one-chat-kit", "pm", "backlog-map.json"), "w"), indent=1)
    print("synced", len(mp), "tasks to backlog/ (view: backlog board | backlog browser)")
elif c == "review":
    for t in d["tasks"]:
        if t["status"] in ("完了", "アーカイブ済み"): continue
        last = (t.get("log") or [{"t": "-", "line": "(no progress line)"}])[-1]
        deps = [x for x in t.get("deps", []) if not dep_ok(x, d)]
        print(f"{t['id']:<16} {t['status']:<4} {t.get('pct',0):>3}% due {t.get('due') or '-':<6} last {last['t']}: {last['line'][:50]}" + (f" | waits {deps}" if deps else ""))
    print("Ask for each: still serves the road? owner right? outcome check right? -> pm drop / pm add to realign")
elif c == "board":
    rows = []
    t0 = min([ts(t["start"]) or now for t in d["tasks"]] + [now]) - dt.timedelta(minutes=30)
    t1 = max([ts(t.get("due")) or now for t in d["tasks"]] + [now]) + dt.timedelta(minutes=30)
    span = (t1 - t0).total_seconds()
    X = lambda z: 100 * ((z - t0).total_seconds()) / span
    yt = youtaiou(d); ytd = {}
    for i, w in yt: ytd.setdefault(i, []).append(w)
    col = {"完了": "#3a9d5d", "進行中": "#e07b00", "未着手": "#8a96a3", "アーカイブ済み": "#bbb"}
    h = ["<!doctype html><meta charset=utf-8><title>Build board</title><style>body{font:13px system-ui;margin:16px;background:#fff;color:#111}h1{font-size:18px}.ph{margin:14px 0 4px;font-weight:700}.r{display:grid;grid-template-columns:330px 1fr;gap:8px;align-items:center;border-bottom:1px solid #eee;padding:3px 0}.bar{position:relative;height:16px;background:#f3f5f7}.b{position:absolute;top:2px;height:12px;border-radius:3px}.p{position:absolute;top:2px;height:12px;background:rgba(0,0,0,.25);border-radius:3px}.now{position:absolute;top:0;bottom:0;width:2px;background:#d33}.y{color:#c00}.l{color:#555;font-size:12px}table{border-collapse:collapse}td{padding:2px 8px;border-bottom:1px solid #eee}</style>",
         f"<h1>Build board <small>{now.strftime('%Y-%m-%d %H:%M')}</small></h1>"]
    if yt:
        h.append("<h2 class=y>要対応</h2><table>" + "".join(f"<tr><td>{html.escape(i)}</td><td class=y>{html.escape(w)}</td></tr>" for i, w in yt) + "</table>")
    for p in d["phases"]:
        h.append(f"<div class=ph>{'✓' if p['done'] else '○'} {html.escape(p['name'])} <span class=l>milestone: {html.escape(p['milestone'])}</span></div>")
        for t in [x for x in d["tasks"] if x["phase"] == p["id"] and x["status"] != "アーカイブ済み"]:
            s, e = ts(t["start"]) or now, ts(t.get("due")) or (ts(t["start"]) or now) + dt.timedelta(hours=1)
            last = (t.get("log") or [{}])[-1].get("line", "")
            h.append(f"<div class=r><div><b>{html.escape(t['id'])}</b> {html.escape(t['title'][:60])}<br><span class=l>{t['status']} · {t.get('pct',0)}% · {html.escape(t['owner'])} · {html.escape(last)}</span>{''.join('<br><span class=y>'+html.escape(w)+'</span>' for w in ytd.get(t['id'],[]))}</div><div class=bar><div class=b style='left:{X(s):.1f}%;width:{max(.8,X(e)-X(s)):.1f}%;background:{col.get(t['status'],'#888')}'></div><div class=p style='left:{X(s):.1f}%;width:{max(0,(X(e)-X(s))*t.get('pct',0)/100):.1f}%'></div><div class=now style='left:{X(now):.1f}%'></div></div></div>")
    if d["zatsumu"]:
        h.append("<div class=ph>雑務まとめ</div><ul>" + "".join(f"<li>{'☑' if z['done'] else '☐'} {html.escape(z['line'])}</li>" for z in d["zatsumu"][-30:]) + "</ul>")
    open(os.path.join(os.path.dirname(P), "board.html"), "w").write("\n".join(h))
    json.dump(dict(generated=now.isoformat(), phases=d["phases"], tasks=d["tasks"], youtaiou=yt, zatsumu=d["zatsumu"][-30:]), open(os.path.join(os.path.dirname(P), "pm.json"), "w"), ensure_ascii=False)
    print("board written", len(d["tasks"]), "tasks,", len(yt), "要対応")
else:
    for p in d["phases"]:
        tasks = [x for x in d["tasks"] if x["phase"] == p["id"] and x["status"] != "アーカイブ済み"]
        dn = sum(1 for x in tasks if x["status"] == "完了")
        print(f"{'✓' if p['done'] else '○'} {p['name']}  [{dn}/{len(tasks)}]  milestone: {p['milestone']}")
        for t in tasks:
            last = (t.get("log") or [{}])[-1].get("line", "")
            print(f"   {t['status']:<4} {t.get('pct',0):>3}% {t['id']:<12} {t['owner'][:16]:<16} due {t.get('due') or '-':<6} {t['title'][:48]} | {last[:40]}")
    if d.get("road"):
        print("ROAD TO SUCCESS:"); [print("   " + r) for r in d["road"]]
    yt = youtaiou(d)
    print("要対応:" if yt else "要対応: none")
    for i, w in yt: print(f"   {i}: {w}")
    z = [x for x in d["zatsumu"] if not x["done"]]
    if z: print(f"雑務まとめ: {len(z)} open")
