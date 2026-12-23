"""Ejected agents — the kit's children, living on their own.

An agent inside this kit needs the kit and your claude/codex login. An
**ejected** agent needs none of it. `expert.py eject <slug>` produces a self-contained
project — prompt, captured references, a runner that calls Claude directly, a Dockerfile and a
systemd unit — that runs wherever it is deployed, on its own repo, with the kit switched off.

Three things keep a child a child rather than a fork:

  identity   Each ejected agent gets an agent_id and a signing secret. The parent keeps the
             secret; the child carries it. Everything below is that one HMAC.
  home       The child claims a machine once (hostname, install path, git remote) and signs the
             claim. It refuses to run anywhere else, and it publishes a signed declaration of
             where it lives, which the parent verifies — over git, so the parent needs no inbound
             route to wherever the child ended up.
  updates    The parent republishes prompt + runtime with a signed manifest; the child pulls it,
             verifies every file against that manifest, and rolls back what isn't parent-signed.

THREAT MODEL. The secret ships with the child, so anyone holding its files can forge a claim.
This is tamper-evidence and accident-prevention — the stray copy, the restored backup, the
staging clone nobody meant to run — not DRM against an operator who has the folder.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import settings, yamlite as yaml


ROOT = settings.EXPERTS
TEMPLATE_DIR = settings.EXPERTS / "templates" / "baby"
REGISTRY = Path(os.environ.get("ONE_CHAT_BABIES") or (settings.CONFIG / "agent-babies.yaml"))
SECRETS = Path(os.environ.get("ONE_CHAT_BABY_SECRETS") or (settings.EXPERT_DATA / "baby-secrets.json"))
MIRRORS = settings.EXPERT_DATA / "baby-mirrors"

# Files the parent owns and republishes on every `agent push`. The child may edit anything else
# (notes, its own scripts); these are covered by the signed manifest and revert if tampered with.
RUNTIME_FILES = ("bin/run.py", "bin/home.py", "bin/update.py", "AGENT.md", "home.json")
RUNTIME_VERSION = "1"

OK = "ok"
SKIP = "skip"
WARN = "warn"
BROKEN = "broken"
_SEVERITY = {OK: 0, SKIP: 0, WARN: 1, BROKEN: 2}

# A child that has not checked in for this long is treated as silent. It is not proof of death —
# an agent that runs weekly is quiet by design — which is why it warns rather than breaks.
STALE_AFTER_DAYS = 14

_REGISTRY_HEADER = """\
# Agents ejected from this repo to live on their own (see expertlib/babies.py).
# Managed by `expert.py eject|push|rehome`; the signing secrets live in
# state/baby-secrets.json, which is NOT tracked.
"""


class BabyError(RuntimeError):
    """An eject/verify/update operation that cannot be honoured."""


def _is_this_host(host: str) -> bool:
    """Whether a declared home is on the machine this parent runs on. Compared on the short name:
    a child may report `mini.local` where the parent's own nodename is `mini`, and treating those
    as different hosts would be a false negative in the direction that loses updates."""
    if not host:
        return False
    import socket

    def short(name: str) -> str:
        return name.split(".")[0].strip().lower()

    mine = {short(socket.gethostname())}
    try:
        mine.add(short(os.uname().nodename))
    except Exception:
        pass
    return short(host) in mine


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# registry + secrets
# ---------------------------------------------------------------------------

def load_registry() -> Dict[str, Any]:
    if not REGISTRY.exists():
        return {}
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise BabyError(f"{REGISTRY} must be a mapping with a `babies:` key")
    babies = data.get("babies")
    return babies if isinstance(babies, dict) else {}


def save_registry(babies: Dict[str, Any]) -> None:
    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(
        _REGISTRY_HEADER + yaml.safe_dump({"babies": babies}, sort_keys=True, allow_unicode=True),
        encoding="utf-8",
    )


def _load_secrets() -> Dict[str, str]:
    if not SECRETS.exists():
        return {}
    try:
        return json.loads(SECRETS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_secrets(data: Dict[str, str]) -> None:
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    SECRETS.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    try:
        SECRETS.chmod(0o600)
    except OSError:
        pass


def secret_for(agent_id: str) -> str:
    value = _load_secrets().get(agent_id)
    if not value:
        raise BabyError(f"no signing secret on file for {agent_id} — this parent cannot verify or "
                        f"update that agent (secrets live in {SECRETS})")
    return value


def sign(secret: str, payload: Dict[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(secret: str, payload: Dict[str, Any], signature: str) -> bool:
    return hmac.compare_digest(sign(secret, payload), signature or "")


# ---------------------------------------------------------------------------
# eject
# ---------------------------------------------------------------------------

def _render(text: str, values: Dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_runtime_manifest(dest: Path, agent_id: str, secret: str) -> Dict[str, Any]:
    """Sign the files the parent owns. The child re-checks these hashes after every pull, so an
    update that did not come from here is detected and rolled back."""
    files = {rel: _sha256(dest / rel) for rel in RUNTIME_FILES if (dest / rel).exists()}
    payload = {"agent_id": agent_id, "runtime_version": RUNTIME_VERSION,
               "issued_at": iso_now(), "files": files}
    manifest = {**payload, "sig": sign(secret, payload)}
    (dest / "runtime.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _copy_agent_material(agent_dir: Path, dest: Path) -> None:
    """The agent itself: its prompt, manifest, and captured knowledge. Everything else in the
    ejected project is scaffolding this module generates."""
    shutil.copy2(agent_dir / "AGENT.md", dest / "AGENT.md")
    shutil.copy2(agent_dir / "agent.yaml", dest / "agent.yaml")
    refs = agent_dir / "references"
    if refs.is_dir():
        if (dest / "references").exists():
            shutil.rmtree(dest / "references")
        shutil.copytree(refs, dest / "references")
    # `service`/`client`/`config`/`tests` carry an agent whose real body is code rather than a
    # prompt — without these the eject produces a persona with no
    # product in it. They travel on `agent push` too, so the parent stays the place they are edited.
    for optional in ("custom.md", "policies", "tools.json",
                     "service", "client", "config", "tests", "deploy", ".github"):
        source = agent_dir / optional
        if source.is_dir():
            if (dest / optional).exists():
                shutil.rmtree(dest / optional)
            shutil.copytree(source, dest / optional)
        elif source.exists():
            shutil.copy2(source, dest / optional)

    # The agent's own bin/ scripts, alongside the three the template owns. Skipping the template
    # names matters: copying an agent's stale bin/run.py over the freshly rendered one would
    # silently downgrade the runtime the manifest then signs.
    src_bin = agent_dir / "bin"
    if src_bin.is_dir():
        (dest / "bin").mkdir(parents=True, exist_ok=True)
        for item in src_bin.iterdir():
            if item.name in ("run.py", "home.py", "update.py") or not item.is_file():
                continue
            target = dest / "bin" / item.name
            shutil.copy2(item, target)
            target.chmod(0o755)


def _write_scaffolding(dest: Path, values: Dict[str, str]) -> None:
    (dest / "bin").mkdir(parents=True, exist_ok=True)
    for name in ("run.py", "home.py", "update.py"):
        target = dest / "bin" / name
        target.write_text((TEMPLATE_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        target.chmod(0o755)
    for source, target in (("README.md", "README.md"), ("requirements.txt", "requirements.txt"),
                           ("env.example", ".env.example"), ("gitignore", ".gitignore"),
                           ("Dockerfile", "Dockerfile"), ("agent.service", "agent.service")):
        (dest / target).write_text(
            _render((TEMPLATE_DIR / source).read_text(encoding="utf-8"), values), encoding="utf-8")


def _set_runtime_block(dest: Path, model: str, effort: str, max_tokens: int) -> None:
    """The ejected agent has no router to ask, so its model choice becomes part of its manifest."""
    path = dest / "agent.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    manifest["runtime"] = {"model": model, "effort": effort, "max_tokens": max_tokens}
    path.write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")


def eject(slug: str, agent_dir: Path, dest: Path, *, remote: str = "", model: str = "claude-opus-5",
          effort: str = "high", max_tokens: int = 16000, policy: Optional[List[str]] = None,
          force: bool = False) -> Dict[str, Any]:
    """Produce a standalone project for `slug` at `dest`, and register it as this parent's child."""
    if not (agent_dir / "agent.yaml").exists() or not (agent_dir / "AGENT.md").exists():
        raise BabyError(f"{slug} is not a complete agent (needs agent.yaml and AGENT.md in {agent_dir})")
    dest = Path(os.path.expandvars(os.path.expanduser(str(dest)))).resolve()
    if dest.exists() and any(dest.iterdir()) and not force:
        raise BabyError(f"{dest} already exists and is not empty — pass --force to eject into it anyway")

    babies = load_registry()
    existing = babies.get(slug)
    if existing and not force:
        raise BabyError(f"{slug} was already ejected to {existing.get('path')} "
                        f"(pass --force to eject a second copy, which gets its own identity)")

    manifest = yaml.safe_load((agent_dir / "agent.yaml").read_text(encoding="utf-8")) or {}
    agent_id = "baby_" + secrets.token_hex(8)
    signing_secret = secrets.token_hex(32)
    dest.mkdir(parents=True, exist_ok=True)

    _copy_agent_material(agent_dir, dest)
    _set_runtime_block(dest, model, effort, max_tokens)
    _write_scaffolding(dest, {
        "SLUG": slug,
        "NAME": str(manifest.get("name") or slug),
        "PURPOSE": str(manifest.get("purpose") or ""),
        "AGENT_ID": agent_id,
        "PARENT": str(ROOT),
    })

    identity = {
        "version": 1,
        "agent_id": agent_id,
        "slug": slug,
        "parent": str(ROOT),
        "issued_at": iso_now(),
        "runtime_version": RUNTIME_VERSION,
        # Which parts of "where it lives" are load-bearing. Drop `path` for a container that gets
        # a new mount point each deploy; drop `host` for one that gets a new hostname each boot.
        "policy": {"fields": list(policy or ["host", "path", "remote"])},
    }
    (dest / "home.json").write_text(json.dumps(identity, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    all_secrets = _load_secrets()
    all_secrets[agent_id] = signing_secret
    _save_secrets(all_secrets)
    write_runtime_manifest(dest, agent_id, signing_secret)

    (dest / ".env").write_text(
        f"ANTHROPIC_API_KEY=\nAGENT_HOME_SECRET={signing_secret}\nAGENT_CHECKIN_PUSH=0\n", encoding="utf-8")
    try:
        (dest / ".env").chmod(0o600)
    except OSError:
        pass

    _git_init(dest, slug, remote)

    babies[slug] = {
        "agent_id": agent_id,
        "name": manifest.get("name") or slug,
        "path": str(dest),
        "remote": remote,
        "ejected_at": iso_now(),
        "runtime_version": RUNTIME_VERSION,
        "policy": identity["policy"]["fields"],
        "home": None,          # filled in when the child first declares a verified home
    }
    save_registry(babies)
    return {"slug": slug, "agent_id": agent_id, "dir": str(dest), "secret": signing_secret,
            "remote": remote, "model": model}


def _git_init(dest: Path, slug: str, remote: str) -> None:
    """Its own repo from the first commit — the child owns its history, and the remote is how the
    parent later reads its check-ins and publishes updates."""
    try:
        if not (dest / ".git").exists():
            subprocess.run(["git", "-C", str(dest), "init", "-q", "-b", "main"],
                           check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(dest), "add", "-A"], check=True, capture_output=True, timeout=60)
        subprocess.run(["git", "-C", str(dest), "commit", "-q", "-m",
                        f"{slug}: ejected from one-chat-kit"], capture_output=True, timeout=60)
        if remote:
            subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", remote],
                           capture_output=True, timeout=30)
    except Exception:
        pass       # a missing or unhappy git must not cost the user the ejected project itself


