#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import stat
import tempfile
from datetime import datetime
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
KIT = HERE.parent
sys.path[:0] = [str(HERE), str(KIT / "recall")]

import kit_config  # noqa: E402
import meta_agents  # noqa: E402
from kit_config import CLAUDE_HOME, CODEX_HOME, DATA_DIR, HOME, REGISTRY_PATH  # noqa: E402

tomllib: Any = None
try:
    import tomllib  # type: ignore[attr-defined]
except ModuleNotFoundError:  # pragma: no cover
    # Python 3.10 and older: tomli if it is there, or the copy that comes with pip
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        try:
            from pip._vendor import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            pass


ROOT = REGISTRY_PATH.parent
TOOLS_JSON = HERE / "tools.json"
GENERATED_ROOT = ROOT / "generated"
BOOTSTRAP_PATH = GENERATED_ROOT / "bootstrap.md"
BOOTSTRAP_EXTRA = ROOT / "bootstrap.md"          # 自分で書き足したい案内（なくてよい）
SESSION_ORCHESTRATION_POLICY = ROOT / "session-policy.md"   # 進め方の決まり（なくてよい）
CODEX_GLOBAL_AGENTS = CODEX_HOME / "AGENTS.md"
CLAUDE_GLOBAL_INSTRUCTIONS = CLAUDE_HOME / "CLAUDE.md"
CLAUDE_GENERATED_PATH = GENERATED_ROOT / "claude" / ".mcp.json"
CODEX_GENERATED_PATH = GENERATED_ROOT / "codex" / "mcp_servers.toml"
CLAUDE_USER_CONFIG = (CLAUDE_HOME if os.environ.get("CLAUDE_CONFIG_DIR") else HOME) / ".claude.json"
GEMINI_HOME = HOME / ".gemini"                   # Antigravity CLI (agy) を使う人だけ
AGY_GLOBAL_INSTRUCTIONS = GEMINI_HOME / "GEMINI.md"
AGY_RULES_DIR = GEMINI_HOME / "config" / "rules"
AGY_MCP_CONFIG = GEMINI_HOME / "config" / "mcp_config.json"
AGY_RULE_MAX_BYTES = 22000  # agy truncates a rule file at 24,000 bytes; keep headroom
CODEX_USER_CONFIG = CODEX_HOME / "config.toml"
CLAUDE_HOOKS_CONFIG = CLAUDE_HOME / "settings.json"
CLAUDE_HOOKS_GENERATED_PATH = GENERATED_ROOT / "claude" / "hooks.json"
CODEX_HOOKS_GENERATED_PATH = GENERATED_ROOT / "codex" / "hooks.toml"
DEFAULT_LOCATIONS = {
    "backups_root": str(DATA_DIR / "backups"),
    "manifests_root": str(DATA_DIR / "backups" / "manifests"),
    "generated_docs_root": str(ROOT),
    "projects_root": str(HOME / "Developer"),
}

MANAGED_TOOLS_BEGIN = "<!-- BEGIN GENERATED LOCAL CLI TOOLS -->"
MANAGED_TOOLS_END = "<!-- END GENERATED LOCAL CLI TOOLS -->"
MANAGED_AGENTS_BEGIN = "<!-- BEGIN GENERATED AGENTS -->"
MANAGED_AGENTS_END = "<!-- END GENERATED AGENTS -->"
CODEX_MCP_BEGIN = "# BEGIN ONE-CHAT-KIT MANAGED MCP SERVERS"
CODEX_MCP_END = "# END ONE-CHAT-KIT MANAGED MCP SERVERS"
CODEX_HOOKS_BEGIN = "# BEGIN ONE-CHAT-KIT MANAGED HOOKS"
CODEX_HOOKS_END = "# END ONE-CHAT-KIT MANAGED HOOKS"
SHARED_BRIDGE_BEGIN = "<!-- BEGIN ONE-CHAT-KIT SHARED BRIDGE -->"
SHARED_BRIDGE_END = "<!-- END ONE-CHAT-KIT SHARED BRIDGE -->"
CLAUDE_BRIDGE_BEGIN = "<!-- BEGIN ONE-CHAT-KIT CLAUDE BRIDGE -->"
CLAUDE_BRIDGE_END = "<!-- END ONE-CHAT-KIT CLAUDE BRIDGE -->"
CLAUDE_GLOBAL_BOOTSTRAP_BEGIN = "<!-- BEGIN ONE-CHAT-KIT CLAUDE GLOBAL BOOTSTRAP -->"
CLAUDE_GLOBAL_BOOTSTRAP_END = "<!-- END ONE-CHAT-KIT CLAUDE GLOBAL BOOTSTRAP -->"
SESSION_POLICY_BEGIN = "<!-- BEGIN ONE-CHAT-KIT SESSION POLICY -->"
SESSION_POLICY_END = "<!-- END ONE-CHAT-KIT SESSION POLICY -->"

def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


SECTIONS = ("tools", "skills", "systems", "repos", "mcp_servers", "services", "workflows", "hooks")


def load_registry() -> dict[str, Any]:
    """The reader's own registry (~/.config/one-chat-kit/registry.json) plus the kit's tools.json."""
    data = kit_config.load_registry()
    data.setdefault("version", 1)
    data.setdefault("meta", {})
    data["locations"] = {**DEFAULT_LOCATIONS, **(data.get("locations") or {})}
    data.setdefault("tool_collections", {"local_bin": {"path": str(HOME / "bin")}})
    for section in SECTIONS:
        if not isinstance(data.setdefault(section, []), list):
            raise SystemExit(f"Registry section is not a list: {section}")
    known = {tool.get("id") for tool in data["tools"]}
    data["tools"] = data["tools"] + [entry for entry in kit_tools() if entry["id"] not in known]
    return data


def kit_tools() -> list[dict[str, Any]]:
    """tools.json, the short list that ships with the kit, in registry form."""
    return [short_entry(tool["name"], tool["what"], tool["when"], tool["run"]) for tool in json.loads(TOOLS_JSON.read_text(encoding="utf-8"))]


def short_entry(name: str, what: str, when: str, run: str, **more: Any) -> dict[str, Any]:
    return {"id": name, "type": "cli", "status": "active", "command": name, "summary": what, "use_when": [when], "usage": run, **more}


def save_registry(data: dict[str, Any]) -> None:
    data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
    kit_config.write_data(REGISTRY_PATH, data)


def keep_original(path: Path) -> None:
    saved = path.with_name(path.name + ".before-kit")
    if path.exists() and not saved.exists():
        shutil.copy2(path, saved)


def registry_locations(registry: dict[str, Any]) -> dict[str, Path]:
    loc = registry.get("locations", {})
    return {
        "backups_root": Path(loc["backups_root"]),
        "manifests_root": Path(loc["manifests_root"]),
        "generated_docs_root": Path(loc["generated_docs_root"]),
    }


def snapshot_excludes() -> dict[Path, tuple[str, ...]]:
    # 会話の記録とログイン情報は入れない
    return {
        CODEX_HOME: (".tmp", "archived_sessions", "auth.json", "cache", "generated_images", "logs_*.sqlite*", "sessions", "shell_snapshots", "tmp", "log"),
        CLAUDE_HOME: (".credentials.json", "backups", "cache", "debug", "projects", "sessions", "shell-snapshots", "telemetry"),
    }


def required_target_sources() -> list[Path]:
    extra = (load_registry().get("backup") or {}).get("extra") or []
    return [CLAUDE_HOME, CLAUDE_USER_CONFIG, CODEX_HOME, ROOT, *(Path(str(item)).expanduser() for item in extra)]


