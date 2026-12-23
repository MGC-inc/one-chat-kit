"""Experts (担当AI): named, reusable personas, one folder each. Every command of expert.py is here."""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import inherit, meta_agents, settings, yamlite as yaml
from .agentpaths import (AGENTS_DIR, BROKEN as LINK_BROKEN, LINKS_FILE, OK as LINK_OK, WARN as LINK_WARN, AgentLinkError, check_links,
                         iter_agent_dirs, link_agent, load_links, load_roots, resolve_agent_dir, unlink_agent)
from .babies import (BROKEN as BABY_BROKEN, OK as BABY_OK, WARN as BABY_WARN, BabyError, check_babies, eject as eject_agent,
                     forget as forget_baby, load_registry as load_baby_registry, push_update as push_baby_update, rehome_token)
from .catalog import CATALOG_FILE, AgentCatalogError, install_agent, load_catalog, refresh_catalog
from .chat import command_chat
from .router import (MODE_CANDIDATES, _read_json_state, _write_json_state, explain_failure, iso_now, json_print, now_utc, parse_iso,
                     run_with_router)

ROOT = settings.EXPERTS
STATE_DIR = settings.EXPERT_DATA
AGENT_PROTOCOL_DIR = settings.PROTOCOL
AGENT_TASKS_DIR = AGENT_PROTOCOL_DIR / "tasks"
AGENT_RUNS_DB = STATE_DIR / "runs.db"
AGENT_RUN_LOG_DIR = STATE_DIR / "runs"
AGENT_LINKS_STATE = STATE_DIR / "links.json"
AGENT_BABIES_STATE = STATE_DIR / "babies.json"
EXPERT_CLI = settings.EXPERTS / "expert.py"
DEFAULT_CWD = Path.cwd()


def ensure_dirs() -> None:
    settings.DATA.mkdir(parents=True, exist_ok=True, mode=0o700)   # what you asked and what came back is yours
    for path in (STATE_DIR, AGENT_RUN_LOG_DIR, AGENTS_DIR):
        path.mkdir(parents=True, exist_ok=True)


def command_wikis(args: argparse.Namespace) -> int:
    from .wiki import list_wikis
    dirs = [(slug, path) for slug, path in iter_agent_dirs(AGENTS_DIR)] + [(slug, Path(row["path"])) for slug, row in load_links().items()
                                                                      if isinstance(row, dict) and row.get("path")]
    return list_wikis(dirs, load_agent_manifest)


def command_wiki(args: argparse.Namespace) -> int:
    from .wiki import run_command
    return run_command(args, agent_dir=agent_dir, load_manifest=load_agent_manifest)


def command_ref(args: argparse.Namespace) -> int:
    from .ref import run_command
    return run_command(args, agent_dir=agent_dir, load_manifest=load_agent_manifest)


SLUG_RE = re.compile(r"[^a-z0-9]+")


URL_RE = re.compile(r"https?://[^\s<>()\[\]'\"]+")


REQUIRED_MANIFEST_KEYS = (
    "slug", "name", "version", "status", "purpose",
    "default_mode", "sources", "created_by", "created_at",
)


AGENT_SECTION_HEADERS = (
    "Identity & scope", "Authoritative sources", "Operating procedure",
    "Rules & constraints", "Output contract", "Examples", "Self-check",
)


PLACEHOLDER_TOKENS = (
    "<Name>", "<name>", "<url>", "<rule>", "<file>", "<section>", "<slug>",
    "<the single job", "AGENT_TEMPLATE", "Delete this comment block",
)


# Generic tasks/commands every agent supports out of the box. An agent's agent.yaml
# `tasks:` map overrides these per-task (mode/prefer/entry). Nothing here is domain-specific.
DEFAULT_TASKS: Dict[str, Dict[str, Any]] = {
    "edit": {"mode": "proper", "prefer": None},
    "shorten": {"mode": "proper", "prefer": None},
    "research": {"mode": "deep", "web": True},
}


FENCE_RE = re.compile(r"```[^\n]*\n(.*?)\n```", re.DOTALL)


def slugify(text: str, *, max_words: int = 6) -> str:
    words = [w for w in SLUG_RE.sub("-", text.strip().lower()).strip("-").split("-") if w]
    return "-".join(words[:max_words]) or "agent-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]   # a Japanese name has no letters to keep


def extract_urls(text: str) -> List[str]:
    seen: List[str] = []
    for match in URL_RE.findall(text or ""):
        url = match.rstrip(".,);]}")
        if url not in seen:
            seen.append(url)
    return seen


def agent_dir(slug: str) -> Path:
    """people/<slug>, unless the agent is linked to a folder outside this repo.

    Every path an agent surface touches goes through here, so an agent living in its own
    GitHub project behaves exactly like one that lives in people/. See agentpaths.py.

    AGENTS_DIR is passed explicitly rather than defaulted: tests repoint cli.AGENTS_DIR at a
    tmp dir, and that must keep both the lookup AND the link registry out of the real repo.
    """
    return resolve_agent_dir(slug, AGENTS_DIR)


def agent_manifest_path(slug: str) -> Path:
    return agent_dir(slug) / "agent.yaml"


# Baseline ignores every agent repo inherits. Written to .git/info/exclude rather than a tracked
# .gitignore so it never shows up as a file the agent thinks it should edit; agent-specific rules
# belong in the agent's own .gitignore.
_AGENT_REPO_EXCLUDE = """\
# Baseline hygiene for a standalone agent repo (see experts/_protocol/bin/agent_git.sh).
# Untracked file — put rules worth sharing in the agent's own .gitignore instead.
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
.mypy_cache/
.venv/
venv/
.DS_Store
*.swp
logs/
runs/
artifacts/
node_modules/
dist/
build/
.cache/
.env
.env.*
!.env.example
"""


def ensure_agent_repo(slug: str) -> bool:
    """Give an agent folder its own git repo.

    Every agent is a standalone repo and the kit ignores `experts/people/*/`. That is what
    keeps several agents committing at once from sharing one index.

    Returns True if a repo was created, False if one already existed. Never raises: a missing or
    broken git must not stop an agent from being scaffolded.
    """
    dest = agent_dir(slug)
    if not dest.is_dir() or (dest / ".git").exists():
        return False
    try:
        subprocess.run(["git", "-C", str(dest), "init", "-q", "-b", "main"],
                       check=True, capture_output=True)
        (dest / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (dest / ".git" / "info" / "exclude").write_text(_AGENT_REPO_EXCLUDE, encoding="utf-8")
        return True
    except Exception:
        return False


def load_agent_manifest(slug: str) -> Dict[str, Any]:
    path = agent_manifest_path(slug)
    if not path.exists():
        raise SystemExit(f"agent not found: {slug} (no {path})")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"agent manifest is not a mapping: {path}")
    return data


def save_agent_manifest(slug: str, manifest: Dict[str, Any]) -> None:
    agent_manifest_path(slug).write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def resolve_agent(slug: str) -> "inherit.Resolved":
    """The agent as load/run/show/validate/list see it: itself plus everything it `extends`.

    Edit commands keep working on the agent's own files (agent_dir); only the read side resolves."""
    try:
        return inherit.resolve(slug, load_agent_manifest, agent_dir)
    except inherit.InheritError as exc:
        raise SystemExit(f"agent {slug}: {exc}")


def iter_agent_slugs() -> List[str]:
    """Every agent slug — in people/, and every agent linked in from outside this repo.

    A parent agent may hold sub-agents inside its own folder, so
    <parent>/<child>/agent.yaml is addressable as "<parent>/<child>" wherever the parent
    lives. Nesting stops at two levels on purpose. Flat agents are unaffected — their slug
    simply contains no "/". Children are listed directly after their parent.
    """
    return [slug for slug, _ in iter_agent_dirs(AGENTS_DIR)]


def read_build_protocol() -> str:
    parts: List[str] = []
    for name in ("BUILD_PROTOCOL.md", "AGENT_TEMPLATE.md", "VALIDATOR.md"):
        path = AGENT_PROTOCOL_DIR / name
        if path.exists():
            parts.append(f"===== {name} =====\n\n{path.read_text(encoding='utf-8').strip()}")
    return "\n\n\n".join(parts)


def scaffold_agent(slug: str, intake: str, *, mode: str, urls: List[str]) -> Path:
    dest = agent_dir(slug)
    if dest.exists():
        raise SystemExit(
            f"agent already exists: {slug} ({dest}). Edit it in place or pass a different --slug."
        )
    (dest / "references").mkdir(parents=True, exist_ok=True)
    (dest / "references" / ".gitkeep").write_text("", encoding="utf-8")
    manifest = {
        "slug": slug,
        "name": slug.replace("-", " ").title(),
        "version": 1,
        "status": "draft",
        "purpose": "",
        "default_mode": mode,
        "tools": None,
        "intake_prompt": intake.strip(),
        "sources": [{"url": url, "captured": None} for url in urls],
        "created_by": "claude",
        "created_at": now_utc().date().isoformat(),
    }
    save_agent_manifest(slug, manifest)
    template = AGENT_PROTOCOL_DIR / "AGENT_TEMPLATE.md"
    body = template.read_text(encoding="utf-8") if template.exists() else f"# {manifest['name']}\n"
    (dest / "AGENT.md").write_text(body, encoding="utf-8")
    ensure_agent_repo(slug)   # every agent owns its git history; the kit ignores people/*/
    return dest