# ---------------------------------------------------------------------------
# update + rehome
# ---------------------------------------------------------------------------

def push_update(slug: str, *, agent_dir: Path, push: bool = True) -> Dict[str, Any]:
    """Republish this parent's prompt + runtime into the child's working copy, re-signed.

    The child verifies the signature before keeping the change, so this is the only way to update
    it that its own `bin/update.py` will accept.
    """
    babies = load_registry()
    entry = babies.get(slug)
    if not entry:
        raise BabyError(f"{slug} has not been ejected from this parent")
    dest = Path(entry["path"])
    if not dest.is_dir():
        raise BabyError(f"{slug}: {dest} is gone — nothing here to update")

    _copy_agent_material(agent_dir, dest)
    runtime = (yaml.safe_load((dest / "agent.yaml").read_text(encoding="utf-8")) or {}).get("runtime") or {}
    _set_runtime_block(dest, runtime.get("model") or "claude-opus-5",
                       runtime.get("effort") or "high", int(runtime.get("max_tokens") or 16000))
    for name in ("run.py", "home.py", "update.py"):
        target = dest / "bin" / name
        target.write_text((TEMPLATE_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        target.chmod(0o755)

    manifest = write_runtime_manifest(dest, entry["agent_id"], secret_for(entry["agent_id"]))
    pushed = False
    try:
        subprocess.run(["git", "-C", str(dest), "add", "-A"], check=True, capture_output=True, timeout=60)
        dirty = subprocess.run(["git", "-C", str(dest), "status", "--porcelain"],
                               capture_output=True, text=True, timeout=30).stdout.strip()
        if dirty:
            subprocess.run(["git", "-C", str(dest), "commit", "-q", "-m",
                            f"{slug}: update published by one-chat-kit ({manifest['issued_at']})"],
                           check=True, capture_output=True, timeout=60)
        if push and entry.get("remote"):
            pushed = subprocess.run(["git", "-C", str(dest), "push", "-q"],
                                    capture_output=True, timeout=180).returncode == 0
            if not pushed:      # no upstream yet (fresh eject) — set it instead of failing quietly
                branch = subprocess.run(["git", "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"],
                                        capture_output=True, text=True, timeout=30).stdout.strip() or "main"
                pushed = subprocess.run(["git", "-C", str(dest), "push", "-q", "-u", "origin", branch],
                                        capture_output=True, timeout=180).returncode == 0
    except Exception:
        pass

    entry["runtime_version"] = manifest["runtime_version"]
    entry["updated_at"] = manifest["issued_at"]
    save_registry(babies)
    return {"slug": slug, "dir": str(dest), "files": sorted(manifest["files"]),
            "pushed": pushed, "issued_at": manifest["issued_at"]}


def rehome_token(slug: str, *, ttl_minutes: int = 60) -> Dict[str, Any]:
    """Authorize one move. The child burns the nonce, so a leaked token cannot re-home it twice."""
    entry = load_registry().get(slug)
    if not entry:
        raise BabyError(f"{slug} has not been ejected from this parent")
    nonce = secrets.token_hex(8)
    expires = int(time.time()) + ttl_minutes * 60
    payload = {"rehome": entry["agent_id"], "nonce": nonce, "expires": expires}
    token = f"{nonce}.{expires}.{sign(secret_for(entry['agent_id']), payload)}"
    # Forget the home this parent was holding it to, so the authorized move re-adopts wherever it
    # lands instead of paging as "running somewhere it was not authorized".
    babies = load_registry()
    babies[slug] = {**entry, "home": None, "rehomed_at": iso_now()}
    save_registry(babies)
    return {"slug": slug, "token": token, "expires_at": time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires))}


