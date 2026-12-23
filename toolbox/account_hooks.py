"""Reconcile user hook files without changing account authentication or MCP settings."""

import glob
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile


AGY_ADAPTER = Path(__file__).resolve().parent / "agy-hook-adapter"
AGY_PREFIX = "one-chat-kit-"        # named keys in agy's hooks.json that this kit owns; all others are left alone
AGY_FLAT_EVENTS = {"SessionStart", "PreInvocation", "PostInvocation", "Stop"}


def account_homes(provider, registry=None):
    """Every settings folder of one app. More than one account: list the others in the registry,
    {"account_homes": {"claude": ["~/accounts/*/claude"]}}."""
    home = Path.home()
    if provider == "agy":
        return [path for path in [home / ".gemini/config"] if path.is_dir()]
    homes = [home / f".{provider}"]
    for pattern in ((registry or {}).get("account_homes") or {}).get(provider) or []:
        homes.extend(Path(path) for path in sorted(glob.glob(os.path.expanduser(pattern))))
    override = os.environ.get({"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}[provider])
    if override:
        homes.append(Path(override).expanduser().absolute())
    return list(dict.fromkeys(path for path in homes if path.is_dir()))


def atomic_write(path, text, original):
    if text == original:
        return
    path = path.resolve()
    saved = path.with_name(path.name + ".before-kit")
    if path.exists() and not saved.exists():
        shutil.copy2(path, saved)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp_path = Path(stream.name)
        try:
            if path.exists():
                os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode))
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if path.exists() and path.read_text(encoding="utf-8") != original:
                raise RuntimeError(f"{path} changed during hook repair. Run the repair again.")
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def desired_groups(registry, provider):
    events = {}
    for entry in registry.get("hooks", []):
        spec = entry.get(provider)
        if entry.get("status") != "active" or not spec:
            continue
        handler = {"type": "command", "command": spec.get("command", entry["command"])}
        if "timeout" in spec:
            handler["timeout"] = spec["timeout"]
        group = {"matcher": spec.get("matcher", ""), "hooks": [handler]}
        events.setdefault(spec["event"], []).append(group)
    return events


def desired_agy_hooks(registry):
    """Named agy hooks {AGY_PREFIX+id: {agy_event: [handlers]}}. Each wraps the Claude hook command in the adapter.

    Registry spec: `agy: {event: PreInvocation|SessionStart|Stop|PreToolUse|..., claude_event: <the Claude event the
    wrapped command expects>, matcher: <agy tool name regex, tool events only>, command: <override>, timeout: <s>}`.
    """
    hooks = {}
    for entry in registry.get("hooks", []):
        spec = entry.get("agy")
        if entry.get("status") != "active" or not spec:
            continue
        wrapped = spec.get("command", entry["command"])
        handler = {"type": "command",
                   "command": f"{AGY_ADAPTER} --event {spec['claude_event']} -- {wrapped}",
                   "timeout": spec.get("timeout", 30)}
        if spec["event"] in AGY_FLAT_EVENTS:
            group = handler
        else:
            group = {"matcher": spec.get("matcher", "*"), "hooks": [handler]}
        hooks[AGY_PREFIX + entry["id"]] = {spec["event"]: [group]}
    return hooks


def install_agy_home(home, hooks):
    path = home / "hooks.json"
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(original) if original.strip() else {}
    for name in [name for name in data if name.startswith(AGY_PREFIX) and name not in hooks]:
        del data[name]                  # a hook dropped from the registry
    data.update(hooks)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if text.strip() != original.strip():
        atomic_write(path, text, original)


def merge_groups(events, desired):
    """Keep existing indexes stable for third-party Codex hook trust entries."""
    for event, groups in desired.items():
        existing = events.setdefault(event, [])
        for group in groups:
            matcher = group["matcher"]
            handler = group["hooks"][0]
            for current in existing:
                if (current.get("matcher") or "*") != (matcher or "*"):
                    continue
                for item in current["hooks"]:
                    if item.get("type") == "command" and item.get("command") == handler["command"]:
                        item.update(handler)
                        break
                else:
                    continue
                break
            else:
                existing.append(group)


def remove_command(home, provider, command):
    """Take one of our hooks out again. Everything else in the file stays."""
    path = home / ("settings.json" if provider == "claude" else "hooks.json")
    if not path.exists():
        return False
    original = path.read_text(encoding="utf-8")
    data = json.loads(original or "{}")
    if provider == "agy":
        for name in [name for name, value in data.items() if name.startswith(AGY_PREFIX) and command in json.dumps(value, ensure_ascii=False)]:
            del data[name]
    else:
        for event, groups in list((data.get("hooks") or {}).items()):
            for group in groups:
                group["hooks"] = [item for item in group.get("hooks") or [] if item.get("command") != command]
            data["hooks"][event] = [group for group in groups if group["hooks"]]
            if not data["hooks"][event]:
                del data["hooks"][event]
    if data == json.loads(original or "{}"):
        return False
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", original)
    return True


def install_home(home, provider, groups):
    if provider == "agy":
        return install_agy_home(home, groups)
    filename = "settings.json" if provider == "claude" else "hooks.json"
    path = home / filename
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(original) if original else {}
    events = data.setdefault("hooks", {})
    before = json.dumps(data)
    merge_groups(events, groups)
    # Codex asks its owner to trust a new hook the next time it starts. That answer is theirs, so it is not written here.
    if before != json.dumps(data):
        atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", original)
