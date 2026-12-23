"""A sourced session wiki page and versioned, session-bound full-read receipts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import fcntl
import inspect
import threading
import time
import shutil
from functools import wraps
from pathlib import Path

PART_CHARS = 6000
# The briefing covers the original mission and the newest instructions only, each clipped; a 222-request
# chat built a 2 MB research input and re-keyed the page on every message.
BRIEF_REQUESTS, BRIEF_REQUEST_CHARS, BRIEF_CHARS = 20, 1500, 16000
PROJECT_BEGIN = "<!-- BEGIN REGISTERED PROJECT CONTEXT -->"
PROJECT_END = "<!-- END REGISTERED PROJECT CONTEXT -->"


AGENT_MESSAGE = re.compile(r"(?:Another Claude session sent a message:\s*|\(mid-turn\)\s*)?"
                           r"<(?:cross-session-message|agent-message|task-notification)\b")


def authored_supplement(text):
    return re.sub(re.escape(PROJECT_BEGIN) + r"[\s\S]*?" + re.escape(PROJECT_END), "", text).strip()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(name)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)


def write_text(path, text):
    fd, name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def candidate_text(rows, context):
    lines = ["# Candidate practices for the officer to assess", "",
             "Research material, not automatically applicable instructions for this session.", ""]
    if context:
        lines += ["## Background context — verify relevance before adopting", "",
                  "Historical examples do not establish this session's project or current scope.", "", context, ""]
    for row in rows:
        lines += [f"### {row['page']}", f"Source: `wiki:{row['page']}#{row.get('id', '')}`", "", row.get("text", ""), ""]
    if not rows:
        lines += ["No established practices were found. The officer must research applicable sources; do not invent standards."]
    return "\n".join(lines) + "\n"


def migrate_legacy_sessions(agent_dir, wiki_root=None):
    """Move generated session state outside learned facts, retaining old path links.

    Directory rename preserves receipts and in-flight file handles. The compatibility
    link lets an older watcher finish without recreating a second capped copy.
    Conflicting preexisting files are retained and reported, never overwritten.
    """
    wiki = Path(wiki_root) if wiki_root is not None else Path(agent_dir) / "wiki"
    target = wiki.parent / (wiki.name + "-handovers")
    wiki.parent.mkdir(parents=True, exist_ok=True)
    with (wiki.parent / ("." + wiki.name + "-handover-migration.lock")).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        legacy = wiki / "sessions"
        if legacy.is_symlink():
            if legacy.resolve() != target.resolve():
                raise OSError(f"Unexpected handover destination: {legacy}")
            return target
        if legacy.exists():
            if not target.exists():
                legacy.rename(target)
            else:
                for source in sorted(legacy.rglob("*")):
                    dest = target / source.relative_to(legacy)
                    if source.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                    elif dest.exists():
                        if source.read_bytes() != dest.read_bytes():
                            raise OSError(f"Conflicting handover preserved at {source} and {dest}")
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, dest)
                shutil.rmtree(legacy)
            legacy.symlink_to(os.path.relpath(target, wiki), target_is_directory=True)
    return target


def paths(agent_dir, host, session):
    folder = migrate_legacy_sessions(agent_dir) / f"{host}-{session}"
    return folder / "practices.md", folder / "sources.json", folder / "read.json"


def practice_requests(requests):
    """Keep heartbeat scope changes, not repeated wakes with only a new clock.

    The full request archive remains untouched. Retain the first original text
    for each consecutive version of an automation, including a later rollback.
    Unknown/malformed envelopes and ordinary user messages are never filtered.
    """
    result, latest = [], {}
    for request in requests:
        text = request.strip()
        # Subagent hand-backs and cross-session messages (the officer's own replies
        # included) are archived like user turns, but they are not scope. Counting
        # them made every officer message revoke the page it had just reviewed.
        if AGENT_MESSAGE.match(text):
            continue
        automation = re.fullmatch(
            r"<heartbeat>\s*<automation_id>([^<>]+)</automation_id>\s*"
            r"<current_time_iso>\d{4}-\d\d-\d\dT[^<>]+</current_time_iso>\s*"
            r"<instructions>([\s\S]*)</instructions>\s*</heartbeat>", text)
        if automation:
            identity, instructions = automation.groups()
            if latest.get(identity) == instructions:
                continue
            latest[identity] = instructions
        result.append(request)
    return result


# Routine replies, relays and tool/command echoes in user-role records are not new work.
ACK = re.compile(r"(?i)(?:ok(?:ay)?|yes|yep|yeah|y|sure|thanks?|thank you|ty|go|go ahead|go on|continue|proceed|"
                 r"carry on|keep going|sounds good|great|nice|good|cool|lgtm|done|はい|うん|了解(?:です)?|りょうかい|"
                 r"お願いします|おねがいします|ありがとう(?:ございます)?|続けて(?:ください)?|進めて(?:ください)?|どうぞ|👍)"
                 r"[\s.,!?。、！？…~〜]*")
RELAY = re.compile(r"\[(?:nudge|watch-officer)\]|<pasted_content\b[^>]*>\s*Message from session\b"
                   r"|<(?:system-reminder|command-name|command-message|local-command-stdout|local-command-caveat|bash-stdout|bash-stderr)\b"
                   r"|\[Request interrupted")


def instruction_requests(requests, slug=""):
    """the user's own asks and corrections: the only user-role records that change what the briefing covers."""
    result = []
    for request in practice_requests(requests):
        text = re.sub(r"^\s*\(mid-turn\)\s*", "", request).strip()
        if not text or ACK.fullmatch(text) or RELAY.match(text) or (slug and text.startswith(f"[{slug}]")):
            continue
        result.append(text)
    return result


