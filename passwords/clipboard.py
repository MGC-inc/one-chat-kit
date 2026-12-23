"""Save an API key from the clipboard without anybody seeing it: `secret.py paste`.

The key goes to the Mac's Keychain (then `secret.py run <name> --env API_KEY -- command` uses it), or, for a name that has a
Doppler project in the settings, to Doppler. Settings (optional): ~/.config/one-chat-kit/clipboard.json
  {"contexts": [{"id": "openai", "label": "OpenAI API key", "detail": "what it is for", "secret_name": "OPENAI_API_KEY",
                 "aliases": ["gpt"], "project": "my-project", "config": "dev"}]}
Without "project" and "config" the key stays on this Mac.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence


DOPPLER_INSTALL_URL = "https://docs.doppler.com/docs/install-cli"
GUI_CANCELLED = "__ONE_CHAT_KIT_GUI_CANCELLED__"

SETTINGS = Path(os.environ.get("ONE_CHAT_KIT_CONFIG", Path.home() / ".config/one-chat-kit")) / "clipboard.json"
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
API_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~+/=-]{19,4095}$")
ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PLACEHOLDER_VALUES = {
    "api-key",
    "changeme",
    "example",
    "paste-key-here",
    "paste-your-api-key-here",
    "replace-me",
    "secret",
    "test",
    "your-api-key",
    "your_api_key",
}


class ClipboardSecretError(RuntimeError):
    """A safe, user-facing error that never contains the clipboard value."""


@dataclass(frozen=True)
class SecretWriteResult:
    secret_name: str
    project: str
    config: str
    dry_run: bool
    description_included: bool = False


@dataclass(frozen=True)
class SecretContextRoute:
    context_id: str
    label: str
    detail: str
    secret_name: str
    aliases: tuple[str, ...] = ()
    project: str = ""       # Doppler project and config; empty = keep the key in this Mac's Keychain
    config: str = ""


@dataclass(frozen=True)
class SecretMenuSelection:
    route: SecretContextRoute
    description: str


DEFAULT_CONTEXTS = (
    SecretContextRoute("openai", "OpenAI API key", "OpenAI", "OPENAI_API_KEY"),
    SecretContextRoute("anthropic", "Anthropic API key", "Claude API", "ANTHROPIC_API_KEY", ("claude",)),
    SecretContextRoute("gemini", "Gemini API key", "Google AI Studio", "GEMINI_API_KEY", ("google-ai",)),
)


def secret_contexts() -> tuple[SecretContextRoute, ...]:
    """The keys offered by the window: the user's own list, or three common ones."""
    if not SETTINGS.is_file():
        return DEFAULT_CONTEXTS
    try:
        rows = json.loads(SETTINGS.read_text(encoding="utf-8"))["contexts"]
        return tuple(SecretContextRoute(r["id"], r.get("label", r["id"]), r.get("detail", ""), r["secret_name"],
                                        tuple(r.get("aliases", ())), r.get("project", ""), r.get("config", "")) for r in rows)
    except (ValueError, KeyError, TypeError) as exc:
        raise ClipboardSecretError(f"{SETTINGS} is not in the expected form") from exc


def validate_doppler_target(project: str, config: str) -> None:
    for label, value in (("project", project), ("config", config)):
        if not value or not TARGET_RE.fullmatch(value):
            raise ClipboardSecretError(
                f"invalid Doppler {label}: use an explicit 1-100 character identifier "
                "containing only letters, numbers, underscores, or hyphens"
            )


def resolve_secret_context(
    context_name: str,
    *,
    contexts: Optional[Sequence[SecretContextRoute]] = None,
) -> SecretContextRoute:
    normalized = re.sub(r"[\s_]+", "-", context_name.strip().lower())
    available = tuple(secret_contexts() if contexts is None else contexts)
    matches = [
        context
        for context in available
        if normalized == context.context_id or normalized in context.aliases
    ]
    if not matches:
        known = ", ".join(context.context_id for context in available)
        raise ClipboardSecretError(f"unknown secret context; choose one of: {known}")
    if len(matches) > 1:
        raise ClipboardSecretError("ambiguous secret context; choose a more specific menu option")
    return matches[0]