# ---------------------------------------------------------------------------
# verify — does each child still live where it said it would?
# ---------------------------------------------------------------------------

def _read_local_declaration(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    path = Path(entry.get("path") or "") / ".agent-home" / "declaration.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_declaration_at(path: str) -> Optional[Dict[str, Any]]:
    declaration = Path(path or "") / ".agent-home" / "declaration.json"
    if not declaration.exists():
        return None
    try:
        return json.loads(declaration.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_remote_declaration(slug: str, remote: str) -> Optional[Dict[str, Any]]:
    """Read the child's check-in straight out of its git remote. No inbound access to wherever it
    runs is needed — which is the point, since the parent is a laptop that is often asleep."""
    mirror = MIRRORS / f"{slug}.git"
    remotes = [remote]
    if remote.startswith("https://github.com/"):
        repo = remote.removeprefix("https://github.com/").rstrip("/")
        if repo.endswith(".git"):
            repo = repo[:-4]
        remotes.append("git@" + f"github.com:{repo}.git")
        repo_name = repo.rsplit("/", 1)[-1]
        remotes.append(f"git@github-{repo_name}:{repo}.git")
    try:
        for candidate in remotes:
            if not mirror.exists():
                MIRRORS.mkdir(parents=True, exist_ok=True)
                done = subprocess.run(["git", "clone", "--quiet", "--mirror", candidate, str(mirror)],
                                      capture_output=True, text=True, timeout=180)
                if done.returncode != 0:
                    try:
                        shutil.rmtree(mirror)
                    except OSError:
                        pass
                    continue
            else:
                subprocess.run(["git", "-C", str(mirror), "remote", "set-url", "origin", candidate],
                               capture_output=True, timeout=30)
                fetched = subprocess.run(["git", "-C", str(mirror), "fetch", "--quiet", "--prune"],
                                         capture_output=True, timeout=180)
                if fetched.returncode != 0:
                    continue
            branch = subprocess.run(["git", "-C", str(mirror), "symbolic-ref", "--short", "HEAD"],
                                    capture_output=True, text=True, timeout=30).stdout.strip() or "main"
            shown = subprocess.run(["git", "-C", str(mirror), "show", f"{branch}:.agent-home/declaration.json"],
                                   capture_output=True, text=True, timeout=60)
            if shown.returncode != 0:
                continue
            return json.loads(shown.stdout)
        return None
    except Exception:
        return None


def _age_days(stamp: str) -> Optional[float]:
    try:
        seen = time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception:
        return None
    return (time.time() - (seen - time.timezone)) / 86400.0


def baby_health(slug: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Grade one child: is it declaring, is the declaration authentic, and is it still where the
    parent last knew it to be. Pure inspection — never edits the child."""
    result: Dict[str, Any] = {"slug": slug, "agent_id": entry.get("agent_id", ""),
                              "dir": entry.get("path", ""), "remote": entry.get("remote", ""),
                              "state": OK, "reasons": [], "home": None, "declared_at": ""}

    def broken(reason: str) -> Dict[str, Any]:
        result["state"], result["reasons"] = BROKEN, [reason]
        return result

    known_home = entry.get("home") or {}
    if (
        not entry.get("remote")
        and known_home.get("host")
        and not _is_this_host(known_home.get("host", ""))
        and not Path(entry.get("path") or "").is_dir()
    ):
        result["state"] = SKIP
        result["home"] = known_home
        result["reasons"] = [
            f"local-only child lives on {known_home.get('host')}:{known_home.get('path')}; "
            "not checked from this host"
        ]
        return result

    try:
        signing_secret = secret_for(entry.get("agent_id", ""))
    except BabyError as exc:
        return broken(str(exc))

    # The remote is what the child PUBLISHED, so it wins over any copy sitting on the parent's own
    # disk: after a move, that local folder is exactly the stale thing not to trust. If the parent
    # cannot read a private remote but the registered home is this very host, the local declaration
    # is still authoritative enough for this machine's own selfcheck; an off-host stale copy is not.
    declaration, source = None, "remote"
    if entry.get("remote"):
        declaration = _read_remote_declaration(slug, entry["remote"])
    if declaration is None:
        known_home = entry.get("home") or {}
        local_ok = not known_home or _is_this_host(known_home.get("host", ""))
        if local_ok:
            declaration = _read_local_declaration(entry)
            declaration = declaration or (_read_declaration_at(known_home.get("path", "")) if known_home else None)
            source = "local"
    if declaration is None:
        local_exists = Path(entry.get("path") or "").is_dir()
        if not local_exists and not entry.get("remote"):
            return broken("its folder is gone and it has no remote — this child is unreachable")
        return broken("no check-in found — it has never claimed a home, or never ran there")
    result["source"] = source

    payload = {k: declaration.get(k) for k in
               ("agent_id", "slug", "runtime_version", "claimed_at", "fingerprint",
                "declared_at", "last_run_at")}
    if not verify(signing_secret, payload, declaration.get("sig", "")):
        return broken("its check-in is not signed by this parent — the folder was tampered with, "
                      "or this is not the agent it claims to be")
    if declaration.get("agent_id") != entry.get("agent_id"):
        return broken("its check-in carries a different agent id")

    home = declaration.get("fingerprint") or {}
    result["home"] = home
    result["declared_at"] = declaration.get("declared_at", "")
    result["runtime_version"] = declaration.get("runtime_version", "")

    known = entry.get("home")
    if not known:
        # First verified sighting establishes the home. Everything after is compared to it, so a
        # move shows up as a change rather than being silently accepted.
        result["reasons"].append(f"first check-in — home recorded as {home.get('host')}:{home.get('path')}")
        result["state"] = OK
        result["adopt_home"] = home
    else:
        moved = [f"{field}: was {known.get(field)!r}, now {home.get(field)!r}"
                 for field in entry.get("policy") or ["host", "path", "remote"]
                 if (known.get(field) or "") != (home.get(field) or "")]
        if moved:
            return broken("it is running somewhere it was not authorized — " + "; ".join(moved))

    if not declaration.get("claimed_at"):
        result["reasons"].append("no home claimed yet — it will refuse to run until it claims one")
        result["state"] = WARN

    age = _age_days(declaration.get("declared_at", ""))
    if age is not None and age > STALE_AFTER_DAYS:
        result["reasons"].append(f"last check-in {int(age)} days ago")
        result["state"] = max(result["state"], WARN, key=lambda s: _SEVERITY[s])
    if declaration.get("runtime_version") and declaration["runtime_version"] != RUNTIME_VERSION:
        result["reasons"].append(
            f"running runtime {declaration['runtime_version']}, parent publishes {RUNTIME_VERSION}"
            f" — `expert.py push {slug}`")
        result["state"] = max(result["state"], WARN, key=lambda s: _SEVERITY[s])
    return result


def check_babies() -> List[Dict[str, Any]]:
    """Grade every ejected agent, and remember the home of any first-time check-in."""
    babies = load_registry()
    results = []
    changed = False
    for slug, entry in sorted(babies.items()):
        result = baby_health(slug, entry)
        adopted = result.pop("adopt_home", None)
        if adopted:
            entry["home"] = adopted
            entry["first_seen_at"] = result.get("declared_at") or iso_now()
            # Follow the child only when it lives on THIS machine: `agent push` writes to
            # `entry["path"]`, and a path on another host is one the parent cannot write to at all.
            # For an off-box child the working copy here stays the publish
            # target; the child picks the update up from the remote via `bin/update.py`, which is
            # the designed path for a child the parent cannot reach directly.
            if adopted.get("path") and _is_this_host(adopted.get("host", "")):
                entry["path"] = adopted["path"]
            changed = True
        results.append(result)
    if changed:
        save_registry(babies)
    return results


def forget(slug: str, *, drop_secret: bool = False) -> Dict[str, Any]:
    """Stop tracking a child. Its folder is never touched — this only ends the parent's claim on
    it. Keeping the secret by default is deliberate: dropping it makes the child permanently
    un-updatable and un-verifiable, which is rarely what someone tidying a registry means."""
    babies = load_registry()
    entry = babies.pop(slug, None)
    if entry is None:
        raise BabyError(f"{slug} is not tracked as an ejected agent")
    save_registry(babies)
    if drop_secret:
        all_secrets = _load_secrets()
        all_secrets.pop(entry.get("agent_id", ""), None)
        _save_secrets(all_secrets)
    return {"slug": slug, "agent_id": entry.get("agent_id", ""), "dir": entry.get("path", ""),
            "secret_kept": not drop_secret}


def worst_state(results: List[Dict[str, Any]]) -> str:
    return max((r["state"] for r in results), key=lambda s: _SEVERITY[s], default=OK)