def snapshot_target(snapshot_dir: Path, src: Path) -> Path:
    names = {CLAUDE_HOME: "claude-home", CLAUDE_USER_CONFIG: "claude.json", CODEX_HOME: "codex-home", ROOT: "one-chat-kit"}
    return snapshot_dir / names.get(src, src.name)


def copy_path(src: Path, dst: Path) -> None:
    if src.is_dir():
        excludes = snapshot_excludes().get(src, ())
        ignore = shutil.ignore_patterns(*excludes) if excludes else None
        shutil.copytree(src, dst, dirs_exist_ok=False, ignore=ignore, symlinks=True, ignore_dangling_symlinks=True)
    else:
        ensure_dir(dst.parent)
        shutil.copy2(src, dst)


def run_backup(prefix: str = "settings") -> tuple[Path, Path]:
    registry = load_registry()
    locations = registry_locations(registry)
    backups_root = locations["backups_root"]
    manifests_root = locations["manifests_root"]
    ensure_dir(backups_root)
    ensure_dir(manifests_root)

    stamp = timestamp()
    snapshot_dir = backups_root / f"{prefix}_{stamp}"
    manifest_path = manifests_root / f"backup_{stamp}.txt"
    ensure_dir(snapshot_dir)

    included: list[str] = []
    missing: list[str] = []
    for src in required_target_sources():
        if not src.exists():
            missing.append(str(src))
            continue
        included.append(str(src))
        copy_path(src, snapshot_target(snapshot_dir, src))

    with manifest_path.open("w", encoding="utf-8") as fh:
        fh.write(f"backup_time={stamp}\n")
        fh.write(f"snapshot_dir={snapshot_dir}\n")
        for item in included:
            fh.write(f"included={item}\n")
            excludes = snapshot_excludes().get(Path(item), ())
            for pattern in excludes:
                fh.write(f"excluded={item}/{pattern}\n")
        for item in missing:
            fh.write(f"missing={item}\n")

    return snapshot_dir, manifest_path


def active_entries(registry: dict[str, Any], section: str) -> list[dict[str, Any]]:
    return [entry for entry in registry.get(section, []) or [] if entry.get("status", "active") != "archived"]


def managed_mcp_servers(registry: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in registry.get("mcp_servers", []) or [] if entry.get("status") == "active"]


def global_mcp_servers(registry: dict[str, Any]) -> list[dict[str, Any]]:
    """Managed MCP servers eligible for global config (~/.claude.json, ~/.codex/config.toml,
    generated/). Entries with scope: project are project-local only — they live in
    their own project's .mcp.json (see the entry's `mcp_json` field) and must never be
    written into a global/shared config."""
    return [entry for entry in managed_mcp_servers(registry) if entry.get("scope") != "project"]


def managed_hooks(registry: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in registry.get("hooks", []) or [] if entry.get("status") == "active"]