def briefing_requests(requests, slug=""):
    """The original mission plus the newest instructions, each clipped and the whole bounded."""
    asks = [r if len(r) <= BRIEF_REQUEST_CHARS else r[:BRIEF_REQUEST_CHARS] + " …"
            for r in instruction_requests(requests, slug)]
    if not asks:
        return []
    kept, used = [], len(asks[0])
    for ask in reversed(asks[1:][-(BRIEF_REQUESTS - 1):]):
        if used + len(ask) > BRIEF_CHARS:
            break
        kept.append(ask)
        used += len(ask)
    return [asks[0]] + kept[::-1]


def session_lock(fn):
    signature = inspect.signature(fn)
    @wraps(fn)
    def locked(agent_dir, *args, **kwargs):
        bound = signature.bind(agent_dir, *args, **kwargs)
        host, session = bound.arguments["host"], bound.arguments["session"]
        folder = paths(agent_dir, host, session)[0].parent
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / ".handover.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return fn(agent_dir, *args, **kwargs)
    return locked


@session_lock
def prepare(agent_dir, slug, host, session, requests, context, spec, common_pages=(), project_context=None):
    """Assemble active source facts without clipping them; keep authored session notes separate.

    This is the existing wiki lookup, applied to the full request rather than the
    last conversational fragment. The officer reviews coverage and adds missing
    practices in supplement.md, which survives regeneration and watcher restart.
    """
    from expertlib.wiki import Wiki
    requests = briefing_requests(requests, slug)
    page, manifest, receipt = paths(agent_dir, host, session)
    page.parent.mkdir(parents=True, exist_ok=True)
    supplement = page.parent / "supplement.md"
    if not supplement.exists():
        supplement.write_text("## Session-specific practice notes\n\n"
                              "The officer adds missing practices and source references here; "
                              "assumptions must be labelled, never presented as established practice.\n")
    wiki = Wiki(Path(agent_dir), slug, spec=spec)
    facts = wiki.all_facts()
    lookup_key = digest(json.dumps([8, requests, context, facts, list(common_pages)], sort_keys=True, ensure_ascii=False))
    try:
        previous = json.loads(manifest.read_text())
    except (OSError, ValueError):
        previous = {}
    supplement_text = supplement.read_text()
    original_supplement_digest = digest(supplement_text)
    project_key = (project_context or {}).get("fingerprint", "")
    # The page and its ready/read state follow WHICH projects matched, not the matched files' contents:
    # project notes change all day, and each edit would flip the page back to "not prepared" so the chat could
    # never finish reading it. A different project still re-keys it.
    # Candidates are matched from the newest instructions' keywords, so every message reshuffles them. Only a project never seen before re-keys the page; drops and reshuffles do not, and
    # the candidate list itself stays out of the required-read page (it is in project-context.json).
    seen_projects = sorted(set(previous.get("project_ids") or []) | {str(m.get("id")) for m in (project_context or {}).get("matches") or []})
    project_scope = digest(json.dumps(seen_projects)) if project_context is not None else ""
    if project_context is not None:
        authored = authored_supplement(supplement_text)
        managed = (PROJECT_BEGIN + "\n## Planned activities — registered project context to review\n"
                   "Registered project candidates (workfiles, personas, docs matched from the request) are in "
                   "project-context.json and candidate-sources.md next to this page; they are not adopted instructions. "
                   "Review them against the current workstream and record the adopted workfile, persona, machine/network "
                   "and account route in your authored activities. Missing or contradicted routes are unknown; local "
                   "failures do not prove project access is blocked.\n" + PROJECT_END)
        supplement_text = authored + "\n\n" + managed + "\n"
        write_text(supplement, supplement_text)
        project_file = page.parent / "project-context.json"
        try:
            saved_project = json.loads(project_file.read_text())
        except (OSError, ValueError):
            saved_project = {}
        if saved_project.get("fingerprint") != project_key:
            write_json(project_file, project_context)
    authored = authored_supplement(supplement_text)
    lookup_key = digest(lookup_key + project_key)
    if previous.get("lookup") == lookup_key and previous.get("supplement") == digest(supplement_text) and page.exists():
        return page, digest(page.read_text()), receipt

    work_requests = [request for request in requests if not request.lstrip().startswith(
        ("<skill>", f"[${slug}]", f"/${slug}", f"${slug}"))]
    # Caller-facing preparation is strictly local. Semantic/project research runs
    # in the watcher's background worker, never while a reader waits on this lock.
    cited = set(re.findall(r"wiki:([\w-]+)#([\w.-]+)", supplement_text))
    rows = [f for f in facts if (f["page"], f.get("id")) in cited or f["page"] in common_pages]
    # Search candidates are research, not yet adopted practices. New unrelated
    # matches must not repeatedly invalidate a fully reviewed/read handover.
    # Common pages populate the officer's research candidates, not the adopted
    # session contract. Otherwise a lesson from an unrelated session revokes all
    # readers of that page and starts another prepare/read/reminder cycle.
    # Track the content and scope of explicitly adopted facts; provenance-only
    # metadata updates do not change what the main session needs to read.
    sources = sorted(
        [{key: f.get(key, "") for key in ("page", "id", "text", "project")}
         for f in facts if (f["page"], f.get("id")) in cited],
        key=lambda fact: (fact["page"], fact["id"]))
    source_key = digest(json.dumps([requests, context, sources, list(common_pages), project_scope], sort_keys=True, ensure_ascii=False))
    lines = ["# Required practices for this session", "",
             f"Source revision: {source_key}", "",
             "Read this entire page before implementation. Current explicit user instructions take precedence.",
             "For every planned activity, identify its applicable practice and source. Ask the officer to fill "
             "coverage gaps before proceeding; a delivered link or an unread page is not preparation.",
             "", "## Work this handover covers", ""]
    lines += [f"{index}. {request[:700]}" + (" … (see full request archive)" if len(request) > 700 else "")
              for index, request in enumerate(work_requests, 1)]
    research_key = digest(lookup_key + supplement_text)
    research_input = {"key": research_key, "requests": work_requests, "context": context,
                      "common_pages": list(common_pages), "cited": sorted(cited)}
    write_json(page.parent / "research-input.json", research_input)
    # Existing candidate research is still advisory. Replace it only when its
    # input changed; the required page/receipt never depends on query latency.
    write_text(page.parent / "candidate-sources.md", candidate_text(rows, context)
               + "\nFurther semantic research is queued in the background.\n")
    formatted = bool(re.search(r"(?im)^#{1,4} .*?(activit|活動)", authored)
                 and re.search(r"wiki:[\w-]+#|entry:\d+|https?://|[\w./-]+\.(?:md|py|yaml)", authored))
    reviewed_sources = previous.get("reviewed_sources")
    authored_changed = (previous.get("authored") != digest(authored) if "authored" in previous
                        else previous.get("supplement") != original_supplement_digest)
    if formatted and (not previous or authored_changed):
        reviewed_sources = source_key
    ready = formatted and reviewed_sources == source_key
    if not ready:
        lines += ["", "## Coverage is not prepared yet", "",
                  "The officer must turn candidate-sources.md and further research into an activity-to-practice-to-source "
                  "handover in supplement.md. After changed requests/context/sources, update that supplement with "
                  "the new practices or a recorded review explaining why its practices still apply. "
                  "Do not start implementation or acknowledge this unreviewed page as read."]
    lines += ["", supplement_text, "", "## Before you build", "",
              "- Map each planned activity to the practices above; have the officer supply missing relevant sources.",
              "- Preserve the original request and accepted behavior on the scoped PM checklist.",
              "- Record assumptions and use the agreed verification methods; distinguish simulated and live results.",
              "- If the scope or this page changes, read the new version before doing the changed work."]
    text = "\n".join(lines) + "\n"
    temp = page.with_suffix(".tmp")
    temp.write_text(text)
    temp.replace(page)
    write_json(manifest, {"lookup": lookup_key, "research": research_key, "sources": source_key, "reviewed_sources": reviewed_sources,
                          "supplement": digest(supplement_text),
                          "authored": digest(authored), "project_context": project_key, "project_ids": seen_projects,
                          "host": host, "session": session, "source_count": len(rows), "ready": ready})
    return page, digest(text), receipt