def compose_agent_preamble(slug: str, manifest: Dict[str, Any], *, include_refs: bool) -> str:
    dest = agent_dir(slug)
    agent_md = dest / "AGENT.md"
    parts: List[str] = []
    resolved = resolve_agent(slug) if inherit.extends_of(manifest) else None
    if resolved is not None:
        manifest = resolved.manifest
        if resolved.agent_md:
            parts.append(resolved.agent_md)
    elif agent_md.exists():
        parts.append(agent_md.read_text(encoding="utf-8").strip())
    if include_refs:
        for src in manifest.get("sources") or []:
            cap = src.get("captured") if isinstance(src, dict) else None
            if not cap:
                continue
            ref_path = resolved.path(cap) if resolved is not None else dest / cap
            if ref_path.exists():
                parts.append(
                    f"===== REFERENCE: {cap} =====\n\n{ref_path.read_text(encoding='utf-8').strip()}"
                )
    return "\n\n\n".join(part for part in parts if part)


def validate_agent(slug: str) -> List[str]:
    issues: List[str] = []
    dest = agent_dir(slug)
    if not dest.is_dir():
        return [f"folder missing: {dest}"]
    mpath = agent_manifest_path(slug)
    if not mpath.exists():
        return [f"agent.yaml missing: {mpath}"]
    try:
        manifest = yaml.safe_load(mpath.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return [f"agent.yaml did not parse: {exc}"]
    resolved = None
    if isinstance(manifest, dict) and slug in (manifest.get("renamed_from") or []):
        slug = str(manifest.get("slug") or slug)   # an old name validates the agent that took it over
    if isinstance(manifest, dict) and inherit.extends_of(manifest):
        parent = inherit.extends_of(manifest)
        if not agent_manifest_path(parent).exists():
            return [f"extends '{parent}', but that agent does not exist"]
        try:
            resolved = inherit.resolve(slug, load_agent_manifest, agent_dir)
        except inherit.InheritError as exc:
            return [str(exc)]
        if manifest.get("slug") != slug:
            issues.append(f"manifest slug '{manifest.get('slug')}' != folder '{slug}'")
        manifest = resolved.manifest

    def at(rel: str) -> Path:
        return resolved.path(rel) if resolved is not None else dest / rel

    for key in REQUIRED_MANIFEST_KEYS:
        if key not in manifest or manifest.get(key) in (None, ""):
            issues.append(f"manifest missing/empty key: {key}")
    if resolved is None and manifest.get("slug") != slug:
        issues.append(f"manifest slug '{manifest.get('slug')}' != folder '{slug}'")
    mode = manifest.get("default_mode")
    if mode and mode not in MODE_CANDIDATES:
        issues.append(
            f"default_mode '{mode}' is not a routing mode ({', '.join(sorted(MODE_CANDIDATES))})"
        )
    agent_md_path = dest / "AGENT.md"
    if not agent_md_path.exists():
        issues.append("AGENT.md missing")
        return issues
    agent_md = resolved.agent_md if resolved is not None else agent_md_path.read_text(encoding="utf-8")
    for header in AGENT_SECTION_HEADERS:
        if header not in agent_md:
            issues.append(f"AGENT.md missing section: {header}")
    for token in PLACEHOLDER_TOKENS:
        if token in agent_md:
            issues.append(f"AGENT.md still contains template leftover: {token!r}")
            break
    sources = manifest.get("sources") or []
    traceable = False
    captured_any = False
    for src in sources:
        cap = src.get("captured") if isinstance(src, dict) else None
        label = src.get("url") if isinstance(src, dict) else src
        if not cap:
            issues.append(f"source not captured into references/: {label}")
            continue
        if not str(cap).startswith("references/"):
            issues.append(f"captured path not under references/: {cap}")
        ref_path = at(cap)
        if not ref_path.exists() or ref_path.stat().st_size == 0:
            issues.append(f"captured reference missing/empty: {cap}")
        else:
            captured_any = True
            if Path(cap).name in agent_md:
                traceable = True
    if sources and not captured_any:
        issues.append("no captured references present (agent has no shipped knowledge)")
    if captured_any and not traceable:
        issues.append("AGENT.md does not cite any captured reference by name (traceability)")
    # A persona wiki must say what it is for: every agent defines its own purpose.
    wiki_cfg = manifest.get("wiki") if isinstance(manifest.get("wiki"), dict) else {}
    if (dest / "wiki").exists() and not str(wiki_cfg.get("purpose") or "").strip():
        issues.append("has a wiki/ but agent.yaml declares no wiki.purpose (what the wiki is for)")
    issues.extend(meta_agents.validate_meta(manifest, dest, files=resolved.files if resolved else None))
    policies = manifest.get("policies") or {}
    for kind, rel in policies.items():
        if not rel:
            continue
        ppath = at(rel)
        if not ppath.exists() or ppath.stat().st_size == 0:
            issues.append(f"declared policy missing/empty: policies.{kind} -> {rel}")
    tasks = manifest.get("tasks") or {}
    for name, cfg in tasks.items():
        cfg = cfg if isinstance(cfg, dict) else {}
        entry = cfg.get("entry")
        entry_path = at(entry) if entry else (AGENT_TASKS_DIR / f"{name}.md")
        if not entry_path.exists():
            issues.append(f"task '{name}' procedure missing: {entry_path}")
        mode = cfg.get("mode")
        if mode and mode not in MODE_CANDIDATES:
            issues.append(f"task '{name}' mode '{mode}' is not a routing mode")
    for kind in ("shorten", "research"):
        if kind in tasks and kind not in policies:
            issues.append(f"task '{kind}' declared but no policies.{kind} — create must author local {kind} criteria")
    return issues


def command_agent(args: argparse.Namespace) -> int:
    cmd = getattr(args, "agent_command", None)
    if cmd == "new":
        return _agent_new(args)
    if cmd == "child":
        return _agent_child(args)
    if cmd == "run":
        return _agent_run(args)
    if cmd == "runs":
        return _agent_runs(args)
    if cmd == "tail":
        return _agent_tail(args)
    if cmd == "kill":
        return _agent_kill(args)
    if cmd == "chat":
        return _agent_chat(args)
    if cmd == "list":
        return _agent_list(args)
    if cmd == "catalog":
        return _agent_catalog(args)
    if cmd == "install":
        return _agent_install(args)
    if cmd == "show":
        return _agent_show(args)
    if cmd == "validate":
        return _agent_validate(args)
    if cmd == "link":
        return _agent_link(args)
    if cmd == "unlink":
        return _agent_unlink(args)
    if cmd == "links":
        return _agent_links(args)
    if cmd == "eject":
        return _agent_eject(args)
    if cmd == "babies":
        return _agent_babies(args)
    if cmd == "push":
        return _agent_push(args)
    if cmd == "rehome":
        return _agent_rehome(args)
    if cmd == "review":
        return _agent_review(args)
    if cmd == "fetch-prompt":
        return _agent_fetch_prompt(args)
    if cmd == "load":
        return _agent_load(args)
    if cmd == "meta-index":
        return _agent_meta_index(args)
    if cmd == "edit":
        return _agent_edit(args)
    if cmd == "shorten":
        return _agent_shorten(args)
    if cmd == "research":
        return _agent_research(args)
    if cmd == "tasks":
        return _agent_tasks(args)
    if cmd == "protocol":
        print(read_build_protocol())
        return 0
    raise SystemExit(f"unknown agent command: {cmd}")


def _agent_new(args: argparse.Namespace) -> int:
    intake = (args.prompt or "").strip()
    if not intake:
        raise SystemExit("agent new needs an intake prompt describing the agent (put links inline).")
    urls = extract_urls(intake)
    slug = args.slug or slugify(intake)
    dest = scaffold_agent(slug, intake, mode=args.mode, urls=urls)
    try:
        refresh_catalog(iter_agent_dirs(AGENTS_DIR))
    except Exception:
        pass
    sources_line = ", ".join(urls) if urls else "(none — if this agent needs external knowledge, STOP)"
    build_brief = (
        f"{read_build_protocol()}\n\n\n"
        "===== YOUR BUILD TASK =====\n\n"
        f"Scaffold created at: {dest}\n"
        f"Suggested slug: {slug} (rename the folder + agent.yaml:slug if the intake implies a better one)\n"
        f"Detected source URLs: {sources_line}\n\n"
        "INTAKE PROMPT (parse slug / name / purpose / sources / scope from this):\n"
        f"{intake}\n\n"
        "Now execute BUILD PROTOCOL steps 1-6 for this agent, then run:\n"
        f"    python3 {Path(__file__).resolve().parents[1] / 'expert.py'} validate {slug}\n"
        "(`expert.py` anywhere above means that same `python3 .../expert.py`; it is not on PATH.)\n"
    )
    if args.auto:
        result = run_with_router(
            build_brief,
            mode="deep",
            prefer=args.prefer,
            cwd=dest,
            timeout=args.timeout,
            force=args.force,
            write=True,
            web=True,
        )
        if args.json:
            json_print({"slug": slug, "dir": str(dest), "auto": True, "result": result})
        else:
            print(result.get("output_text") or result.get("partial_text") or "")
            if result.get("status") != "ok":
                print(explain_failure(result), file=sys.stderr)
            print(
                f"\n[expert] scaffold: {dest}\n"
                f"[expert] validate with: expert.py validate {slug}",
                file=sys.stderr,
            )
        # register-time behavioral gate: judge the new agent against the 共通 AGENT_STANDARDS
        if result.get("status") == "ok":
            try:
                rev = review_agent(slug, timeout=args.timeout)
                print(f"\n[expert] 標準レビュー (AGENT_STANDARDS.md): {rev['verdict']}", file=sys.stderr)
                if rev["verdict"] != "PASS":
                    print(rev["text"], file=sys.stderr)
            except Exception as exc:
                print(f"[expert] standards review skipped: {exc}", file=sys.stderr)
        return 0 if result.get("status") == "ok" else 1
    if args.json:
        json_print({"slug": slug, "dir": str(dest), "urls": urls, "build_brief": build_brief})
    else:
        print(build_brief)
    return 0


def create_child_agent(parent: str, client: str, *, name: Optional[str] = None,
                       purpose: Optional[str] = None) -> str:
    """people/<parent>/<client>/: an agent that `extends` <parent> and adds only <client>'s material.

    It is a full agent (load/run it directly), not a delegated sub-run. Returns the new slug."""
    if "/" in parent:
        raise SystemExit(
            f"{parent} is already a child; agents nest two levels deep. Make the new agent under "
            f"{parent.split('/')[0]} and set `extends: {parent}` in its agent.yaml."
        )
    if not agent_manifest_path(parent).exists():
        raise SystemExit(f"agent not found: {parent}")
    client_slug = slugify(client)
    slug = f"{parent}/{client_slug}"
    dest = agent_dir(parent) / client_slug
    if dest.exists():
        raise SystemExit(f"{slug} already exists: {dest}")
    parent_manifest = resolve_agent(parent).manifest
    parent_words = parent.replace("-", " ")
    manifest: Dict[str, Any] = {
        "slug": slug,
        "extends": parent,
        "name": name or f"{parent_manifest.get('name') or parent} — {client}",
        "version": "0.1.0",
        "status": "active",
        "purpose": purpose or f"{parent_manifest.get('purpose') or parent} Specialised to {client}.",
        "aliases": _dedupe_list([f"{client} {parent_words}", f"{client_slug} {parent_words}"]),
        "intent_keywords": [],
        "sources": [],
        "created_by": "expert.py child",
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    (dest / "references").mkdir(parents=True)
    (dest / "references" / ".gitkeep").write_text("", encoding="utf-8")
    (dest / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")
    (dest / "AGENT.md").write_text(inherit.CHILD_AGENT_MD.format(parent=parent, client=client), encoding="utf-8")
    return slug


def _dedupe_list(items: List[str]) -> List[str]:
    return [item for index, item in enumerate(items) if item not in items[:index]]


def _agent_child(args: argparse.Namespace) -> int:
    slug = create_child_agent(args.parent, args.client, name=args.name, purpose=args.purpose)
    issues = validate_agent(slug)
    print(f"[expert] created {slug} (extends {args.parent}) at {agent_dir(slug)}")
    print(f"  fill in: {agent_dir(slug) / 'AGENT.md'}  (client material only; the parent's still applies)")
    print(f"  use:     expert.py load {slug}   |   expert.py run {slug} \"<task>\"")
    if issues:
        print(f"[expert] {slug}: {len(issues)} issue(s):")
        for issue in issues:
            print(f"  - {issue}")
        return 1
    print(f"[expert] {slug}: OK")
    return 0


def _agent_runs(args: argparse.Namespace) -> int:
    rows = AgentRunRegistry().rows(active=args.active, slug=args.slug, limit=args.limit)
    rendered = []
    now = now_utc()
    for row in rows:
        end = parse_iso(row["finished_at"]) or now
        start = parse_iso(row["started_at"]) or end
        rendered.append({
            "run_id": row["run_id"], "slug": row["slug"], "status": row["status"],
            "pid": row["pid"], "elapsed": round(max(0.0, (end - start).total_seconds()), 1),
            "provider_model": ":".join(part for part in (row["provider"], row["model"]) if part) or "-",
            "exit_code": row["exit_code"], "log_dir": row["log_dir"],
        })
    if args.json:
        json_print(rendered)
    else:
        print(f"{'RUN_ID':42} {'SLUG':22} {'STATUS':8} {'PID':7} {'ELAPSED':8} {'EXIT':5} {'PROVIDER:MODEL'}")
        for row in rendered:
            print(f"{row['run_id']:<42} {row['slug'][:22]:<22} {row['status']:<8} {row['pid']:<7} {row['elapsed']:>7.1f}s {str(row['exit_code'] if row['exit_code'] is not None else '-'):<5} {row['provider_model']}  {row['log_dir']}")
    return 0


def _resolve_agent_run(value: str, slug: Optional[str]) -> sqlite3.Row:
    registry = AgentRunRegistry()
    if value == "latest":
        rows = registry.rows(slug=slug, limit=1)
        if not rows:
            raise SystemExit("no matching agent runs")
        return rows[0]
    row = registry.get(value)
    if row is None or (slug and row["slug"] != slug):
        raise SystemExit(f"agent run not found: {value}")
    return row


def _agent_tail(args: argparse.Namespace) -> int:
    row = _resolve_agent_run(args.run_id, args.slug)
    path = Path(row["log_dir"]) / ("stderr.log" if args.stderr else "stdout.log")
    while not path.exists():
        if not args.follow:
            raise SystemExit(f"log not found: {path}")
        time.sleep(0.2)
    with path.open(encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()
        if args.lines:
            sys.stdout.write("".join(lines[-args.lines:]))
        if not args.follow:
            return 0
        while True:
            chunk = handle.read()
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            current = AgentRunRegistry().get(row["run_id"])
            if current is None or current["status"] != "running":
                chunk = handle.read()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                return 0
            time.sleep(0.2)


def _agent_kill(args: argparse.Namespace) -> int:
    registry = AgentRunRegistry()
    row = registry.get(args.run_id)
    if row is None:
        raise SystemExit(f"agent run not found: {args.run_id}")
    pid = int(row["pid"])
    # The run's worker (claude/codex) and anything it started are children of this pid. SIGTERM to the run alone left them
    # running as orphans that kept editing the same files.
    tree = _process_descendants(pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        if not tree:
            registry.reconcile()
            raise SystemExit(f"agent run is not alive: {args.run_id}")
    for child in reversed(tree):
        try:
            os.kill(child, signal.SIGTERM)
        except ProcessLookupError:
            pass
    registry.mark_killed(args.run_id)
    print(args.run_id)
    return 0


def _process_descendants(pid: int) -> List[int]:
    """Every live descendant of pid, parents before children (from one `ps` snapshot)."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    children: Dict[int, List[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: List[int] = []
    queue = list(children.get(pid, []))
    while queue:
        current = queue.pop(0)
        if current in found or current == pid:
            continue
        found.append(current)
        queue.extend(children.get(current, []))
    return found


class AgentRunRegistry:
    def __init__(self, path: Path = AGENT_RUNS_DB) -> None:
        ensure_dirs()
        self.path = path
        with self.connect() as conn:
            conn.execute(
                """create table if not exists agent_runs (
                    run_id text primary key, slug text, pid integer, mode text, prefer text,
                    cwd text, prompt_head text, started_at text, updated_at text,
                    finished_at text, status text, exit_code integer, provider text,
                    model text, log_dir text, result_path text
                )"""
            )

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def reconcile(self) -> None:
        with self.connect() as conn:
            rows = conn.execute("select run_id, pid from agent_runs where status='running'").fetchall()
            now = iso_now()
            for row in rows:
                if not self.pid_alive(int(row["pid"])):
                    conn.execute(
                        "update agent_runs set status='dead', updated_at=?, finished_at=? where run_id=? and status='running'",
                        (now, now, row["run_id"]),
                    )

    def insert(self, row: Dict[str, Any]) -> None:
        columns = list(row)
        with self.connect() as conn:
            conn.execute(
                f"insert or replace into agent_runs ({','.join(columns)}) values ({','.join('?' for _ in columns)})",
                [row[column] for column in columns],
            )

    def finish(self, run_id: str, *, status: str, exit_code: int, provider: Optional[str], model: Optional[str], result_path: str) -> None:
        now = iso_now()
        with self.connect() as conn:
            conn.execute(
                """update agent_runs set
                    status=case when status='killed' then 'killed' else ? end,
                    exit_code=?, provider=?, model=?, result_path=?, updated_at=?, finished_at=?
                    where run_id=?""",
                (status, exit_code, provider, model, result_path, now, now, run_id),
            )

    def rows(self, *, active: bool = False, slug: Optional[str] = None, limit: int = 50) -> List[sqlite3.Row]:
        self.reconcile()
        clauses, params = [], []
        if active:
            clauses.append("status='running'")
        if slug:
            clauses.append("slug=?")
            params.append(slug)
        where = " where " + " and ".join(clauses) if clauses else ""
        with self.connect() as conn:
            return conn.execute(
                f"select * from agent_runs{where} order by started_at desc limit ?", (*params, limit)
            ).fetchall()

    def get(self, run_id: str) -> Optional[sqlite3.Row]:
        self.reconcile()
        with self.connect() as conn:
            return conn.execute("select * from agent_runs where run_id=?", (run_id,)).fetchone()

    def mark_killed(self, run_id: str) -> None:
        now = iso_now()
        with self.connect() as conn:
            conn.execute(
                "update agent_runs set status='killed', updated_at=?, finished_at=? where run_id=?",
                (now, now, run_id),
            )


def new_agent_run_id(slug: str) -> str:
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug).strip("-") or "agent"
    stamp = now_utc().strftime("%Y%m%dT%H%M%S")
    return f"ar_{stamp}_{safe_slug}_{uuid.uuid4().hex[:4]}"


def _run_dir_last_write(path: Path) -> float:
    """Newest write inside a run folder: the folder's own mtime does not move while stdout.log grows."""
    times = [path.stat().st_mtime]
    for child in path.iterdir():
        try:
            times.append(child.stat().st_mtime)
        except OSError:
            pass
    return max(times)


def _run_dir_running(path: Path) -> bool:
    """A run whose process is still alive must keep its folder."""
    try:
        pid = int(json.loads((path / "meta.json").read_text(encoding="utf-8")).get("pid") or 0)
    except Exception:
        return False
    if pid <= 1 or (path / "result.json").exists():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def prune_agent_run_logs() -> None:
    try:
        dirs = sorted((path for path in AGENT_RUN_LOG_DIR.iterdir() if path.is_dir()), key=_run_dir_last_write, reverse=True)
        for path in dirs[200:]:
            if _run_dir_running(path):
                continue
            shutil.rmtree(path)
    except Exception:
        pass


def _write_run_json(path: Path, payload: Dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        pass


def _detach_agent_run(args: argparse.Namespace, run_id: str) -> int:
    command = [sys.executable, str(EXPERT_CLI), "run", args.slug, args.prompt]
    for flag, value in (("--mode", args.mode), ("--prefer", args.prefer), ("--cwd", args.cwd), ("--timeout", args.timeout), ("--output", args.output)):
        if value is not None:
            command.extend([flag, str(value)])
    for flag, enabled in (("--with-refs", args.with_refs), ("--web", args.web), ("--write", args.write), ("--force", args.force), ("--json", args.json), ("--no-fallback", getattr(args, "no_fallback", False)), ("--fresh", getattr(args, "fresh", False))):
        if enabled:
            command.append(flag)
    if getattr(args, "keep", None):
        command.extend(["--keep", args.keep])
    env = {**os.environ, "ONE_CHAT_RUN_ID": run_id}
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    print(run_id)
    print(f"expert.py tail {run_id} -f")
    return 0


def _agent_manifest_egress_enabled(manifest: Dict[str, Any], key: str) -> bool:
    raw = manifest.get("egress")
    return isinstance(raw, dict) and raw.get(key) is True


def _agent_manifest_runtime_enabled(manifest: Dict[str, Any], key: str) -> bool:
    raw = manifest.get("runtime")
    return isinstance(raw, dict) and raw.get(key) is True


def _agent_prompt_has_approval_intent(prompt: str) -> bool:
    text = prompt.lower()
    candidate_only = (
        "candidate only" in text
        or "do not promote" in text
        or "don't promote" in text
        or "dont promote" in text
        or "not approved" in text
        or "unapproved" in text
        or "未承認" in text
        or "承認しない" in text
        or "採用しない" in text
    )
    if candidate_only:
        return False
    approval_patterns = (
        r"\bapprove\b",
        r"\bapproved\b",
        r"\bpromote\b",
        r"\bpromoted\b",
    )
    if any(re.search(pattern, text) for pattern in approval_patterns):
        return True
    approval_tokens = ("採用", "承認", "これでok", "これで okay", "これで大丈夫")
    return any(token in text for token in approval_tokens)


def _agent_candidate_workspace(slug: str, run_id: str, cwd: Path) -> Path:
    safe_slug = slug.replace("/", "-")
    return agent_dir(slug) / "workspaces" / f"{run_id}-{safe_slug}"


def _copy_agent_candidate_workspace(src: Path, dest: Path) -> None:
    ignore = shutil.ignore_patterns(
        ".git",
        "node_modules",
        ".next",
        "dist",
        "build",
        ".tmp",
        "workspaces",
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, ignore=ignore)


KEPT_AGENT_SESSIONS = STATE_DIR / "kept-sessions.json"


def _agent_kept_session(slug: str, manifest: Dict[str, Any], args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    """One Claude session
    per agent+name, continued on each call; --fresh starts over. Stored with its cwd (Claude keeps sessions per cwd)."""
    name = getattr(args, "keep", None)
    if not name and _agent_manifest_runtime_enabled(manifest, "keep_session"):
        # The automatic session belongs to the caller's folder, so one project never lands in another's session.
        caller = str(Path(args.cwd or os.getcwd()).expanduser().resolve())
        name = f"default@{caller}"
    if not name:
        return None
    key = f"{slug}:{name}"
    try:
        table = json.loads(KEPT_AGENT_SESSIONS.read_text(encoding="utf-8"))
    except Exception:
        table = {}
    if getattr(args, "fresh", False):
        table.pop(key, None)
        KEPT_AGENT_SESSIONS.parent.mkdir(parents=True, exist_ok=True)
        KEPT_AGENT_SESSIONS.write_text(json.dumps(table, indent=2), encoding="utf-8")
    entry = table.get(key)
    if entry and entry.get("uuid") and entry.get("cwd"):
        return {"key": key, "uuid": entry["uuid"], "cwd": entry["cwd"], "resume": True}
    cwd = str(Path(args.cwd or DEFAULT_CWD).expanduser().resolve())
    return {"key": key, "uuid": str(uuid.uuid4()), "cwd": cwd, "resume": False}


def _agent_kept_session_done(kept: Dict[str, Any], result: Dict[str, Any], cwd: str) -> None:
    """Remember the session only once a Claude run used it; a failed first run leaves nothing to resume."""
    actual = (result or {}).get("actual") or {}
    provider = str(actual.get("provider") or "").lower() if isinstance(actual, dict) else ""
    if (result or {}).get("status") != "ok" or provider != "claude":
        return
    try:
        table = json.loads(KEPT_AGENT_SESSIONS.read_text(encoding="utf-8"))
    except Exception:
        table = {}
    entry = table.get(kept["key"]) or {"uuid": kept["uuid"], "cwd": cwd, "started_at": iso_now(), "turns": 0}
    entry["turns"] = int(entry.get("turns", 0)) + 1
    entry["last_at"] = iso_now()
    table[kept["key"]] = entry
    KEPT_AGENT_SESSIONS.parent.mkdir(parents=True, exist_ok=True)
    KEPT_AGENT_SESSIONS.write_text(json.dumps(table, indent=2), encoding="utf-8")


def _agent_run_route(args: argparse.Namespace, manifest: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    return (
        args.mode or manifest.get("default_mode") or "proper",
        args.prefer or manifest.get("default_prefer"),
    )


def _agent_run(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = resolve_agent(slug).manifest
    preamble = compose_agent_preamble(
        slug,
        manifest,
        include_refs=bool(getattr(args, "with_refs", False) or _agent_manifest_runtime_enabled(manifest, "include_refs")),
    )
    if not preamble:
        raise SystemExit(f"agent {slug} has no AGENT.md content — build it first (expert.py new / validate).")
    composed = f"{preamble}\n\n===== USER REQUEST =====\n{args.prompt}"
    mode, args.prefer = _agent_run_route(args, manifest)
    kept = _agent_kept_session(slug, manifest, args)
    if kept and kept.get("resume"):
        # The persona and earlier turns are already in the kept session: send only the new request.
        composed = f"===== NEXT REQUEST (same session) =====\n{args.prompt}"
        args.cwd = kept["cwd"]
    allow_write = bool(getattr(args, "write", False) or _agent_manifest_egress_enabled(manifest, "write"))
    allow_web = bool(getattr(args, "web", False) or _agent_manifest_egress_enabled(manifest, "web"))
    cwd = Path(args.cwd or DEFAULT_CWD).expanduser().resolve()
    run_id = os.environ.pop("ONE_CHAT_RUN_ID", None) or new_agent_run_id(slug)
    original_cwd = cwd
    workspace_cwd: Optional[Path] = None
    candidate_workspace = (
        _agent_manifest_runtime_enabled(manifest, "candidate_workspace")
        and not _agent_prompt_has_approval_intent(args.prompt)
    )
    if candidate_workspace:
        workspace_cwd = _agent_candidate_workspace(slug, run_id, cwd)
        _copy_agent_candidate_workspace(cwd, workspace_cwd)
        cwd = workspace_cwd
        composed = (
            f"{composed}\n\n"
            "===== AGENT-CALL CANDIDATE WORKSPACE =====\n"
            f"This is an isolated candidate run. Original cwd: {original_cwd}\n"
            f"Workspace cwd: {workspace_cwd}\n"
            "Write only inside the workspace. Open candidate artifacts from the workspace. "
            "Do not copy anything back to the original cwd unless the user explicitly asked to approve/promote.\n"
        )
    if getattr(args, "detach", False):
        return _detach_agent_run(args, run_id)
    started_at = iso_now()
    log_dir = AGENT_RUN_LOG_DIR / run_id
    tee_dir: Optional[Path] = log_dir
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "stdout.log").touch()
        (log_dir / "stderr.log").touch()
        _write_run_json(log_dir / "meta.json", {
            "slug": slug, "mode": mode, "cwd": str(cwd), "original_cwd": str(original_cwd),
            "candidate_workspace": bool(candidate_workspace), "prompt_head": args.prompt[:200],
            "started_at": started_at, "pid": os.getpid(),
        })
        AgentRunRegistry().insert({
            "run_id": run_id, "slug": slug, "pid": os.getpid(), "mode": mode,
            "prefer": args.prefer, "cwd": str(cwd), "prompt_head": args.prompt[:200],
            "started_at": started_at, "updated_at": started_at, "finished_at": None,
            "status": "running", "exit_code": None, "provider": None, "model": None,
            "log_dir": str(log_dir), "result_path": str(log_dir / "result.json"),
        })
        prune_agent_run_logs()
    except Exception:
        tee_dir = None
    # Every run names its agent and run id to the worker, so your own hooks can tell who is working.
    reviewer_env: Dict[str, str] = {"ONE_CHAT_RUN_AGENT": slug, "ONE_CHAT_RUN_AGENT_ID": run_id}
    # The chat that started this run, kept through nested runs.
    parent_chat = (os.environ.get("ONE_CHAT_PARENT_SESSION") or os.environ.get("CLAUDE_CODE_SESSION_ID")
                   or os.environ.get("CODEX_THREAD_ID") or "")
    if parent_chat:
        reviewer_env["ONE_CHAT_PARENT_SESSION"] = parent_chat
    # Per-agent Claude trim (agent.yaml `claude: {tools: [...], skills: false}`): load only what the agent uses.
    claude_trim = manifest.get("claude") if isinstance(manifest.get("claude"), dict) else {}
    if claude_trim.get("tools"):
        reviewer_env["ONE_CHAT_CLAUDE_TOOLS"] = " ".join(str(t) for t in claude_trim["tools"])
    if claude_trim.get("skills") is False:
        reviewer_env["ONE_CHAT_NO_SKILLS"] = "1"
    if kept:
        reviewer_env["ONE_CHAT_CLAUDE_RESUME" if kept.get("resume") else "ONE_CHAT_CLAUDE_SESSION_ID"] = kept["uuid"]
    if slug == "nudge" and os.environ.pop("ONE_CHAT_ATTACHED_REVIEW", "") == "1":
        reviewer_env["ONE_CHAT_REVIEWER_PROMPT"] = args.prompt
        for provider in ("CLAUDE", "CODEX"):
            key = f"ONE_CHAT_REVIEWER_{provider}_SESSION"
            if session := os.environ.pop(key, ""):
                reviewer_env[key] = session
    result = run_with_router(
        composed,
        mode=mode,
        prefer=args.prefer,
        cwd=cwd,
        timeout=args.timeout,
        force=args.force,
        write=allow_write,
        web=allow_web,
        allow_fallback=not getattr(args, "no_fallback", False),
        env_extra=reviewer_env,
        tee_dir=tee_dir,
    )
    if kept:
        _agent_kept_session_done(kept, result, str(cwd))
    result_path = log_dir / "result.json"
    _write_run_json(result_path, result)
    try:
        stdout_path = log_dir / "stdout.log"
        if not stdout_path.stat().st_size and (result.get("output_text") or result.get("partial_text")):
            stdout_path.write_text((result.get("output_text") or result.get("partial_text") or "") + "\n", encoding="utf-8")
    except Exception:
        pass
    attempts = result.get("attempts") or []
    exit_code = 0 if result.get("status") == "ok" else int((attempts[-1] if attempts else {}).get("code", 1))
    status = "ok" if result.get("status") == "ok" else ("timeout" if exit_code == 124 else "error")
    actual = result.get("actual") or ((attempts[-1] if attempts else {}) or {})
    try:
        AgentRunRegistry().finish(run_id, status=status, exit_code=exit_code, provider=actual.get("provider"), model=actual.get("model"), result_path=str(result_path))
    except Exception:
        pass
    if args.output:
        Path(args.output).expanduser().write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
    if args.json:
        json_print(result)
    else:
        if result.get("fallback", {}).get("used"):
            actual = result.get("actual") or {}
            print(f"[expert] fallback used: {actual.get('provider')}:{actual.get('model')}", file=sys.stderr)
        print(result.get("output_text") or result.get("partial_text") or "")
        if result.get("status") != "ok":
            print(explain_failure(result), file=sys.stderr)
    return 0 if result.get("status") == "ok" else 1


def _agent_chat(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    dest = agent_dir(slug)
    agent_md = dest / "AGENT.md"
    if not agent_md.exists():
        raise SystemExit(f"agent {slug} has no AGENT.md — build it first.")
    tools_path = None
    if manifest.get("tools"):
        raw = str(manifest["tools"])
        tools_path = raw if os.path.isabs(raw) else str(dest / raw)
    ns = argparse.Namespace(
        session_id=args.session_id,
        message=args.message,
        system_prompt=str(agent_md),
        tools=tools_path,
        mode=args.mode or manifest.get("default_mode") or "chat",
        prefer=args.prefer,
        cwd=args.cwd,
        timeout=args.timeout,
        json=args.json,
        force=args.force,
    )
    return command_chat(ns)


def _agent_list(args: argparse.Namespace) -> int:
    include_private = getattr(args, "include_private", False)
    linked = load_links()
    rows = []
    for slug, path in iter_agent_dirs(AGENTS_DIR):
        own = load_agent_manifest(slug)
        try:
            manifest = inherit.resolve(slug, load_agent_manifest, agent_dir).manifest if inherit.extends_of(own) else own
        except (inherit.InheritError, SystemExit):
            manifest = own  # a broken chain still lists; `agent validate` says what is wrong
        # Private agents (visibility: private) are hidden unless --include-private is given.
        if manifest.get("visibility") == "private" and not include_private:
            continue
        rows.append(
            {
                "slug": slug,
                "name": manifest.get("name", ""),
                "mode": manifest.get("default_mode", ""),
                "status": manifest.get("status", ""),
                "sources": len(manifest.get("sources") or []),
                "purpose": manifest.get("purpose", ""),
                "dir": str(path),
                # An agent may live in its own repo elsewhere; say so, because "where do I edit
                # this?" is the first question a linked agent raises.
                "external": slug.split("/")[0] in linked,
                "meta": bool(meta_agents.meta_block(manifest)),
                "extends": inherit.extends_of(own),
            }
        )
    if getattr(args, "meta", False):
        rows = [row for row in rows if row["meta"]]
    if args.json:
        json_print(rows)
        return 0
    if not rows:
        print('(no agents yet — create one with: expert.py new "<intake prompt with links>")')
        return 0
    width = max(len(row["slug"]) for row in rows)
    for row in rows:
        ext = f"  ({row['dir']})" if row["external"] else ""
        parent = f"  (extends {row['extends']})" if row["extends"] else ""
        print(f"{row['slug']:<{width}}  [{row['status']}/{row['mode']}]  {row['name']} — {row['purpose']}{parent}{ext}")
    return 0


def _agent_catalog(args: argparse.Namespace) -> int:
    if getattr(args, "refresh", False):
        catalog = refresh_catalog(iter_agent_dirs(AGENTS_DIR))
    else:
        catalog = load_catalog()
    installed = {slug for slug, _ in iter_agent_dirs(AGENTS_DIR)}
    rows = []
    for slug, entry in sorted(catalog.items()):
        rows.append({
            "slug": slug,
            "name": entry.get("name", ""),
            "status": entry.get("status", ""),
            "default_mode": entry.get("default_mode", ""),
            "purpose": entry.get("purpose", ""),
            "repo": entry.get("repo", ""),
            "branch": entry.get("branch", "main"),
            "installed": slug in installed,
        })
    if args.json:
        json_print({"catalog": str(CATALOG_FILE), "agents": rows})
        return 0
    if not rows:
        print(f"(agent catalog is empty — refresh it with: expert.py catalog --refresh)")
        return 0
    width = max(len(row["slug"]) for row in rows)
    for row in rows:
        mark = "installed" if row["installed"] else "available"
        repo = row["repo"] or "local-only"
        print(f"{row['slug']:<{width}}  [{mark}]  {row['name']} — {repo}")
    return 0


def _agent_install(args: argparse.Namespace) -> int:
    catalog = load_catalog()
    slugs = sorted(catalog) if getattr(args, "all", False) else [args.slug]
    if not slugs or not slugs[0]:
        raise SystemExit("agent install needs a slug, or --all")
    results = []
    for slug in slugs:
        try:
            results.append(install_agent(slug, pull=not getattr(args, "no_pull", False), force=args.force))
        except AgentCatalogError as exc:
            if getattr(args, "all", False):
                results.append({"slug": slug, "error": str(exc)})
                continue
            raise SystemExit(f"agent install: {exc}")
    if args.json:
        json_print(results)
        return 1 if any("error" in r for r in results) else 0
    for result in results:
        if "error" in result:
            print(f"{result['slug']:<28}  skip  {result['error']}")
        else:
            print(f"{result['slug']:<28}  {result['action']:<17}  {result['dir']}")
    return 1 if any("error" in r for r in results) else 0


def _agent_show(args: argparse.Namespace) -> int:
    slug = args.slug
    resolved = resolve_agent(slug)
    manifest = resolved.manifest
    dest = agent_dir(slug)
    if resolved.inherits:
        refs = sorted(rel.split("/", 1)[1] for rel in resolved.files if rel.startswith("references/"))
    else:
        refs = [p.name for p in sorted((dest / "references").glob("*")) if p.name != ".gitkeep"]
    if args.json:
        payload = dict(manifest)
        payload["dir"] = str(dest)
        payload["references"] = refs
        payload["chain"] = resolved.chain
        json_print(payload)
        return 0
    print(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True).strip())
    if resolved.inherits:
        print(f"\ninherits: {' -> '.join(resolved.chain)}  (resolved view: parent first, child overrides)")
    print(f"\nreferences/: {', '.join(refs) if refs else '(none)'}")
    return 0


def _agent_validate(args: argparse.Namespace) -> int:
    slug = args.slug
    issues = validate_agent(slug)
    if args.json:
        json_print({"slug": slug, "ok": not issues, "issues": issues})
    elif not issues:
        print(f"[expert] {slug}: OK")
    else:
        print(f"[expert] {slug}: {len(issues)} issue(s):")
        for issue in issues:
            print(f"  - {issue}")
    return 0 if not issues else 1


def _agent_link(args: argparse.Namespace) -> int:
    """Attach an agent folder that lives outside this repo — e.g. its own GitHub project."""
    try:
        slug, target = link_agent(Path(args.path), getattr(args, "as_slug", None), force=args.force)
    except AgentLinkError as exc:
        raise SystemExit(f"agent link: {exc}")
    issues = validate_agent(slug)
    if args.json:
        json_print({"slug": slug, "dir": str(target), "linked": True, "issues": issues})
        return 0
    print(f"[expert] linked {slug} -> {target}")
    print(f"  registry: {LINKS_FILE}")
    print(f"  run it:   expert.py run {slug} \"...\"")
    if issues:
        print(f"  validate: {len(issues)} issue(s) — expert.py validate {slug}")
    return 0


def _agent_unlink(args: argparse.Namespace) -> int:
    try:
        path = unlink_agent(args.slug)
    except AgentLinkError as exc:
        raise SystemExit(f"agent unlink: {exc}")
    if args.json:
        json_print({"slug": args.slug, "dir": str(path), "linked": False})
        return 0
    print(f"[expert] unlinked {args.slug} (folder left alone at {path})")
    return 0


def _agent_links(args: argparse.Namespace) -> int:
    if getattr(args, "check", False):
        return _agent_links_check(args)
    links = load_links()
    roots = load_roots()
    rows = [
        {"slug": slug, "dir": str(path), "ok": (path / "agent.yaml").exists()}
        for slug, path in sorted(links.items())
    ]
    if args.json:
        json_print({"links": rows, "roots": [str(r) for r in roots], "registry": str(LINKS_FILE)})
        return 0
    if not rows and not roots:
        print("(no external agents linked — attach one with: expert.py link <path>)")
        return 0
    for row in rows:
        mark = "" if row["ok"] else "  [MISSING agent.yaml]"
        print(f"{row['slug']}  ->  {row['dir']}{mark}")
    for root in roots:
        print(f"(root)  {root}")
    return 0


def _agent_eject(args: argparse.Namespace) -> int:
    """Produce a standalone project for an agent — one that runs without this kit."""
    slug = args.slug
    load_agent_manifest(slug)                     # fails loudly if the slug isn't an agent
    dest = Path(args.to).expanduser() if args.to else Path.cwd() / slug
    try:
        info = eject_agent(
            slug, agent_dir(slug), dest,
            remote=(args.remote or "").strip(), model=args.model, effort=args.effort,
            max_tokens=args.max_tokens, policy=args.bind, force=args.force,
        )
    except BabyError as exc:
        raise SystemExit(f"agent eject: {exc}")

    if args.json:
        json_print(info)
        return 0
    print(f"[expert] ejected {slug} -> {info['dir']}")
    print(f"  id:     {info['agent_id']}   model: {info['model']}")
    print(f"  secret: {info['secret']}")
    print("          ^ written to the project's .env; keep a copy — it signs the home claim,")
    print("            the check-ins this parent verifies, and the updates it publishes.")
    print("\nOn the machine it will live on:")
    print(f"  cd {info['dir']} && pip install -r requirements.txt")
    print("  export ANTHROPIC_API_KEY=...        # the only credential it needs")
    print("  python3 bin/home.py --claim         # binds it here; it refuses to run elsewhere")
    print('  python3 bin/run.py "..."')
    if info["remote"]:
        print(f"\n  git push -u origin main             # {info['remote']}")
    else:
        print("\n  (no --remote given: add one later so this parent can read its check-ins)")
    return 0


def _agent_push(args: argparse.Namespace) -> int:
    """Republish this parent's prompt + runtime to a child, signed so the child will accept it."""
    try:
        result = push_baby_update(args.slug, agent_dir=agent_dir(args.slug), push=not args.no_push)
    except BabyError as exc:
        raise SystemExit(f"agent push: {exc}")
    if args.json:
        json_print(result)
        return 0
    print(f"[expert] published to {args.slug} ({result['dir']})")
    print("  signed: " + ", ".join(result["files"]))
    print("  pushed to its remote" if result["pushed"] else
          "  committed locally — it has no remote, or the push failed")
    print(f"  on the child: python3 bin/update.py")
    return 0


def _agent_rehome(args: argparse.Namespace) -> int:
    """Authorize one move. Without this a child cannot re-claim a different machine."""
    try:
        issued = rehome_token(args.slug, ttl_minutes=args.ttl)
    except BabyError as exc:
        raise SystemExit(f"agent rehome: {exc}")
    if args.json:
        json_print(issued)
        return 0
    print(f"[expert] re-home token for {args.slug} (expires {issued['expires_at']}, one use):")
    print(f"  {issued['token']}")
    print(f"\nOn the machine it is moving to:\n  python3 bin/home.py --claim --token {issued['token']}")
    return 0


def _baby_alert_text(result: Dict[str, Any], previous_state: Optional[str]) -> str:
    slug, reasons = result["slug"], "; ".join(result["reasons"]) or "unknown"
    home = result.get("home") or {}
    where = f"{home.get('host', '?')}:{home.get('path', '?')}" if home else result.get("dir", "?")
    if result["state"] == BABY_BROKEN:
        return (f"ejected agent *{slug}* — {reasons}.\n"
                f"> {where}\n"
                f"If the move was intended: `expert.py rehome {slug}`, then claim it there.")
    if result["state"] == BABY_WARN:
        return (f"ejected agent *{slug}* — {reasons}.\n> {where}")
    was = f" (was {previous_state})" if previous_state else ""
    return f"ejected agent *{slug}* is healthy again{was}."


def _baby_reason_keys(reasons: Optional[List[str]]) -> List[str]:
    return [re.sub(r"\d+", "#", r) for r in (reasons or [])]


def check_agent_babies(*, tell_me: bool = True) -> Dict[str, Any]:
    """Verify every ejected agent and alert on change.

    A child runs somewhere this machine does not control, so the only thing that can go wrong
    quietly is exactly the thing worth paging about: it stopped checking in, its check-in stopped
    verifying, or it turned up on a machine nobody authorized. Edge-triggered like the rest.
    """
    results = check_babies()
    stored = _read_json_state(AGENT_BABIES_STATE, {}) or {}
    previous = stored.get("agents") or {}

    alerts: List[Dict[str, str]] = []
    current: Dict[str, Any] = {}
    for result in results:
        slug = result["slug"]
        before = previous.get(slug) or {}
        before_state = before.get("state")
        # Reasons carry counters ("last check-in 129 days ago") that tick every day; compare them
        # with the numbers blanked, or a child that is simply still stale re-pages every day.
        changed = (before_state != result["state"]
                   or _baby_reason_keys(before.get("reasons")) != _baby_reason_keys(result["reasons"]))
        if changed and not (not before and result["state"] == BABY_OK):
            alerts.append({"slug": slug, "state": result["state"],
                           "text": _baby_alert_text(result, before_state)})
        current[slug] = {
            "state": result["state"], "reasons": result["reasons"], "home": result.get("home"),
            "declared_at": result.get("declared_at", ""),
            "since": iso_now() if before_state != result["state"] else (before.get("since") or iso_now()),
        }

    _write_json_state(AGENT_BABIES_STATE, {"updated_at": iso_now(), "agents": current})

    posted = 0
    if tell_me:
        for alert in alerts:
            if settings.notify(alert["text"]):
                posted += 1
    return {
        "results": results,
        "alerts": [{"slug": a["slug"], "state": a["state"]} for a in alerts],
        "posted": posted,
        "broken": sorted(r["slug"] for r in results if r["state"] == BABY_BROKEN),
        "warn": sorted(r["slug"] for r in results if r["state"] == BABY_WARN),
    }


_BABY_MARK = {BABY_OK: "ok", "skip": "skip", BABY_WARN: "WARN", BABY_BROKEN: "BROKEN"}


def _agent_export_watch(args: argparse.Namespace) -> int:
    """Write the watchlist the always-on dead-man's switch deploys from.

    Deliberately only slug + remote + heartbeat: an always-on machine judges whether a child is still
    checking in, which needs no secret. Authenticity stays with this machine, which holds the keys.
    """
    babies = load_baby_registry()
    watched, skipped = [], []
    for slug, entry in sorted(babies.items()):
        if not entry.get("remote"):
            skipped.append(slug)
            continue
        watched.append({"slug": slug, "remote": entry["remote"],
                        "heartbeat_hours": int(entry.get("heartbeat_hours") or 26)})
    path = Path(args.out or (settings.CONFIG / "watch.yaml"))
    header = path.read_text(encoding="utf-8").split("watch:")[0] if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + yaml.safe_dump({"watch": watched}, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    if args.json:
        json_print({"path": str(path), "watched": watched, "skipped_no_remote": skipped})
        return 0
    print(f"[expert] wrote {path} — {len(watched)} agent(s) watched")
    for entry in watched:
        print(f"  {entry['slug']}  every {entry['heartbeat_hours']}h  {entry['remote']}")
    if skipped:
        print("  skipped (no remote, so nothing to watch): " + ", ".join(skipped))
    return 0


def _agent_babies(args: argparse.Namespace) -> int:
    if getattr(args, "export_watch", False):
        return _agent_export_watch(args)
    if getattr(args, "forget", None):
        try:
            dropped = forget_baby(args.forget, drop_secret=args.drop_secret)
        except BabyError as exc:
            raise SystemExit(f"agent babies --forget: {exc}")
        print(f"[expert] no longer tracking {dropped['slug']} (its folder at {dropped['dir']} is untouched)")
        if dropped["secret_kept"]:
            print("  its signing secret is kept, so it can still be verified or updated if re-registered")
        return 0
    if not getattr(args, "verify", False):
        babies = load_baby_registry()
        if args.json:
            json_print(babies)
            return 0
        if not babies:
            print('(nothing ejected yet — try: expert.py eject <slug> --to ~/<slug>)')
            return 0
        width = max(len(s) for s in babies)
        for slug, entry in sorted(babies.items()):
            home = entry.get("home") or {}
            where = f"{home.get('host')}:{home.get('path')}" if home else "(never checked in)"
            print(f"{slug:<{width}}  {entry.get('agent_id', ''):<21}  {where}")
        return 0

    summary = check_agent_babies(tell_me=not getattr(args, "no_notify", False))
    if args.json:
        json_print(summary)
        return 1 if summary["broken"] else 0
    if not summary["results"]:
        print("(nothing ejected yet)")
        return 0
    width = max(len(r["slug"]) for r in summary["results"])
    for result in summary["results"]:
        home = result.get("home") or {}
        detail = "; ".join(result["reasons"]) or f"{home.get('host', '?')}:{home.get('path', '?')}"
        print(f"{result['slug']:<{width}}  {_BABY_MARK[result['state']]:<6}  {detail}")
    if summary["alerts"]:
        if getattr(args, "no_notify", False):
            print(f"{len(summary['alerts'])} change(s) — not sent by --no-notify")
        else:
            print(f"alerted: {summary['posted']}/{len(summary['alerts'])} change(s) handed to your notify command")
    return 1 if summary["broken"] else 0


_LINK_MARK = {LINK_OK: "ok", LINK_WARN: "WARN", LINK_BROKEN: "BROKEN"}


def _agent_links_check(args: argparse.Namespace) -> int:
    """Health of every linked agent. Tells you on change (settings.json `notify`) (`--no-notify` to only look)."""
    summary = check_agent_links(tell_me=not getattr(args, "no_notify", False))
    if args.json:
        json_print(summary)
        return 1 if summary["broken"] else 0
    if not summary["results"]:
        print("(no external agents linked)")
        return 0
    width = max(len(r["slug"]) for r in summary["results"])
    for result in summary["results"]:
        mark = _LINK_MARK[result["state"]]
        detail = "; ".join(result["reasons"]) or result["dir"]
        print(f"{result['slug']:<{width}}  {mark:<6}  {detail}")
    if summary["alerts"]:
        if getattr(args, "no_notify", False):
            print(f"{len(summary['alerts'])} change(s) — not sent by --no-notify")
        else:
            print(f"alerted: {summary['posted']}/{len(summary['alerts'])} change(s) handed to your notify command")
    return 1 if summary["broken"] else 0


def read_agent_standards() -> str:
    p = AGENT_PROTOCOL_DIR / "AGENT_STANDARDS.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def review_agent(slug: str, *, timeout: int = 300) -> Dict[str, Any]:
    """Behavioral judge: read the shared AGENT STANDARDS + this agent and reason about conformance.
    This is an LLM judge (the model reasons), NOT a hardcoded checklist. Returns {slug, verdict, text}."""
    d = agent_dir(slug)
    if not (d / "agent.yaml").exists():
        return {"slug": slug, "verdict": "ERROR", "text": f"agent.yaml missing for {slug}"}
    standards = read_agent_standards()
    if not standards:
        return {"slug": slug, "verdict": "ERROR", "text": "AGENT_STANDARDS.md missing"}
    parts = []
    for rel in ("AGENT.md", "agent.yaml", "custom.md"):
        fp = d / rel
        if fp.exists():
            parts.append(f"----- {rel} -----\n{fp.read_text(encoding='utf-8', errors='ignore')[:14000]}")
    agent_blob = "\n\n".join(parts)
    prompt = (
        "あなたは担当AIの『標準レビュア』です。下の共通 AGENT STANDARDS に照らして、対象エージェントが"
        "違反していないか、賢いレビュアとして中身を読んで判断してください（機械的チェックではない）。\n\n"
        "出力フォーマット（厳守）:\n"
        "1行目に `VERDICT: PASS` か `VERDICT: REVISE`。\n"
        "REVISE のときだけ、違反ごとに1行: `- [規則番号] 何が問題か（どこ）→ 最小の修正案`。\n"
        "本物の違反だけを挙げる（推測・些末は除く）。PASS ならそれ以上書かない。\n\n"
        f"===== 共通 AGENT STANDARDS =====\n{standards}\n\n"
        f"===== 対象エージェント: {slug} =====\n{agent_blob}\n"
    )
    result = run_with_router(prompt, mode="proper", prefer=None, cwd=d, timeout=timeout, write=False, web=False)
    text = (result.get("output_text") or "").strip()
    if not text:
        return {"slug": slug, "verdict": "ERROR",
                "text": f"judge returned no output (status={result.get('status')}); model/mode unavailable — try again"}
    if re.search(r"VERDICT:\s*PASS", text, re.I):
        verdict = "PASS"
    elif re.search(r"VERDICT:\s*REVISE", text, re.I):
        verdict = "REVISE"
    else:
        verdict = "UNKNOWN"
    return {"slug": slug, "verdict": verdict, "text": text}


def _agent_review(args: argparse.Namespace) -> int:
    if getattr(args, "all", False):
        slugs = iter_agent_slugs()
    elif args.slug:
        slugs = [args.slug]
    else:
        print("agent review: give a <slug> or --all", file=sys.stderr)
        return 2
    reviews, rc = [], 0
    for slug in slugs:
        r = review_agent(slug, timeout=args.timeout)
        reviews.append(r)
        if r["verdict"] != "PASS":
            rc = 1
        if not args.json:
            print(f"\n=== {slug}: {r['verdict']} ===")
            print(r["text"])
    if args.json:
        json_print({"reviews": reviews, "ok": rc == 0})
    return rc


def resolve_task(manifest: Dict[str, Any], name: str) -> Dict[str, Any]:
    cfg = dict(DEFAULT_TASKS.get(name, {}))
    declared = (manifest.get("tasks") or {}).get(name)
    if isinstance(declared, dict):
        cfg.update(declared)
    entry = cfg.get("entry")
    if entry:
        cfg["entry_path"] = agent_dir(manifest.get("slug", "")) / entry
    else:
        cfg["entry_path"] = AGENT_TASKS_DIR / f"{name}.md"
    return cfg


def read_task_procedure(manifest: Dict[str, Any], name: str) -> str:
    path = resolve_task(manifest, name)["entry_path"]
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def read_global_policy(kind: str) -> str:
    path = AGENT_PROTOCOL_DIR / f"{kind.upper()}_POLICY.md"
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def read_local_policy(slug: str, manifest: Dict[str, Any], kind: str) -> str:
    rel = (manifest.get("policies") or {}).get(kind)
    if not rel:
        return ""
    path = agent_dir(slug) / rel
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def read_agent_prompt(slug: str) -> str:
    path = agent_dir(slug) / "AGENT.md"
    if not path.exists():
        raise SystemExit(f"agent {slug} has no AGENT.md — build it first.")
    return path.read_text(encoding="utf-8").strip()


def extract_fenced(text: str) -> Optional[str]:
    match = FENCE_RE.search(text or "")
    return match.group(1).strip() if match else None


def read_target_prompt(args: argparse.Namespace, slug: str) -> Tuple[str, Optional[Path]]:
    """Return (prompt_text, writeback_path). The prompt to operate on is the agent's own
    AGENT.md (--self), a file (--input <path>), or piped stdin (--input - or a pipe)."""
    if getattr(args, "use_self", False):
        return read_agent_prompt(slug), agent_dir(slug) / "AGENT.md"
    src = getattr(args, "input", None)
    if src and src != "-":
        path = Path(src).expanduser()
        if not path.exists():
            raise SystemExit(f"input file not found: {path}")
        return path.read_text(encoding="utf-8"), None
    if src == "-" or not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data, None
    raise SystemExit("provide the prompt to operate on via --input <file>, --self, or piped stdin")


def _task_route(args: argparse.Namespace, task: Dict[str, Any], default_mode: str) -> Tuple[str, Optional[str]]:
    mode = getattr(args, "mode", None) or task.get("mode") or default_mode
    prefer = getattr(args, "prefer", None) or task.get("prefer")
    return mode, prefer


def _emit_task_output(args: argparse.Namespace, output: str, *, before: str, target_path: Optional[Path], label: str) -> None:
    if getattr(args, "json", False):
        json_print({"output": output})
    else:
        print(output)
    artifact = extract_fenced(output)
    if getattr(args, "diff", False):
        after = artifact if artifact is not None else output
        diff = "\n".join(
            difflib.unified_diff(
                before.splitlines(), after.splitlines(),
                fromfile=f"{label} (before)", tofile=f"{label} (after)", lineterm="",
            )
        )
        print("\n===== DIFF =====", file=sys.stderr)
        print(diff or "(no textual difference)", file=sys.stderr)
    if getattr(args, "write", False):
        if not getattr(args, "use_self", False) or target_path is None:
            print("[expert] --write only applies with --self (write back to the agent's own AGENT.md)", file=sys.stderr)
            return
        if artifact is None:
            print("[expert] --write skipped: no fenced artifact block found in output; save manually.", file=sys.stderr)
            return
        backup_dir = target_path.parent / ".versions"
        backup_dir.mkdir(exist_ok=True)
        stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
        (backup_dir / f"AGENT.{stamp}.md").write_text(before, encoding="utf-8")
        target_path.write_text(artifact + "\n", encoding="utf-8")
        manifest = load_agent_manifest(args.slug)
        manifest["version"] = int(manifest.get("version", 1)) + 1
        save_agent_manifest(args.slug, manifest)
        print(f"[expert] wrote {target_path} (backup in .versions/); version → {manifest['version']}", file=sys.stderr)


def _meta_index_rebuild() -> Tuple[Dict[str, Any], List[str]]:
    agents = []
    for slug, path in iter_agent_dirs(AGENTS_DIR):
        try:
            agents.append((slug, path, load_agent_manifest(slug)))
        except SystemExit:
            continue
    index = meta_agents.build_index(agents)
    issues = meta_agents.index_issues(index)
    if not issues:
        meta_agents.write_index(index)
    return index, issues


def _agent_meta_index(args: argparse.Namespace) -> int:
    """Compile every enabled `meta:` block into the file the per-prompt lookup hook reads."""
    index, issues = _meta_index_rebuild()
    if args.json:
        json_print({"ok": not issues, "issues": issues, "path": str(meta_agents.INDEX_PATH), **index})
        return 0 if not issues else 1
    if issues:
        for issue in issues:
            print(f"[expert] {issue}")
        return 1
    rows = index["agents"]
    print(f"[expert] {len(rows)} main agent(s) of {meta_agents.MAX_META} -> {meta_agents.INDEX_PATH}")
    for row in rows:
        print(f"  {row['slug']:<22} [{row['kind']}]  {row['summary']}")
    return 0


def _agent_load(args: argparse.Namespace) -> int:
    """Print what the calling chat reads to become this agent, and record that it did."""
    session = getattr(args, "session", None) or meta_agents.current_session()
    if args.none is not None:
        if not session:
            raise SystemExit("No chat session id in the environment; pass --session <id>")
        meta_agents.write_receipt(session, None, args.none)
        print("Recorded: no main agent fits this chat. The lookup reminder stops for this chat.")
        return 0
    if not args.slug:
        raise SystemExit('usage: expert.py load <slug>   |   expert.py load --none "<reason>"')
    slug = args.slug
    resolved = resolve_agent(slug)
    manifest = resolved.manifest
    if resolved.inherits:
        text = meta_agents.compose_load(slug, manifest, agent_dir(slug), files=resolved.files,
                                        agent_md=resolved.agent_md, chain=resolved.chain)
    else:
        text = meta_agents.compose_load(slug, manifest, agent_dir(slug))
    if session:
        meta_agents.write_receipt(session, slug)
    if args.json:
        json_print({"slug": slug, "session": session, "meta": bool(meta_agents.meta_block(manifest)), "text": text})
    else:
        print(text)
        if not session:
            print("(no chat session id in the environment: nothing recorded; pass --session <id> to record)")
    return 0


def _agent_fetch_prompt(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    if getattr(args, "composed", False):
        text = compose_agent_preamble(slug, manifest, include_refs=True)
    elif inherit.extends_of(manifest):
        text = resolve_agent(slug).agent_md  # parent AGENT.md + this agent's specialisation
    else:
        text = read_agent_prompt(slug)
    if args.json:
        json_print({"slug": slug, "prompt": text})
    else:
        print(text)
    return 0


def _task_failed(args: argparse.Namespace, result: Dict[str, Any]) -> int:
    if getattr(args, "json", False):
        json_print(result)
    print(explain_failure(result), file=sys.stderr)
    return 1


def _agent_edit(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    target_text, target_path = read_target_prompt(args, slug)
    task = resolve_task(manifest, "edit")
    context = (
        f"{read_task_procedure(manifest, 'edit')}\n\n"
        f"===== AGENT KNOWLEDGE (domain rules; apply only to the requested change) =====\n"
        f"{read_agent_prompt(slug)}\n\n"
        f"===== PROMPT TO EDIT (verbatim) =====\n{target_text}\n\n"
        f"===== EDIT INSTRUCTION =====\n{args.instruction}"
    )
    mode, prefer = _task_route(args, task, "proper")
    result = run_with_router(
        context, mode=mode, prefer=prefer, cwd=DEFAULT_CWD,
        timeout=args.timeout, force=args.force,
    )
    if result.get("status") != "ok":
        return _task_failed(args, result)
    _emit_task_output(args, result.get("output_text") or "", before=target_text, target_path=target_path, label=f"{slug} prompt")
    return 0


def _agent_shorten(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    target_text, target_path = read_target_prompt(args, slug)
    before_chars = len(target_text)
    task = resolve_task(manifest, "shorten")
    context = (
        f"{read_task_procedure(manifest, 'shorten')}\n\n"
        f"===== SHORTEN POLICY (global) =====\n{read_global_policy('shorten')}\n\n"
        f"===== LOCAL SHORTEN CRITERIA =====\n{read_local_policy(slug, manifest, 'shorten') or '(no local shorten criteria declared)'}\n\n"
        f"===== AGENT KNOWLEDGE =====\n{read_agent_prompt(slug)}\n\n"
        f"===== ARTIFACT TO SHORTEN (current 文字数: {before_chars}) =====\n{target_text}\n\n"
        f"===== TARGET =====\nShorten to at or under {args.max} 文字."
    )
    mode, prefer = _task_route(args, task, "proper")
    result = run_with_router(
        context, mode=mode, prefer=prefer, cwd=DEFAULT_CWD,
        timeout=args.timeout, force=args.force,
    )
    if result.get("status") != "ok":
        return _task_failed(args, result)
    output = result.get("output_text") or ""
    artifact = extract_fenced(output) or output
    if not args.json:
        print(f"[expert] 文字数: {before_chars} → {len(artifact)} (target {args.max})", file=sys.stderr)
    _emit_task_output(args, output, before=target_text, target_path=target_path, label=f"{slug} prompt")
    return 0


def _agent_research(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    dest = agent_dir(slug)
    task = resolve_task(manifest, "research")
    refs = [p.name for p in sorted((dest / "references").glob("*")) if p.name != ".gitkeep"]
    context = (
        f"{read_task_procedure(manifest, 'research')}\n\n"
        f"===== RESEARCH POLICY (global) =====\n{read_global_policy('research')}\n\n"
        f"===== LOCAL RESEARCH CRITERIA =====\n{read_local_policy(slug, manifest, 'research') or '(no local research criteria declared)'}\n\n"
        f"===== AGENT KNOWLEDGE =====\n{read_agent_prompt(slug)}\n\n"
        f"===== ALREADY CAPTURED (do not duplicate) =====\n"
        f"references/: {', '.join(refs) or '(none)'}\n"
        f"sources: {json.dumps(manifest.get('sources') or [], ensure_ascii=False)}\n\n"
        f"Agent folder (write captures into its references/): {dest}\n"
        f"Manifest to append sources[] to: {dest / 'agent.yaml'}\n\n"
        f"===== RESEARCH TOPIC / WHAT TO FIND =====\n{args.topic}\n"
        f"Accept at most {args.max_sources} new source(s)."
    )
    mode, prefer = _task_route(args, task, "deep")
    result = run_with_router(
        context, mode=mode, prefer=prefer, cwd=dest,
        timeout=args.timeout, force=args.force, web=True, write=True,
    )
    if args.json:
        json_print(result)
    else:
        print(result.get("output_text") or result.get("partial_text") or "")
        if result.get("status") != "ok":
            print(explain_failure(result), file=sys.stderr)
    return 0 if result.get("status") == "ok" else 1


def _agent_tasks(args: argparse.Namespace) -> int:
    slug = args.slug
    manifest = load_agent_manifest(slug)
    names = sorted(set(DEFAULT_TASKS) | set((manifest.get("tasks") or {}).keys()))
    rows = []
    for name in names:
        cfg = resolve_task(manifest, name)
        rows.append(
            {
                "task": name,
                "mode": cfg.get("mode"),
                "prefer": cfg.get("prefer"),
                "web": bool(cfg.get("web", False)),
                "procedure": str(cfg["entry_path"]) if cfg["entry_path"].exists() else "(missing)",
            }
        )
    if args.json:
        json_print(rows)
        return 0
    for row in rows:
        extra = f" prefer={row['prefer']}" if row["prefer"] else ""
        extra += " web" if row["web"] else ""
        print(f"{row['task']:<9} mode={row['mode']}{extra}  ← {row['procedure']}")
    return 0


def _link_alert_text(result: Dict[str, Any], previous_state: Optional[str]) -> str:
    """One line per linked agent whose health just changed. Written for the phone: what
    changed, whether the agent still runs, and the exact command that resolves it."""
    slug, dest = result["slug"], result["dir"]
    reasons = "; ".join(result["reasons"]) or "unknown"
    if result["state"] == LINK_BROKEN:
        return (
            f"linked agent *{slug}* is BROKEN — {reasons}.\n"
            f"> {dest}\n"
            f"It cannot run until it is pointed somewhere real.\n"
            f"re-link: `expert.py link <path> --as {slug}` · forget it: `expert.py unlink {slug}`"
        )
    if result["state"] == LINK_WARN:
        return (
            f"linked agent *{slug}* needs attention — {reasons}.\n"
            f"> {dest}\n"
            f"It still runs; its history is what is at risk."
        )
    was = f" (was {previous_state})" if previous_state else ""
    return f"linked agent *{slug}* is healthy again{was}."


def check_agent_links(*, tell_me: bool = True) -> Dict[str, Any]:
    """Grade every externally linked agent and alert on CHANGE, not on state.

    Edge-triggered for the same reason provider health is: this runs daily, and an alert that
    repeats every morning stops being read long before the link gets fixed. A newly linked agent
    that is already healthy is not announced — only trouble, and recovery from it.
    """
    results = check_links()
    stored = _read_json_state(AGENT_LINKS_STATE, {}) or {}
    previous = stored.get("agents") or {}

    alerts: List[Dict[str, str]] = []
    current: Dict[str, Any] = {}
    for result in results:
        slug = result["slug"]
        before = previous.get(slug) or {}
        before_state = before.get("state")
        changed = (before_state != result["state"]
                   or list(before.get("reasons") or []) != list(result["reasons"]))
        first_sighting = not before
        if changed and not (first_sighting and result["state"] == LINK_OK):
            alerts.append({"slug": slug, "state": result["state"],
                           "text": _link_alert_text(result, before_state)})
        current[slug] = {
            "state": result["state"],
            "reasons": result["reasons"],
            "dir": result["dir"],
            "since": iso_now() if before_state != result["state"] else (before.get("since") or iso_now()),
        }

    _write_json_state(AGENT_LINKS_STATE, {"updated_at": iso_now(), "agents": current})

    posted = 0
    if tell_me:
        for alert in alerts:
            if settings.notify(alert["text"]):
                posted += 1
    return {
        "results": results,
        "alerts": [{"slug": a["slug"], "state": a["state"]} for a in alerts],
        "posted": posted,
        "broken": sorted(r["slug"] for r in results if r["state"] == LINK_BROKEN),
        "warn": sorted(r["slug"] for r in results if r["state"] == LINK_WARN),
    }