def validate_registry(registry: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    warnings: list[str] = []

    for key in ["version", "meta", "locations", "tools", "skills", "systems", "repos", "mcp_servers"]:
        if key not in registry:
            errors.append(f"Missing top-level key: {key}")

    ids: set[str] = set()
    for section in ["tools", "skills", "systems", "repos", "mcp_servers", "services", "workflows", "hooks"]:
        for entry in registry.get(section, []) or []:
            entry_id = entry.get("id")
            if not entry_id:
                errors.append(f"{section}: entry missing id")
                continue
            if entry_id in ids:
                errors.append(f"Duplicate id: {entry_id}")
            ids.add(entry_id)

    try:
        locations = registry_locations(registry)
    except KeyError as exc:
        errors.append(f"Missing location key: {exc}")
        locations = {}

    for name, path in locations.items():
        if not path.exists() and str(path) != DEFAULT_LOCATIONS[name]:  # the default ones are made when first needed
            warnings.append(f"Path missing for {name}: {path}")

    for tool in registry.get("tools", []) or []:
        if tool.get("status") == "active":
            tool_path = tool.get("path")
            if tool_path and not Path(tool_path).expanduser().exists():
                errors.append(f"Active tool path missing: {tool['id']} -> {tool_path}")
            if not tool.get("use_when"):
                warnings.append(f"Tool missing use_when: {tool['id']}")

    for skill in registry.get("skills", []) or []:
        if skill.get("status") == "active":
            skill_path = skill.get("path")
            installed_path = skill.get("installed_path")
            if not skill_path:
                errors.append(f"Active skill missing path: {skill['id']}")
            elif not Path(skill_path).exists():
                errors.append(f"Active skill path missing: {skill['id']} -> {skill_path}")
            elif not (Path(skill_path) / "SKILL.md").exists():
                errors.append(f"Active skill missing SKILL.md: {skill['id']} -> {skill_path}")
            if installed_path and not Path(installed_path).exists():
                errors.append(f"Active skill installed path missing: {skill['id']} -> {installed_path}")
            if not skill.get("intent_keywords"):
                warnings.append(f"Skill missing intent_keywords: {skill['id']}")

    for system in registry.get("systems", []) or []:
        repo_path = system.get("repo_path")
        if repo_path and not Path(repo_path).exists():
            warnings.append(f"System repo path missing: {system['id']} -> {repo_path}")

    for repo in registry.get("repos", []) or []:
        repo_path = repo.get("repo_path")
        if repo_path and not Path(repo_path).exists():
            warnings.append(f"Repo path missing: {repo['id']} -> {repo_path}")

    for server in managed_mcp_servers(registry):
        if server.get("transport", "stdio") != "stdio":
            warnings.append(f"MCP transport not yet fully projected by sync: {server['id']}")
            continue
        if not server.get("command"):
            errors.append(f"Active MCP missing command: {server['id']}")
        if "args" not in server:
            errors.append(f"Active MCP missing args: {server['id']}")

    for hook in managed_hooks(registry):
        if not hook.get("command"):
            errors.append(f"Active hook missing command: {hook['id']}")
        elif not shutil.which(os.path.expanduser(shlex.split(hook["command"])[0])):  # "session-status hook": check the executable, not its args
            errors.append(f"Active hook command missing: {hook['id']} -> {hook['command']}")
        if not hook.get("claude") and not hook.get("codex"):
            errors.append(f"Active hook has no claude/codex target: {hook['id']}")
        for target_name in ("claude", "codex"):
            target = hook.get(target_name)
            if target and not target.get("event"):
                errors.append(f"Hook {hook['id']} {target_name} target missing event")

    return errors + [f"WARNING: {w}" for w in warnings]


def format_list_block(items: list[str], indent: str = "  ") -> list[str]:
    return [f"{indent}- {item}" for item in items]


def generate_systems_md(registry: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# SYSTEMS.md — Cross-Project System Map")
    lines.append("")
    lines.append("This file is generated from the registry (registry.json) by `toolbox.py sync`.")
    lines.append("It is the high-level routing map for shared systems and important tools.")
    lines.append("")
    lines.append("## How To Use This Map")
    lines.append("")
    lines.append("1. Identify the named system or tool here.")
    lines.append("2. Prefer the local repo or script path if present.")
    lines.append("3. Use `TOOLS.md` for operational access details.")
    lines.append("")
    lines.append("## Systems")
    lines.append("")
    for system in active_entries(registry, "systems"):
        names = system.get("names", [])
        title = names[0] if names else system["id"]
        lines.append(f"### {title}")
        if names:
            lines.append("- Names: " + ", ".join(f"`{name}`" for name in names))
        if system.get("repo_path"):
            lines.append(f"- Local repo: `{system['repo_path']}`")
        if system.get("github"):
            lines.append("- GitHub: " + ", ".join(f"`{g}`" for g in system["github"]))
        if system.get("summary"):
            lines.append(f"- Purpose: {system['summary']}")
        docs = system.get("docs") or []
        if docs:
            lines.append("- Important docs:")
            lines.extend(format_list_block(docs))
        related_tools = system.get("related_tools") or []
        if related_tools:
            lines.append("- Related tools: " + ", ".join(f"`{name}`" for name in related_tools))
        lines.append("")

    workflows = active_entries(registry, "workflows")
    if workflows:
        lines.append("## Workflows")
        lines.append("")
        for workflow in workflows:
            title = workflow.get("name") or workflow["id"]
            lines.append(f"### {title}")
            aliases = workflow.get("aliases") or []
            if aliases:
                lines.append("- Aliases: " + ", ".join(f"`{alias}`" for alias in aliases))
            triggers = workflow.get("trigger_phrases") or []
            if triggers:
                lines.append("- Trigger phrases: " + ", ".join(f"`{trigger}`" for trigger in triggers))
            intent_keywords = workflow.get("intent_keywords") or []
            if intent_keywords:
                lines.append("- Intent keywords: " + ", ".join(f"`{keyword}`" for keyword in intent_keywords))
            if workflow.get("repo_path"):
                lines.append(f"- Local repo: `{workflow['repo_path']}`")
            if workflow.get("prompt_path"):
                lines.append(f"- Prompt: `{workflow['prompt_path']}`")
            if workflow.get("project_root"):
                lines.append(f"- Default project root: `{workflow['project_root']}`")
            if workflow.get("summary"):
                lines.append(f"- Purpose: {workflow['summary']}")
            lines.append("")

    skills = active_entries(registry, "skills")
    if skills:
        lines.append("## Skills")
        lines.append("")
        for skill in skills:
            names = skill.get("names", [])
            title = names[0] if names else skill["id"]
            lines.append(f"### {title}")
            if names:
                lines.append("- Names: " + ", ".join(f"`{name}`" for name in names))
            if skill.get("path"):
                lines.append(f"- Source path: `{skill['path']}`")
            if skill.get("installed_path"):
                lines.append(f"- Installed path: `{skill['installed_path']}`")
            intent_keywords = skill.get("intent_keywords") or []
            if intent_keywords:
                lines.append("- Intent keywords: " + ", ".join(f"`{keyword}`" for keyword in intent_keywords))
            if skill.get("summary"):
                lines.append(f"- Purpose: {skill['summary']}")
            docs = skill.get("docs") or []
            if docs:
                lines.append("- Important docs:")
                lines.extend(format_list_block(docs))
            related_skills = skill.get("related_skills") or []
            if related_skills:
                lines.append("- Related skills: " + ", ".join(f"`{name}`" for name in related_skills))
            lines.append("")

    lines.append("## Local CLI Tools")
    lines.append("")
    for tool in active_entries(registry, "tools"):
        title = tool.get("command") or tool["id"]
        lines.append(f"### {title}")
        aliases = tool.get("aliases") or []
        if aliases:
            lines.append("- Aliases: " + ", ".join(f"`{alias}`" for alias in aliases))
        if tool.get("summary"):
            lines.append(f"- Purpose: {tool['summary']}")
        if tool.get("path"):
            lines.append(f"- Path: `{tool['path']}`")
        if tool.get("usage"):
            lines.append(f"- Run: `{tool['usage'].replace('{kit}', str(KIT))}`")
        use_when = tool.get("use_when") or []
        if use_when:
            lines.append("- Use when:")
            lines.extend(format_list_block(use_when))
        lines.append(f"- Risk level: `{tool.get('risk_level', 'unknown')}`")
        lines.append(f"- Promoted to MCP: `{str(bool(tool.get('promote_to_mcp'))).lower()}`")
        lines.append("")

    lines.append("## Agents")
    lines.append("")
    lines.extend(render_agents(discover_agents(registry)))

    return "\n".join(lines).rstrip() + "\n"


def discover_agents(registry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every agent, for the generated lists. Private ones (visibility: private) are left out of them."""
    return [
        {**manifest, "slug": slug, "_dir": str(dest)}
        for slug, dest, manifest in meta_agents.discover(registry)
        if manifest.get("status") != "archived" and manifest.get("visibility") != "private"
    ]


def render_agents(agents: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    lines.append("Read from `experts/people/*.md` and `~/.config/one-chat-kit/agents/*/agent.json` at sync time.")
    lines.append("The always-live list is `toolbox.py agents`.")
    lines.append("")
    if not agents:
        lines.append('_(no agents yet — create one with `experts/expert.py new <name> "<job>"`)_')
        return lines
    metas = [a for a in agents if isinstance(a.get("meta"), dict) and a["meta"].get("enabled") is True]
    if metas:
        lines.append("### Main agents (メタ)")
        lines.append("")
        lines.append("The small opt-in set a chat loads and becomes for a major kind of work (`meta:` block in")
        lines.append("`agent.json`). The lookup hook names the matching one; load it with `toolbox.py load <slug>`.")
        lines.append("")
        for agent in metas:
            block = agent["meta"]
            lines.append(f"- `{agent.get('slug')}` ({block.get('kind')}): {block.get('summary') or agent.get('name')}")
        lines.append("")
    for agent in agents:
        slug = agent.get("slug")
        lines.append(f"### `{slug}`")
        if agent.get("name"):
            lines.append(f"- Name: {agent['name']}")
        if agent.get("purpose"):
            lines.append(f"- Purpose: {agent['purpose']}")
        lines.append(f"- Load: `toolbox.py load {slug}`")
        aliases = agent.get("aliases") or []
        if aliases:
            lines.append("- Aliases: " + ", ".join(f"`{alias}`" for alias in aliases))
        intent = agent.get("intent_keywords") or []
        if intent:
            lines.append("- Intent keywords: " + ", ".join(f"`{keyword}`" for keyword in intent))
        if agent.get("_dir"):
            lines.append(f"- Path: `{agent['_dir']}`")
        lines.append("")
    return lines


def generate_agents_section(registry: dict[str, Any]) -> str:
    lines: list[str] = [MANAGED_AGENTS_BEGIN, "## Generated Agents", ""]
    lines.extend(render_agents(discover_agents(registry)))
    lines.append(MANAGED_AGENTS_END)
    return "\n".join(lines)


def generate_cli_tools_section(registry: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(MANAGED_TOOLS_BEGIN)
    lines.append("## Generated Local CLI Tools")
    lines.append("")
    lines.append("This section is generated from the registry (registry.json) by `toolbox.py sync`.")
    lines.append("")
    for tool in active_entries(registry, "tools"):
        command = tool.get("command") or tool["id"]
        lines.append(f"### `{command}`")
        if tool.get("summary"):
            lines.append(f"- Purpose: {tool['summary']}")
        if tool.get("path"):
            lines.append(f"- Path: `{tool['path']}`")
        if tool.get("usage"):
            lines.append(f"- Run: `{tool['usage'].replace('{kit}', str(KIT))}`")
        aliases = tool.get("aliases") or []
        if aliases:
            lines.append("- Aliases: " + ", ".join(f"`{alias}`" for alias in aliases))
        use_when = tool.get("use_when") or []
        if use_when:
            lines.append("- Use when:")
            lines.extend(format_list_block(use_when))
        lines.append(f"- Risk level: `{tool.get('risk_level', 'unknown')}`")
        lines.append(f"- MCP promotion: `{str(bool(tool.get('promote_to_mcp'))).lower()}`")
        lines.append("")
    lines.append(MANAGED_TOOLS_END)
    return "\n".join(lines)


def upsert_managed_section(path: Path, begin: str, end: str, replacement: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else "# TOOLS.md\n"
    if begin in text and end in text:
        start = text.index(begin)
        finish = text.index(end) + len(end)
        new_text = text[:start] + replacement + text[finish:]
    else:
        if not text.endswith("\n"):
            text += "\n"
        new_text = text + "\n" + replacement + "\n"
    path.write_text(new_text, encoding="utf-8")


def prepend_or_replace_managed_section(path: Path, begin: str, end: str, replacement: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if begin in text and end in text:
        start = text.index(begin)
        finish = text.index(end) + len(end)
        new_text = text[:start] + replacement + text[finish:]
    else:
        if text:
            new_text = replacement.rstrip() + "\n\n" + text.lstrip()
        else:
            new_text = replacement.rstrip() + "\n"
    path.write_text(new_text, encoding="utf-8")


def shared_bootstrap_text() -> str:
    """The lookup rules every chat reads: where to look, never the contents themselves."""
    box = f"python3 {shlex.quote(str(HERE / 'toolbox.py'))}"
    recall = f"python3 {shlex.quote(str(KIT / 'recall' / 'recall.py'))}"
    lines = [
        "# 共通の案内",
        "",
        f"- 使えるCLI、スキル、仕事の仕組みの一覧は `{ROOT / 'SYSTEMS.md'}` と `{ROOT / 'TOOLS.md'}`。元は `{REGISTRY_PATH}` の1か所だけ。",
        f"- 道具があるか分からないときは、作る前に `{box} find <言葉>` で探す。一覧を最初から全部読まない。",
        f"- 前にした仕事、人や会社や企画の名前、前に決めたことが出てきたら、始める前に `{recall} search <言葉>` で確かめる。",
        "  - 新しい仕組みを作る前、道具や作り方を選ぶ前、かかる時間を見積もる前にも、前の例を探す。",
        "  - 一言で終わる用事では、探さなくてよい。",
        f"- 仕事の種類に合う主担当がいるときは、始める前に `{box} load <名前>` を実行し、出てきた説明を全部読んで、その担当として進める。",
        f"- 新しいCLIや仕組みを作ったら、`{box} add` で一覧に足す。足すまでは、ほかのチャットから見つからない。",
        "- 道具が使えないと言う前に、いまのチャットで本当に使えないか確かめる。",
    ]
    if BOOTSTRAP_EXTRA.exists():
        lines += ["", BOOTSTRAP_EXTRA.read_text(encoding="utf-8").strip()]
    return "\n".join([*lines, ""])


def session_policy_section() -> str:
    """Full runtime policy, kept separate from the lookup-only bootstrap."""
    if not SESSION_ORCHESTRATION_POLICY.exists():
        return ""
    return "\n".join([SESSION_POLICY_BEGIN, SESSION_ORCHESTRATION_POLICY.read_text(encoding="utf-8").strip(), SESSION_POLICY_END])


def shared_bridge_section() -> str:
    return "\n".join(
        [
            SHARED_BRIDGE_BEGIN,
            shared_bootstrap_text(),
            SHARED_BRIDGE_END,
        ]
    )


def repo_claude_shim_text() -> str:
    return "\n".join(
        [
            CLAUDE_BRIDGE_BEGIN,
            shared_bootstrap_text(),
            CLAUDE_BRIDGE_END,
        ]
    )


def repo_bridge_targets(registry: dict[str, Any]) -> list[Path]:
    targets: set[Path] = set()
    for section in ("systems", "repos"):
        for entry in active_entries(registry, section):
            if entry.get("inject_shared_bridge") is not True:  # other people may share the repo: opt in
                continue
            repo_path = entry.get("repo_path")
            if not repo_path:
                continue
            path = Path(repo_path).expanduser()
            if not path.exists():
                continue
            resolved = path.resolve()
            if resolved == ROOT.resolve():
                continue
            targets.add(resolved)
    return sorted(targets)


def split_policy_for_agy(policy: str, max_bytes: int = AGY_RULE_MAX_BYTES) -> list[str]:
    """Split the session policy on `## ` headings into chunks that each fit one agy rule file."""
    sections: list[str] = []
    current: list[str] = []
    for line in policy.strip().splitlines():
        if line.startswith("## ") and current:
            sections.append("\n".join(current).rstrip() + "\n")
            current = []
        current.append(line)
    if current:
        sections.append("\n".join(current).rstrip() + "\n")
    chunks: list[str] = []
    for section in sections:
        if len(section.encode("utf-8")) > max_bytes:
            raise SystemExit(f"Session policy section is over {max_bytes} bytes and cannot fit one agy rule file: {section[:60]!r}")
        if chunks and len((chunks[-1] + "\n" + section).encode("utf-8")) <= max_bytes:
            chunks[-1] = chunks[-1] + "\n" + section
        else:
            chunks.append(section)
    return chunks


def write_agy_bridge_files(bootstrap: str) -> list[Path]:
    """Gemini agent (Antigravity CLI `agy`): global GEMINI.md, always-on rules, skills.json."""
    ensure_dir(AGY_RULES_DIR)
    keep_original(AGY_GLOBAL_INSTRUCTIONS)
    prepend_or_replace_managed_section(
        AGY_GLOBAL_INSTRUCTIONS, SHARED_BRIDGE_BEGIN, SHARED_BRIDGE_END, "\n".join([SHARED_BRIDGE_BEGIN, bootstrap.strip(), SHARED_BRIDGE_END])
    )
    written = [AGY_GLOBAL_INSTRUCTIONS]
    chunks = split_policy_for_agy(SESSION_ORCHESTRATION_POLICY.read_text(encoding="utf-8")) if SESSION_ORCHESTRATION_POLICY.exists() else []
    for stale in AGY_RULES_DIR.glob("one-chat-kit-policy-*.md"):
        os.remove(stale)
    for index, chunk in enumerate(chunks, start=1):
        rule = AGY_RULES_DIR / f"one-chat-kit-policy-{index}.md"
        rule.write_text(f"---\ntrigger: always_on\n---\n\n{chunk}", encoding="utf-8")
        written.append(rule)
    return written


def write_bridge_files(registry: dict[str, Any]) -> list[Path]:
    """Put the lookup rules into the files Claude and Codex read in every chat. Only the part between
    our own markers is ever replaced; the file as it was is kept once as <name>.before-kit."""
    generated: list[Path] = []
    bootstrap = shared_bootstrap_text()
    runtime_policy = session_policy_section()
    BOOTSTRAP_PATH.write_text(bootstrap, encoding="utf-8")
    generated.append(BOOTSTRAP_PATH)
    for path in (CLAUDE_GLOBAL_INSTRUCTIONS, CODEX_GLOBAL_AGENTS):
        if not path.parent.is_dir():
            continue
        keep_original(path)
        if runtime_policy:
            prepend_or_replace_managed_section(path, SESSION_POLICY_BEGIN, SESSION_POLICY_END, runtime_policy)
        prepend_or_replace_managed_section(
            path,
            CLAUDE_GLOBAL_BOOTSTRAP_BEGIN,
            CLAUDE_GLOBAL_BOOTSTRAP_END,
            "\n".join([CLAUDE_GLOBAL_BOOTSTRAP_BEGIN, bootstrap.strip(), CLAUDE_GLOBAL_BOOTSTRAP_END]),
        )
        generated.append(path)
    if AGY_MCP_CONFIG.parent.is_dir():
        generated.extend(write_agy_bridge_files(bootstrap))

    shared_section = shared_bridge_section()
    for repo_path in repo_bridge_targets(registry):
        for path, begin, end, section in (
            (repo_path / "AGENTS.md", SHARED_BRIDGE_BEGIN, SHARED_BRIDGE_END, shared_section),
            (repo_path / "CLAUDE.md", CLAUDE_BRIDGE_BEGIN, CLAUDE_BRIDGE_END, repo_claude_shim_text()),
        ):
            prepend_or_replace_managed_section(path, begin, end, section)
            generated.append(path)
    return generated


def escape_toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def toml_array(values: list[str]) -> str:
    return "[" + ", ".join(escape_toml_string(value) for value in values) + "]"


PLACEHOLDER_ENV_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

ResolveEnvFn = Callable[[str, dict[str, Any]], dict[str, Any]]


def resolve_secret_env(env: dict[str, Any], existing_env: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """Resolve ${VAR} placeholders in an MCP server's env block for a LIVE config writer.

    the registry deliberately stores real secrets as literal ${VAR} placeholders
    (people keep it in git). Codex/Claude do not expand ${VAR} in their env tables
    themselves, so writing the placeholder straight into ~/.codex/config.toml or
    ~/.claude.json breaks the server. Resolution order:
      1. real value from the process env (export it before running sync)
      2. whatever non-placeholder value is already live in the target config
      3. give up and pass the placeholder through, flagged as unresolved
    Only call this for the two apply_*_config functions — never for the
    generate_* calls that produce the git-tracked generated/ artifacts, which must
    keep the literal placeholder.
    """
    existing_env = existing_env or {}
    resolved: dict[str, Any] = {}
    unresolved: list[str] = []
    for key, raw_value in env.items():
        match = PLACEHOLDER_ENV_RE.match(str(raw_value)) if isinstance(raw_value, str) else None
        if not match:
            resolved[key] = raw_value
            continue
        var_name = match.group(1)
        env_value = os.environ.get(var_name)
        if env_value:
            resolved[key] = env_value
            continue
        existing_value = existing_env.get(key)
        if isinstance(existing_value, str) and not PLACEHOLDER_ENV_RE.match(existing_value):
            resolved[key] = existing_value
            continue
        resolved[key] = raw_value
        unresolved.append(f"{key} (env var {var_name} not set and no prior live value to preserve)")
    return resolved, unresolved


def generate_codex_mcp_block(registry: dict[str, Any], resolve_env: ResolveEnvFn | None = None) -> str:
    lines = [CODEX_MCP_BEGIN]
    for server in global_mcp_servers(registry):
        if server.get("transport", "stdio") != "stdio":
            continue
        lines.append(f"[mcp_servers.{server['id']}]")
        lines.append(f"command = {escape_toml_string(server['command'])}")
        lines.append(f"args = {toml_array(server.get('args', []))}")
        env = server.get("env") or {}
        if resolve_env is not None:
            env = resolve_env(server["id"], env)
        if env:
            lines.append("")
            lines.append(f"[mcp_servers.{server['id']}.env]")
            for key in sorted(env):
                lines.append(f"{key} = {escape_toml_string(str(env[key]))}")
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append(CODEX_MCP_END)
    return "\n".join(lines) + "\n"


def generate_claude_mcp_payload(registry: dict[str, Any], resolve_env: ResolveEnvFn | None = None) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for server in global_mcp_servers(registry):
        if server.get("transport", "stdio") != "stdio":
            continue
        env = server.get("env", {})
        if resolve_env is not None:
            env = resolve_env(server["id"], env)
        servers[server["id"]] = {
            "type": "stdio",
            "command": server["command"],
            "args": server.get("args", []),
            "env": env,
        }
    return {"mcpServers": servers}


def generate_codex_hooks_block(registry: dict[str, Any]) -> str:
    lines = [CODEX_HOOKS_BEGIN]
    for hook in managed_hooks(registry):
        codex_cfg = hook.get("codex")
        if not codex_cfg:
            continue
        event = codex_cfg["event"]
        matcher = codex_cfg.get("matcher", "")
        lines.append(f"[[hooks.{event}]]")
        lines.append(f"matcher = {escape_toml_string(matcher)}")
        lines.append("")
        lines.append(f"[[hooks.{event}.hooks]]")
        lines.append(f"command = {escape_toml_string(codex_cfg.get('command', hook['command']))}")
        if 'timeout' in codex_cfg:
            lines.append(f"timeout = {codex_cfg['timeout']}")
        lines.append('type = "command"')
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append(CODEX_HOOKS_END)
    return "\n".join(lines) + "\n"


def generate_claude_hooks_payload(registry: dict[str, Any]) -> dict[str, Any]:
    from account_hooks import desired_groups

    return {"hooks": desired_groups(registry, "claude")}


def strip_existing_codex_managed_sections(text: str, managed_names: set[str]) -> str:
    # The Codex app inserts its own servers (e.g. node_repl) just above the END
    # marker, i.e. inside our block. Drop every marker line rather than slicing
    # BEGIN..END so those app-owned tables survive and no stray END is left behind.
    text = "\n".join(
        line for line in text.splitlines() if line.strip() not in (CODEX_MCP_BEGIN, CODEX_MCP_END)
    )

    lines = text.splitlines()
    output: list[str] = []
    seen_headers: set[str] = set()
    i = 0
    header_re = re.compile(r"^\[mcp_servers\.([^. \]]+)(?:\.env)?\]\s*$")
    while i < len(lines):
        line = lines[i]
        match = header_re.match(line.strip())
        # Skip managed tables (regenerated below) and repeats of an app-owned table,
        # which would make the TOML invalid.
        if not match or (match.group(1) not in managed_names and line.strip() not in seen_headers):
            if match:
                seen_headers.add(line.strip())
            output.append(line)
            i += 1
            continue

        i += 1
        while i < len(lines) and not lines[i].lstrip().startswith("["):
            i += 1

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(output)).rstrip() + "\n"
    return cleaned


def load_codex_live_env(managed_names: set[str]) -> dict[str, dict[str, Any]]:
    """Read env values already live in ~/.codex/config.toml for managed servers,
    used only as a clobber-preservation fallback in apply_codex_mcp_config."""
    if not CODEX_USER_CONFIG.exists():
        return {}
    try:
        data = tomllib.loads(CODEX_USER_CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}
    servers = data.get("mcp_servers", {})
    return {
        name: servers[name]["env"]
        for name in managed_names
        if isinstance(servers.get(name), dict) and isinstance(servers[name].get("env"), dict)
    }


def warn_unresolved_secrets(config_path: Path, unresolved: list[str]) -> None:
    for item in unresolved:
        print(
            f"WARNING: could not resolve secret placeholder for {item} while writing "
            f"{config_path} — wrote the literal ${{VAR}} through, which will break that "
            f"MCP server until the variable is exported before running sync, or set by hand.",
            file=sys.stderr,
        )


def write_codex_config(text: str) -> None:
    if tomllib is None:
        raise SystemExit("Codex の設定を安全に確かめるために、Python 3.11 以上か tomli が要ります: python3 -m pip install tomli")
    # Every Codex session refuses to start on invalid TOML, so never write one.
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"Refusing to write invalid TOML to {CODEX_USER_CONFIG}: {exc}")
    ensure_dir(CODEX_USER_CONFIG.parent)
    mode = stat.S_IMODE(CODEX_USER_CONFIG.stat().st_mode) if CODEX_USER_CONFIG.exists() else 0o600
    keep_original(CODEX_USER_CONFIG)
    fd, name = tempfile.mkstemp(prefix=CODEX_USER_CONFIG.name + ".", dir=CODEX_USER_CONFIG.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, CODEX_USER_CONFIG)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def apply_codex_mcp_config(registry: dict[str, Any]) -> None:
    ensure_dir(CODEX_USER_CONFIG.parent)
    current = CODEX_USER_CONFIG.read_text(encoding="utf-8") if CODEX_USER_CONFIG.exists() else ""
    managed_names = {entry["id"] for entry in managed_mcp_servers(registry)}
    live_env_by_server = load_codex_live_env(managed_names)
    unresolved: list[str] = []

    def resolve_env(server_id: str, env: dict[str, Any]) -> dict[str, Any]:
        resolved, missing = resolve_secret_env(env, live_env_by_server.get(server_id))
        unresolved.extend(f"{server_id}.{item}" for item in missing)
        return resolved

    cleaned = strip_existing_codex_managed_sections(current, managed_names).rstrip()
    block = generate_codex_mcp_block(registry, resolve_env=resolve_env).rstrip()
    new_text = cleaned + "\n\n" + block + "\n"
    write_codex_config(new_text)
    warn_unresolved_secrets(CODEX_USER_CONFIG, unresolved)


def write_private(path: Path, text: str) -> None:
    """Replace a settings file in one step, readable by its owner only."""
    path = path.resolve()
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.replace(name, path)


def apply_claude_mcp_config(registry: dict[str, Any]) -> None:
    ensure_dir(CLAUDE_USER_CONFIG.parent)
    current: dict[str, Any] = {}
    if CLAUDE_USER_CONFIG.exists():
        current = json.loads(CLAUDE_USER_CONFIG.read_text(encoding="utf-8"))
    existing_servers = current.get("mcpServers", {})
    if not isinstance(existing_servers, dict):
        existing_servers = {}

    unresolved: list[str] = []

    def resolve_env(server_id: str, env: dict[str, Any]) -> dict[str, Any]:
        existing_entry = existing_servers.get(server_id)
        existing_env = existing_entry.get("env", {}) if isinstance(existing_entry, dict) else {}
        resolved, missing = resolve_secret_env(env, existing_env if isinstance(existing_env, dict) else {})
        unresolved.extend(f"{server_id}.{item}" for item in missing)
        return resolved

    managed_payload = generate_claude_mcp_payload(registry, resolve_env=resolve_env)["mcpServers"]
    merged = {**existing_servers, **managed_payload}
    current["mcpServers"] = merged
    keep_original(CLAUDE_USER_CONFIG)
    write_private(CLAUDE_USER_CONFIG, json.dumps(current, indent=2, ensure_ascii=False) + "\n")
    warn_unresolved_secrets(CLAUDE_USER_CONFIG, unresolved)


def generate_agy_mcp_payload(
    registry: dict[str, Any], resolve_env: ResolveEnvFn | None = None
) -> tuple[dict[str, Any], list[str]]:
    """Global MCP servers in agy's mcp_config.json format. Returns (servers, warnings).

    agy supports stdio and Streamable HTTP only; SSE-only remotes are skipped with a warning.
    Entries with a mcp id starting claude-ai- belong to the Claude account and are not copied.
    """
    servers: dict[str, Any] = {}
    warnings: list[str] = []
    candidates = list(global_mcp_servers(registry))
    candidates += [
        e for e in registry.get("mcp_servers", []) or [] if e.get("agy") is True and e.get("status") == "manual"
    ]
    for server in candidates:
        if str(server["id"]).startswith("claude-ai-"):
            continue
        server_id = server["id"]
        transport = server.get("transport", "stdio")
        if transport == "stdio":
            env = server.get("env", {}) or {}
            if resolve_env is not None:
                env = resolve_env(server_id, env)
            entry: dict[str, Any] = {"command": server["command"], "args": server.get("args", [])}
            if env:
                entry["env"] = env
            servers[server_id] = entry
        elif transport in {"http", "streamable-http"} and server.get("url"):
            if str(server["url"]).rstrip("/").endswith("/sse"):
                warnings.append(f"skipped {server_id}: URL looks SSE-only ({server['url']}); agy needs Streamable HTTP")
                continue
            servers[server_id] = {"url": server["url"]}
        else:
            warnings.append(f"skipped {server_id}: transport {transport!r} is not supported by agy (stdio / Streamable HTTP only)")
    return servers, warnings


def apply_agy_mcp_config(registry: dict[str, Any]) -> None:
    ensure_dir(AGY_MCP_CONFIG.parent)
    current: dict[str, Any] = {}
    if AGY_MCP_CONFIG.exists() and AGY_MCP_CONFIG.read_text(encoding="utf-8").strip():
        current = json.loads(AGY_MCP_CONFIG.read_text(encoding="utf-8"))
    existing_servers = current.get("mcpServers", {})
    if not isinstance(existing_servers, dict):
        existing_servers = {}

    unresolved: list[str] = []

    def resolve_env(server_id: str, env: dict[str, Any]) -> dict[str, Any]:
        existing_entry = existing_servers.get(server_id)
        existing_env = existing_entry.get("env", {}) if isinstance(existing_entry, dict) else {}
        resolved, missing = resolve_secret_env(env, existing_env if isinstance(existing_env, dict) else {})
        unresolved.extend(f"{server_id}.{item}" for item in missing)
        return resolved

    managed_payload, warnings = generate_agy_mcp_payload(registry, resolve_env=resolve_env)
    current["mcpServers"] = {**existing_servers, **managed_payload}
    # mcp_config.json may be a symlink (~/.gemini/antigravity/); write through it.
    AGY_MCP_CONFIG.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for warning in warnings:
        print(f"WARNING: agy MCP: {warning}", file=sys.stderr)
    warn_unresolved_secrets(AGY_MCP_CONFIG, unresolved)


def apply_account_hooks(registry: dict[str, Any]) -> None:
    from account_hooks import account_homes, desired_agy_hooks, desired_groups, install_home

    for provider in ("claude", "codex", "agy"):
        groups = desired_agy_hooks(registry) if provider == "agy" else desired_groups(registry, provider)
        for home in account_homes(provider, registry):
            install_home(home, provider, groups)
            print(f"Verified {provider} hook configuration in {home}")


def write_generated_config_artifacts(registry: dict[str, Any]) -> list[Path]:
    ensure_dir(CLAUDE_GENERATED_PATH.parent)
    ensure_dir(CODEX_GENERATED_PATH.parent)
    claude_payload = generate_claude_mcp_payload(registry)
    CLAUDE_GENERATED_PATH.write_text(json.dumps(claude_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    CODEX_GENERATED_PATH.write_text(generate_codex_mcp_block(registry), encoding="utf-8")

    ensure_dir(CLAUDE_HOOKS_GENERATED_PATH.parent)
    ensure_dir(CODEX_HOOKS_GENERATED_PATH.parent)
    claude_hooks_payload = generate_claude_hooks_payload(registry)
    CLAUDE_HOOKS_GENERATED_PATH.write_text(
        json.dumps(claude_hooks_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    CODEX_HOOKS_GENERATED_PATH.write_text(generate_codex_hooks_block(registry), encoding="utf-8")

    return [
        CLAUDE_GENERATED_PATH,
        CODEX_GENERATED_PATH,
        CLAUDE_HOOKS_GENERATED_PATH,
        CODEX_HOOKS_GENERATED_PATH,
    ]


def sync_registry(args: argparse.Namespace) -> int:
    registry = load_registry()
    issues = validate_registry(registry)
    errors = [item for item in issues if not item.startswith("WARNING:")]
    if errors:
        for issue in issues:
            print(issue)
        print("Refusing to sync until errors are fixed.", file=sys.stderr)
        return 1

    if args.backup:
        print("--backup is deprecated; run `backup` first instead.")

    ensure_dir(ROOT)
    systems_md = generate_systems_md(registry)
    (ROOT / "SYSTEMS.md").write_text(systems_md, encoding="utf-8")
    upsert_managed_section(
        ROOT / "TOOLS.md",
        MANAGED_TOOLS_BEGIN,
        MANAGED_TOOLS_END,
        generate_cli_tools_section(registry),
    )
    upsert_managed_section(
        ROOT / "TOOLS.md",
        MANAGED_AGENTS_BEGIN,
        MANAGED_AGENTS_END,
        generate_agents_section(registry),
    )
    generated_files = write_generated_config_artifacts(registry)
    bridge_files = write_bridge_files(registry) if args.bridge else []
    print(f"Updated: {ROOT / 'SYSTEMS.md'}")
    print(f"Updated managed CLI tools section in: {ROOT / 'TOOLS.md'}")
    for path in generated_files:
        print(f"Generated: {path}")
    for path in bridge_files:
        print(f"Bridged: {path}")

    if args.apply_configs:
        for there, apply, path in (
            (CODEX_HOME.is_dir(), apply_codex_mcp_config, CODEX_USER_CONFIG),
            (CLAUDE_HOME.is_dir(), apply_claude_mcp_config, CLAUDE_USER_CONFIG),
            (AGY_MCP_CONFIG.parent.is_dir(), apply_agy_mcp_config, AGY_MCP_CONFIG),
        ):
            if there and managed_mcp_servers(registry):
                apply(registry)
                print(f"Applied managed MCP config: {path}")
        apply_account_hooks(registry)

    return 0


def find_local_bin_tools(registry: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for tool in active_entries(registry, "tools"):
        path = tool.get("path")
        if path:
            names.add(Path(path).name)
        cmd = tool.get("command")
        if cmd:
            names.add(cmd)
    return names


def scan_git_repos(base: Path, max_depth: int = 3) -> list[Path]:
    repos: list[Path] = []
    base = base.resolve()
    for root, dirs, _files in os.walk(base):
        root_path = Path(root)
        rel_depth = len(root_path.relative_to(base).parts)
        if rel_depth > max_depth:
            dirs[:] = []
            continue
        if ".git" in dirs:
            repos.append(root_path)
            dirs[:] = [d for d in dirs if d != ".git"]
    return sorted(set(repos))


def parse_codex_mcp_names() -> set[str]:
    if not CODEX_USER_CONFIG.exists():
        return set()
    if tomllib is None:
        return set(re.findall(r"^\[mcp_servers\.([^.\]\s]+)\]", CODEX_USER_CONFIG.read_text(encoding="utf-8"), re.M))
    with CODEX_USER_CONFIG.open("rb") as fh:
        data = tomllib.load(fh)
    servers = data.get("mcp_servers", {})
    return set(servers.keys())


def parse_claude_mcp_names() -> set[str]:
    names: set[str] = set()
    for path in [CLAUDE_HOOKS_CONFIG, CLAUDE_USER_CONFIG]:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            servers = data.get("mcpServers", {})
            if isinstance(servers, dict):
                names.update(servers.keys())
            projects = data.get("projects", {})
            if isinstance(projects, dict):
                for project in projects.values():
                    if isinstance(project, dict):
                        project_servers = project.get("mcpServers", {})
                        if isinstance(project_servers, dict):
                            names.update(project_servers.keys())
    return names


def audit_registry(_args: argparse.Namespace) -> int:
    registry = load_registry()
    tool_paths = []
    for collection in registry.get("tool_collections", {}).values():
        path = Path(collection["path"]).expanduser()
        if path.exists():
            tool_paths.append(path)

    registered_tools = find_local_bin_tools(registry)
    found_unregistered_tools: list[str] = []
    for tool_dir in tool_paths:
        for item in sorted(tool_dir.iterdir()):
            if item.is_file() and os.access(item, os.X_OK) and item.name not in registered_tools:
                found_unregistered_tools.append(str(item))

    repo_paths = {entry.get("repo_path") for entry in registry.get("repos", []) or []}
    system_repo_paths = {entry.get("repo_path") for entry in registry.get("systems", []) or []}
    registered_repo_paths = {path for path in repo_paths.union(system_repo_paths) if path}
    projects = Path(str(registry["locations"]["projects_root"])).expanduser()
    found_repos = scan_git_repos(projects, max_depth=2) if projects.is_dir() else []
    registered_repo_paths = {str(Path(path).expanduser().resolve()) for path in registered_repo_paths}
    unregistered_repos = [str(repo) for repo in found_repos if str(repo.resolve()) not in registered_repo_paths and repo.resolve() != KIT]

    registry_mcp = {entry["id"] for entry in registry.get("mcp_servers", []) or []}
    codex_only = sorted(parse_codex_mcp_names() - registry_mcp)
    claude_only = sorted(parse_claude_mcp_names() - registry_mcp)

    print("# 一覧と、このパソコンの実際の違い")
    print("")
    print("## Unregistered CLI Tools")
    if found_unregistered_tools:
        for item in found_unregistered_tools:
            print(f"- {item}")
    else:
        print("- none")
    print("")
    print("## Unregistered Repos")
    if unregistered_repos:
        for item in unregistered_repos:
            print(f"- {item}")
    else:
        print("- none")
    print("")
    print("## MCP Drift")
    print("### Codex config names not in registry")
    if codex_only:
        for item in codex_only:
            print(f"- {item}")
    else:
        print("- none")
    print("### Claude config names not in registry")
    if claude_only:
        for item in claude_only:
            print(f"- {item}")
    else:
        print("- none")
    return 0


def add_registry_entry(section: str, entry: dict[str, Any]) -> None:
    registry = kit_config.read_data(REGISTRY_PATH)  # only what the reader wrote, not the built-in defaults
    items = registry.setdefault(section, [])
    if not isinstance(items, list):
        raise SystemExit(f"Registry section is not a list: {section}")
    if any(existing.get("id") == entry["id"] for existing in items if isinstance(existing, dict)):
        raise SystemExit(f"Entry already exists: {entry['id']}")
    items.append(entry)
    save_registry(registry)


def register_tool(args: argparse.Namespace) -> int:
    entry = {
        "id": args.id,
        "type": "cli",
        "status": args.status,
        "path": args.path,
        "command": args.tool_command or Path(args.path).name,
        "aliases": args.alias or [],
        "intent_keywords": args.intent_keyword or [],
        "use_when": args.use_when or [],
        "risk_level": args.risk_level,
        "promote_to_mcp": args.promote_to_mcp,
        "owner": args.owner,
    }
    add_registry_entry("tools", entry)
    print(f"Registered tool: {args.id}")
    return 0


def register_repo(args: argparse.Namespace) -> int:
    entry = {
        "id": args.id,
        "status": args.status,
        "repo_path": args.repo_path,
        "role": args.role,
    }
    if args.github:
        entry["github"] = args.github
    add_registry_entry("repos", entry)
    print(f"Registered repo: {args.id}")
    return 0


def register_mcp(args: argparse.Namespace) -> int:
    entry: dict[str, Any] = {
        "id": args.id,
        "status": args.status,
        "transport": "stdio",
        "command": args.mcp_command,
        "args": args.arg or [],
        "description": args.description,
    }
    if args.source:
        entry["source"] = args.source
    if args.env:
        env_pairs: dict[str, str] = {}
        for item in args.env:
            if "=" not in item:
                raise SystemExit(f"Invalid --env item, expected KEY=VALUE: {item}")
            key, value = item.split("=", 1)
            env_pairs[key] = value
        entry["env"] = env_pairs
    add_registry_entry("mcp_servers", entry)
    print(f"Registered MCP server: {args.id}")
    return 0


def register_hook(args: argparse.Namespace) -> int:
    entry: dict[str, Any] = {
        "id": args.id,
        "status": args.status,
        "command": args.hook_command,
        "description": args.description,
    }
    if args.claude_event:
        claude_cfg: dict[str, Any] = {"event": args.claude_event}
        if args.claude_matcher is not None:
            claude_cfg["matcher"] = args.claude_matcher
        entry["claude"] = claude_cfg
    if args.codex_event:
        codex_cfg: dict[str, Any] = {"event": args.codex_event}
        if args.codex_matcher is not None:
            codex_cfg["matcher"] = args.codex_matcher
        entry["codex"] = codex_cfg
    if not entry.get("claude") and not entry.get("codex"):
        raise SystemExit("register-hook requires --claude-event and/or --codex-event")
    add_registry_entry("hooks", entry)
    print(f"Registered hook: {args.id}")
    return 0


def restore_from_snapshot(args: argparse.Namespace) -> int:
    snapshot = Path(args.snapshot).expanduser().resolve()
    if not snapshot.exists():
        print(f"Snapshot not found: {snapshot}", file=sys.stderr)
        return 1

    items = sorted(path.name for path in snapshot.iterdir())
    print(f"Snapshot: {snapshot}")
    print("Items available:")
    for item in items:
        print(f"- {item}")
    if not args.apply:
        print("")
        print("Dry run only. Re-run with --apply to restore.")
        return 0

    mapping: dict[str, Path] = {
        "claude-home": CLAUDE_HOME,
        "claude.json": CLAUDE_USER_CONFIG,
        "codex-home": CODEX_HOME,
        "one-chat-kit": ROOT,
    }
    stamp = timestamp()
    for name in args.item or items:
        src = snapshot / name
        dest = mapping.get(name)
        if not src.exists() or dest is None:
            print(f"Skipping unsupported restore item: {name}")
            continue
        # Only what the backup holds is replaced: chats and sign-ins are not in it and stay as they are.
        aside = dest.with_name(dest.name + f".restore_old_{stamp}")
        pairs = [(child, dest / child.name, aside / child.name) for child in src.iterdir()] if src.is_dir() else [(src, dest, aside)]
        for source, target, old in pairs:
            if target.exists() or target.is_symlink():
                ensure_dir(old.parent)
                shutil.move(str(target), str(old))
            copy_path(source, target)
        print(f"Restored: {src} -> {dest} (what was there: {aside})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Registry of tools, skills, MCP servers and hooks")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("backup", help="Copy the Claude, Codex and kit settings (no chats, no sign-ins)")
    sub.add_parser("validate", help="Validate the registry and key paths")

    sync = sub.add_parser("sync", help="Generate managed docs and config artifacts from the registry")
    sync.add_argument("--bridge", action="store_true", help="Also put the short lookup rules into the global CLAUDE.md / AGENTS.md")
    sync.add_argument("--backup", action="store_true", help="Deprecated no-op; use `backup`")
    sync.add_argument("--apply-configs", action="store_true", help="Apply managed MCP config into Claude, Codex and agy (Gemini) user config")
    sub.add_parser("apply-hooks", help="Repair shared hooks in all local Claude and Codex account homes")

    sub.add_parser("audit", help="Audit drift between registry and local reality")

    reg_tool = sub.add_parser("register-tool", help="Register a new CLI tool entry")
    reg_tool.add_argument("--id", required=True)
    reg_tool.add_argument("--path", required=True)
    reg_tool.add_argument("--command", dest="tool_command")
    reg_tool.add_argument("--alias", action="append")
    reg_tool.add_argument("--intent-keyword", action="append")
    reg_tool.add_argument("--use-when", action="append")
    reg_tool.add_argument("--risk-level", default="medium")
    reg_tool.add_argument("--owner", default="unknown")
    reg_tool.add_argument("--status", default="draft")
    reg_tool.add_argument("--promote-to-mcp", action="store_true")

    reg_repo = sub.add_parser("register-repo", help="Register a new repo entry")
    reg_repo.add_argument("--id", required=True)
    reg_repo.add_argument("--repo-path", required=True)
    reg_repo.add_argument("--role", required=True)
    reg_repo.add_argument("--github", action="append")
    reg_repo.add_argument("--status", default="draft")

    reg_mcp = sub.add_parser("register-mcp", help="Register a new MCP server entry")
    reg_mcp.add_argument("--id", required=True)
    reg_mcp.add_argument("--command", dest="mcp_command", required=True)
    reg_mcp.add_argument("--arg", action="append")
    reg_mcp.add_argument("--env", action="append")
    reg_mcp.add_argument("--description", required=True)
    reg_mcp.add_argument("--source")
    reg_mcp.add_argument("--status", default="draft")

    reg_hook = sub.add_parser("register-hook", help="Register a new managed PostToolUse-style hook entry")
    reg_hook.add_argument("--id", required=True)
    reg_hook.add_argument("--command", dest="hook_command", required=True, help="Path to the hook script")
    reg_hook.add_argument("--description", required=True)
    reg_hook.add_argument("--status", default="draft")
    reg_hook.add_argument("--claude-event", help="Claude Code hook event, e.g. PostToolUse")
    reg_hook.add_argument("--claude-matcher", default="", help="Claude Code matcher, e.g. Write")
    reg_hook.add_argument("--codex-event", help="Codex hook event, e.g. PostToolUse")
    reg_hook.add_argument("--codex-matcher", default="", help="Codex matcher, e.g. apply_patch")

    restore = sub.add_parser("restore", help="Restore from a backup snapshot")
    restore.add_argument("--snapshot", required=True)
    restore.add_argument("--item", action="append", help="Specific snapshot item(s) to restore")
    restore.add_argument("--apply", action="store_true", help="Actually perform the restore")
    restore.add_argument("--no-backup", action="store_true", help="Deprecated no-op")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "backup":
        snap, manifest = run_backup()
        print(f"Backup created:\n{snap}\nManifest:\n{manifest}")
        return 0
    if args.command == "validate":
        issues = validate_registry(load_registry())
        has_error = False
        if not issues:
            print(f"Registry valid: {REGISTRY_PATH}")
            return 0
        for issue in issues:
            print(issue)
            if not issue.startswith("WARNING:"):
                has_error = True
        return 1 if has_error else 0
    if args.command == "apply-hooks":
        apply_account_hooks(load_registry())
        return 0
    if args.command == "sync":
        return sync_registry(args)
    if args.command == "audit":
        return audit_registry(args)
    if args.command == "register-tool":
        return register_tool(args)
    if args.command == "register-repo":
        return register_repo(args)
    if args.command == "register-mcp":
        return register_mcp(args)
    if args.command == "register-hook":
        return register_hook(args)
    if args.command == "restore":
        return restore_from_snapshot(args)
    parser.error("Unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