@session_lock
def publish_candidates(agent_dir, host, session, request, rows):
    page, manifest, _ = paths(agent_dir, host, session)
    if json.loads(manifest.read_text()).get("research") != request["key"]:
        return False  # a slow old lookup cannot overwrite a newer request
    write_text(page.parent / "candidate-sources.md", candidate_text(rows, request["context"]))
    # The same reviewed-key lookup supplies learned context for inspection, while
    # remaining advisory: discovery alone never adopts a rule or revokes a read.
    project_file = page.parent / "project-context.json"
    if project_file.exists():
        project = json.loads(project_file.read_text())
        project["wiki_candidates"] = [{k: row.get(k, "") for k in ("page", "id", "text", "project")}
                                      for row in rows]
        write_json(project_file, project)
    write_json(page.parent / "research-result.json", {"key": request["key"]})
    return True


def research_candidates(agent_dir, slug, host, session, spec):
    from expertlib.wiki import Wiki
    folder = paths(agent_dir, host, session)[0].parent
    request = json.loads((folder / "research-input.json").read_text())
    wiki = Wiki(Path(agent_dir), slug, spec=spec)
    facts = wiki.all_facts()
    project = wiki.resolve_project("\n".join(request["requests"]))
    query = "\n".join(request["requests"]) + "\n" + request["context"]
    hits = wiki.lookup(query, project=project["name"] if project else None, limit=50) if facts and query.strip() else []
    floor = max(0.2, hits[0]["score"] * 0.4) if hits else 0.2
    selected = {(h["page"], h["id"]) for h in hits if h["score"] >= floor
                and h["scope"] in ("共通", "this project", "parent project")}
    if (folder / "project-context.json").exists() and facts:
        # A long multi-stage request can bury context-maintenance lessons under
        # older task vocabulary. Retrieve this preparation activity separately.
        context_hits = wiki.lookup("project context workfile machine network account route correction",
                                   project=project["name"] if project else None, limit=8)
        selected.update((hit["page"], hit["id"]) for hit in context_hits
                        if hit["score"] >= 0.25 and hit["scope"] in ("共通", "this project", "parent project"))
    selected.update(map(tuple, request["cited"]))
    rows = [f for f in facts if (f["page"], f.get("id")) in selected or f["page"] in request["common_pages"]]
    return publish_candidates(agent_dir, host, session, request, rows)