def validate_description(raw_description: str) -> str:
    description = raw_description.strip()
    if len(description) < 3:
        raise ClipboardSecretError("description must be at least 3 characters")
    if len(description) > 160:
        raise ClipboardSecretError("description must be 160 characters or fewer")
    if any(character in "\r\n" or not character.isprintable() for character in description):
        raise ClipboardSecretError("description must be a single printable line")
    if not any(character.isalpha() for character in description):
        raise ClipboardSecretError("description must briefly explain how the credential is used")
    if API_KEY_RE.fullmatch(description):
        raise ClipboardSecretError("description looks like an API key; do not paste secrets here")
    return description


def _applescript_string(value: str) -> str:
    """Quote a non-secret value for an AppleScript string literal."""

    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _run_gui_script(
    script: str,
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> str:
    """Run a native macOS dialog script without putting its contents in argv."""

    which = which or shutil.which
    osascript = which("osascript")
    if not osascript:
        raise ClipboardSecretError(
            "the native credential GUI requires macOS and osascript; "
            "use --context with --description for non-interactive use"
        )
    runner = runner or subprocess.run
    try:
        result = runner(
            [osascript],
            input=script,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClipboardSecretError("the native credential window timed out") from exc
    except OSError as exc:
        raise ClipboardSecretError("the native credential window could not be opened") from exc
    if result.returncode != 0:
        # AppleScript diagnostics can include dialog text. Keep all captured output private.
        raise ClipboardSecretError("the native credential window could not be completed")
    return result.stdout.rstrip("\r\n")


def _context_chooser_script() -> str:
    labels = ", ".join(_applescript_string(route.label) for route in secret_contexts())
    branches = "\n".join(
        (
            f"if selectedLabel is {_applescript_string(route.label)} then "
            f"return {_applescript_string(route.context_id)}"
        )
        for route in secret_contexts()
    )
    return f"""\
set selectedContext to choose from list {{{labels}}} ¬
    with title "one-chat-kit" ¬
    with prompt "Choose the key to save." ¬
    OK button name "Continue" cancel button name "Cancel" ¬
    without multiple selections allowed and empty selection allowed
if selectedContext is false then return "{GUI_CANCELLED}"
set selectedLabel to item 1 of selectedContext
{branches}
return "{GUI_CANCELLED}"
"""


def _description_dialog_script(
    route: SecretContextRoute,
    *,
    dry_run: bool,
    validation_error: Optional[str],
) -> str:
    action = "Validate clipboard" if dry_run else "Store credential"
    target = f"{route.secret_name}  •  " + (f"{route.project}/{route.config}" if route.project else "Keychain")
    explanation = (
        f"{route.label}\n{target}\n\n"
        "Copy the API key to the clipboard, then enter a short non-secret description below. "
        "The key is read only after you continue and is never displayed."
    )
    if validation_error:
        explanation = f"Please fix the description: {validation_error}\n\n{explanation}"
    return f"""\
try
    set dialogResult to display dialog {_applescript_string(explanation)} ¬
        with title "one-chat-kit" ¬
        default answer "" ¬
        buttons {{"Cancel", {_applescript_string(action)}}} ¬
        default button {_applescript_string(action)} cancel button "Cancel"
    return text returned of dialogResult
on error number -128
    return "{GUI_CANCELLED}"
end try
"""


def prompt_secret_gui(
    *,
    dry_run: bool,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Optional[SecretMenuSelection]:
    """Collect which key it is, and one line about it, through native macOS dialogs."""

    context_id = _run_gui_script(
        _context_chooser_script(),
        which=which,
        runner=runner,
    )
    if context_id == GUI_CANCELLED:
        return None
    route = resolve_secret_context(context_id)

    description = prompt_secret_description_gui(
        route,
        dry_run=dry_run,
        which=which,
        runner=runner,
    )
    if description is None:
        return None
    return SecretMenuSelection(route=route, description=description)


def prompt_secret_description_gui(
    route: SecretContextRoute,
    *,
    dry_run: bool,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Optional[str]:
    """Collect only the description when a menu item already selected the route."""

    validation_error: Optional[str] = None
    while True:
        raw_description = _run_gui_script(
            _description_dialog_script(
                route,
                dry_run=dry_run,
                validation_error=validation_error,
            ),
            which=which,
            runner=runner,
        )
        if raw_description == GUI_CANCELLED:
            return None
        try:
            return validate_description(raw_description)
        except ClipboardSecretError as exc:
            validation_error = str(exc)


def show_secret_gui_message(
    title: str,
    message: str,
    *,
    error: bool,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> None:
    """Show a safe completion alert; callers must never pass the clipboard value."""

    alert_style = "critical" if error else "informational"
    script = (
        f"display alert {_applescript_string(title)} "
        f"message {_applescript_string(message)} "
        f"as {alert_style} buttons {{\"OK\"}} default button \"OK\"\n"
    )
    _run_gui_script(script, which=which, runner=runner)


def validate_api_key(raw_value: str) -> str:
    value = raw_value.strip()
    if not value:
        raise ClipboardSecretError("clipboard is empty")
    if len(value) < 20:
        raise ClipboardSecretError("clipboard value is too short to look like an API key")
    if len(value) > 4096:
        raise ClipboardSecretError("clipboard value is too long to look like an API key")
    if any(character.isspace() for character in value):
        raise ClipboardSecretError("clipboard value contains whitespace and is not a single API key")
    if ENV_ASSIGNMENT_RE.match(value):
        raise ClipboardSecretError("clipboard must contain only the API key value, not NAME=value")
    if not API_KEY_RE.fullmatch(value):
        raise ClipboardSecretError("clipboard value contains characters not expected in an API key")
    if value.lower() in PLACEHOLDER_VALUES or len(set(value)) < 4:
        raise ClipboardSecretError("clipboard value looks like a placeholder, not an API key")
    return value


def read_clipboard(
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> str:
    which = which or shutil.which
    runner = runner or subprocess.run
    candidates: Sequence[tuple[str, Sequence[str]]] = (
        ("pbpaste", ()),
        ("wl-paste", ("--no-newline",)),
        ("xclip", ("-selection", "clipboard", "-o")),
    )
    for binary_name, args in candidates:
        binary = which(binary_name)
        if not binary:
            continue
        try:
            result = runner(
                [binary, *args],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClipboardSecretError("could not read the system clipboard") from exc
        if result.returncode != 0:
            raise ClipboardSecretError("could not read the system clipboard")
        return result.stdout
    raise ClipboardSecretError(
        "no supported clipboard reader found (expected pbpaste, wl-paste, or xclip)"
    )


def write_doppler_secret_from_clipboard(
    *,
    secret_name: str,
    project: str,
    config: str,
    dry_run: bool,
    description: Optional[str] = None,
    clipboard_reader: Optional[Callable[[], str]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> SecretWriteResult:
    """Validate a clipboard API key and optionally send it to Doppler over stdin."""

    validate_doppler_target(project, config)
    clean_description = validate_description(description) if description is not None else None

    which = which or shutil.which
    doppler = which("doppler")
    if not doppler:
        raise ClipboardSecretError(
            "Doppler CLI is required but was not found. Install it from "
            f"{DOPPLER_INSTALL_URL}, then run 'doppler login'."
        )

    if clipboard_reader is None:
        clipboard_value = read_clipboard(which=which, runner=runner)
    else:
        clipboard_value = clipboard_reader()
    api_key = validate_api_key(clipboard_value)
    if clean_description and api_key in clean_description:
        raise ClipboardSecretError("description must not contain the clipboard secret value")

    if dry_run:
        return SecretWriteResult(
            secret_name,
            project,
            config,
            True,
            description_included=bool(clean_description),
        )

    runner = runner or subprocess.run
    command = [
        doppler,
        "--silent",
        "--no-check-version",
        "secrets",
        "set",
        secret_name,
        "--project",
        project,
        "--config",
        config,
        "--no-interactive",
    ]
    try:
        result = runner(
            command,
            input=api_key,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClipboardSecretError("Doppler write timed out; no secret value was displayed") from exc
    except OSError as exc:
        raise ClipboardSecretError("Doppler CLI could not be started") from exc

    if result.returncode != 0:
        # Do not relay Doppler's captured output: a downstream error must never be able
        # to reflect the stdin value into this command's terminal or logs.
        raise ClipboardSecretError(
            f"Doppler rejected the secret write (exit {result.returncode}) for "
            f"project={project!r}, config={config!r}; check 'doppler login' and target access"
        )

    if clean_description:
        note_command = [
            doppler,
            "--silent",
            "--no-check-version",
            "secrets",
            "notes",
            "set",
            secret_name,
            "--project",
            project,
        ]
        try:
            note_result = runner(
                note_command,
                input=clean_description,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClipboardSecretError(
                "secret was stored, but Doppler could not save its description note"
            ) from exc
        if note_result.returncode != 0:
            raise ClipboardSecretError(
                "secret was stored, but Doppler rejected its description note; "
                "the secret value was not displayed"
            )

    return SecretWriteResult(
        secret_name,
        project,
        config,
        False,
        description_included=bool(clean_description),
    )


def save_to_keychain(name: str, secret_name: str, description: Optional[str], dry_run: bool) -> None:
    """Same Keychain place as `secret.py new`, so `secret.py run` and `list` know it too."""
    import secret
    api_key = validate_api_key(read_clipboard())
    note = validate_description(description) if description else ""
    if note and api_key in note:
        raise ClipboardSecretError("description must not contain the clipboard secret value")
    if dry_run:
        return
    try:
        secret.keychain_save(name, secret_name, api_key, note)
    except secret.PasswordError as exc:
        raise ClipboardSecretError(str(exc)) from exc
    secret.save_index({"site": name, "username": secret_name, "status": note or "API key"})


def command(args) -> int:
    """`secret.py paste [name]`"""
    gui = not args.name
    try:
        if gui:
            chosen = prompt_secret_gui(dry_run=args.dry_run)
            if chosen is None:
                print("やめました")
                return 1
            route, description = chosen.route, chosen.description
        else:
            description = args.description
            try:
                route = resolve_secret_context(args.name)
            except ClipboardSecretError:      # any other name is fine: it goes to the Keychain
                name = args.name.strip().lower()
                if not TARGET_RE.fullmatch(name):
                    raise ClipboardSecretError("the name may contain only letters, numbers, underscores, or hyphens")
                route = SecretContextRoute(name, name, "", "api-key")
        if route.project:
            write_doppler_secret_from_clipboard(secret_name=route.secret_name, project=route.project, config=route.config,
                                                dry_run=args.dry_run, description=description)
        else:
            save_to_keychain(route.context_id, route.secret_name, description, args.dry_run)
    except ClipboardSecretError as exc:
        if gui:
            show_secret_gui_message("one-chat-kit", str(exc), error=True)
        print(f"secret: {exc}", file=sys.stderr)
        return 2
    where = f"Doppler {route.project}/{route.config}" if route.project else "キーチェーン"
    said = f"{route.context_id}: 形は正しいキーです。まだ保存していません" if args.dry_run else f"{route.context_id} を{where}に入れました。キーは表示していません"
    if gui:
        show_secret_gui_message("one-chat-kit", said, error=False)
    print(said)
    return 0