class CandidateResearch:
    """One in-flight lookup per session; newer input coalesces on the next poll.

    No executor shared with another session and no unbounded job queue. Failure
    retries later; cached required practices remain readable during research.
    """
    def __init__(self, agent_dir, slug, host, session, spec, log):
        self.args = (agent_dir, slug, host, session, spec)
        self.folder = paths(agent_dir, host, session)[0].parent
        self.log, self.thread, self.retry_at = log, None, 0

    def poll(self):
        if self.thread and self.thread.is_alive() or time.monotonic() < self.retry_at:
            return
        try:
            request = json.loads((self.folder / "research-input.json").read_text())
            result = json.loads((self.folder / "research-result.json").read_text()) if (self.folder / "research-result.json").exists() else {}
            if result.get("key") == request["key"]:
                return
        except (OSError, ValueError):
            return
        def work():
            try:
                research_candidates(*self.args)
            except Exception as exc:
                self.log(f"candidate research deferred: {exc}")
                self.retry_at = time.monotonic() + 30
        self.thread = threading.Thread(target=work, daemon=True, name="handover-research")
        self.thread.start()


def parts(text):
    return [text[i:i + PART_CHARS] for i in range(0, len(text), PART_CHARS)] or [""]


def is_read(page, receipt):
    try:
        text = page.read_text()
        if not json.loads((page.parent / "sources.json").read_text()).get("ready"):
            return False
        record = json.loads(receipt.read_text())
        return record.get("version") == digest(text) and set(record.get("parts", [])) == set(range(1, len(parts(text)) + 1))
    except (OSError, ValueError, TypeError):
        return False


@session_lock
def read_part(agent_dir, host, session, number=1, emit=print):
    env_id = os.environ.get("CODEX_THREAD_ID" if host == "codex" else "CLAUDE_CODE_SESSION_ID")
    if env_id != session:
        raise ValueError("The main session must read its own handover; the officer cannot acknowledge it for you")
    page, _, receipt = paths(agent_dir, host, session)
    text = page.read_text()
    if not json.loads((page.parent / "sources.json").read_text()).get("ready"):
        raise ValueError(f"Handover coverage is not prepared: ask the officer to populate {page.parent / 'supplement.md'} before implementation")
    chunks = parts(text)
    if number < 1 or number > len(chunks):
        raise ValueError(f"part must be between 1 and {len(chunks)}")
    version = digest(text)
    emit(f"# Handover {page} — part {number}/{len(chunks)} — version {version}\n{chunks[number - 1]}")
    if emit is print:
        sys.stdout.flush()
    try:
        record = json.loads(receipt.read_text())
    except (OSError, ValueError):
        record = {}
    if record.get("version") != version:
        record = {"version": version, "parts": []}
    record["parts"] = sorted(set(record["parts"] + [number]))
    write_json(receipt, record)
    remaining = sorted(set(range(1, len(chunks) + 1)) - set(record["parts"]))
    emit("READ COMPLETE: map the practices to your planned work and continue." if not remaining else
         f"READ INCOMPLETE: run watcher.py handover <slug> --part {remaining[0]}; unread parts: {remaining}")
    return not remaining
