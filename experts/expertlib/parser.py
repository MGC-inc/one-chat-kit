"""The command line of expert.py."""
from __future__ import annotations

import argparse

from . import ref, wiki
from .agents import MODE_CANDIDATES, command_agent, command_ref, command_wiki, command_wikis


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="expert.py", description="専門の担当AIを作って呼び出す")
    agent_sub = parser.add_subparsers(dest="agent_command", required=True)
    agent_new = agent_sub.add_parser("new", help="Create an agent from a free-text intake prompt (links inline)")
    agent_new.add_argument("prompt", help="Intake prompt describing the agent; put source URLs inline")
    agent_new.add_argument("--slug", help="Override the derived kebab-case slug")
    agent_new.add_argument("--mode", default="deep", choices=sorted(MODE_CANDIDATES), help="Default routing mode for the agent")
    agent_new.add_argument("--auto", action="store_true", help="Let your own claude/codex build it now, instead of printing the protocol")
    agent_new.add_argument("--prefer")
    agent_new.add_argument("--timeout", type=int, default=1200)
    agent_new.add_argument("--force", action="store_true")
    agent_new.add_argument("--json", action="store_true")
    agent_new.set_defaults(func=command_agent)

    agent_child = agent_sub.add_parser(
        "child",
        help="Create a child agent that inherits everything from <parent> and adds one client's material",
    )
    agent_child.add_argument("parent", help="Parent agent slug (top level), e.g. estimate-checker")
    agent_child.add_argument("client", help="Client or project name; the new slug is <parent>/<client>")
    agent_child.add_argument("--name", help="Display name (default: '<parent name> — <client>')")
    agent_child.add_argument("--purpose", help="One-line purpose (default: parent's purpose + client)")
    agent_child.set_defaults(func=command_agent)
    agent_run = agent_sub.add_parser("run", help="Run an agent persona against a prompt")
    agent_run.add_argument("slug")
    agent_run.add_argument("prompt")
    agent_run.add_argument("--mode", choices=sorted(MODE_CANDIDATES), help="Override the agent's default_mode")
    agent_run.add_argument("--prefer")
    agent_run.add_argument("--cwd")
    agent_run.add_argument("--timeout", type=int, default=600)
    agent_run.add_argument("--with-refs", action="store_true", help="Also inline captured references into the system preamble")
    agent_run.add_argument("--web", action="store_true")
    agent_run.add_argument("--write", action="store_true")
    agent_run.add_argument("--output")
    agent_run.add_argument("--force", action="store_true")
    agent_run.add_argument("--no-fallback", action="store_true", help="Only attempt the requested or first-routed provider/model")
    agent_run.add_argument("--json", action="store_true")
    agent_run.add_argument("--detach", action="store_true", help="Run fully detached and print the run id + tail command")
    agent_run.add_argument("--keep", metavar="NAME",
                           help="Claude only: keep one session per agent+NAME and continue it on the next call (sends only the "
                                "new request; earlier turns come from the prompt cache). Agents with runtime.keep_session do this "
                                "by default under the name 'default'.")
    agent_run.add_argument("--fresh", action="store_true", help="Drop the kept session first and start a new one (clears its context)")
    agent_run.set_defaults(func=command_agent)

    agent_runs = agent_sub.add_parser("runs", help="List observable agent runs")
    agent_runs.add_argument("--active", action="store_true", help="Show only running runs")
    agent_runs.add_argument("--slug")
    agent_runs.add_argument("--limit", type=int, default=50)
    agent_runs.add_argument("--json", action="store_true")
    agent_runs.set_defaults(func=command_agent)

    agent_tail = agent_sub.add_parser("tail", help="Print or follow an agent run stream log")
    agent_tail.add_argument("run_id", help="run id, or latest")
    agent_tail.add_argument("-f", "--follow", action="store_true")
    agent_tail.add_argument("-n", "--lines", type=int, default=10)
    agent_tail.add_argument("--slug")
    agent_tail.add_argument("--stderr", action="store_true")
    agent_tail.set_defaults(func=command_agent)

    agent_kill = agent_sub.add_parser("kill", help="SIGTERM a running agent run")
    agent_kill.add_argument("run_id")
    agent_kill.set_defaults(func=command_agent)

    agent_chat = agent_sub.add_parser("chat", help="Multi-turn chat with an agent persona")
    agent_chat.add_argument("slug")
    agent_chat.add_argument("--session-id", required=True)
    agent_chat.add_argument("--message", required=True)
    agent_chat.add_argument("--mode", choices=sorted(MODE_CANDIDATES))
    agent_chat.add_argument("--prefer")
    agent_chat.add_argument("--cwd")
    agent_chat.add_argument("--timeout", type=int, default=120)
    agent_chat.add_argument("--force", action="store_true")
    agent_chat.add_argument("--json", action="store_true")
    agent_chat.set_defaults(func=command_agent)

    agent_list = agent_sub.add_parser("list", help="List agent personas")
    agent_list.add_argument("--json", action="store_true")
    agent_list.add_argument(
        "--include-private",
        action="store_true",
        help="Also list agents marked visibility: private (hidden by default)",
    )
    agent_list.add_argument("--meta", action="store_true", help="Only main agents (agent.yaml has an enabled meta: block)")
    agent_list.set_defaults(func=command_agent)

    agent_load = agent_sub.add_parser("load", help="Print a main agent's files for the calling chat to read and become, and record it")
    agent_load.add_argument("slug", nargs="?")
    agent_load.add_argument("--none", metavar="REASON", help="Record that no main agent fits this chat")
    agent_load.add_argument("--session", help="Chat session id (default: taken from the environment)")
    agent_load.add_argument("--json", action="store_true")
    agent_load.set_defaults(func=command_agent)

    agent_meta_index = agent_sub.add_parser("meta-index", help="Rebuild the main-agent index read by the lookup hook")
    agent_meta_index.add_argument("--json", action="store_true")
    agent_meta_index.set_defaults(func=command_agent)

    agent_catalog = agent_sub.add_parser(
        "catalog", help="List the tracked dictionary of known agents without installing them")
    agent_catalog.add_argument("--refresh", action="store_true",
                               help="Update ~/.config/one-chat-kit/agent-catalog.yaml from currently installed local agents")
    agent_catalog.add_argument("--json", action="store_true")
    agent_catalog.set_defaults(func=command_agent)

    agent_install = agent_sub.add_parser("install", help="Clone or fast-forward one cataloged agent into people/<slug>")
    agent_install.add_argument("slug", nargs="?", help="Agent slug to install")
    agent_install.add_argument("--all", action="store_true", help="Install every catalog entry that has a repo")
    agent_install.add_argument("--no-pull", action="store_true", help="If already installed, do not run git pull")
    agent_install.add_argument("--force", action="store_true", help="Allow an existing non-git destination")
    agent_install.add_argument("--json", action="store_true")
    agent_install.set_defaults(func=command_agent)

    agent_show = agent_sub.add_parser("show", help="Show an agent manifest + references")
    agent_show.add_argument("slug")
    agent_show.add_argument("--json", action="store_true")
    agent_show.set_defaults(func=command_agent)

    agent_validate = agent_sub.add_parser("validate", help="Validate an agent's structure")
    agent_validate.add_argument("slug")
    agent_validate.add_argument("--json", action="store_true")
    agent_validate.set_defaults(func=command_agent)

    agent_link = agent_sub.add_parser(
        "link", help="Register an agent folder that lives outside people/ (e.g. its own GitHub project)")
    agent_link.add_argument("path", help="Path to the agent folder (the one holding agent.yaml)")
    agent_link.add_argument("--as", dest="as_slug", help="Slug to expose it as (default: agent.yaml slug, else folder name)")
    agent_link.add_argument("--force", action="store_true", help="Repoint an existing link / shadow a same-named folder in people/")
    agent_link.add_argument("--json", action="store_true")
    agent_link.set_defaults(func=command_agent)

    agent_unlink = agent_sub.add_parser("unlink", help="Forget a linked agent (its folder is left alone)")
    agent_unlink.add_argument("slug")
    agent_unlink.add_argument("--json", action="store_true")
    agent_unlink.set_defaults(func=command_agent)

    agent_links = agent_sub.add_parser("links", help="List agents linked in from outside this repo")
    agent_links.add_argument("--check", action="store_true",
                             help="Grade each linked folder (gone / not an agent / uncommitted / unpushed) "
                                  "and tell you (settings.json `notify`) when one changes.")
    agent_links.add_argument("--no-notify", action="store_true", help="With --check: report only, post nothing")
    agent_links.add_argument("--json", action="store_true")
    agent_links.set_defaults(func=command_agent)

    agent_eject = agent_sub.add_parser(
        "eject", help="Turn an agent into a standalone project that runs WITHOUT this kit")
    agent_eject.add_argument("slug")
    agent_eject.add_argument("--to", help="Where to create it (default: ./<slug>)")
    agent_eject.add_argument("--remote", help="git remote to attach — how this parent later reads "
                                              "its check-ins and publishes updates")
    agent_eject.add_argument("--model", default="claude-opus-5",
                             help="Model the standalone agent calls directly (default: claude-opus-5)")
    agent_eject.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    agent_eject.add_argument("--max-tokens", type=int, default=16000)
    agent_eject.add_argument("--bind", action="append", choices=["host", "path", "remote"],
                             help="Which parts of 'where it lives' are load-bearing (repeatable; "
                                  "default host+path+remote). Drop `path` for a container that "
                                  "gets a new mount each deploy.")
    agent_eject.add_argument("--force", action="store_true", help="Eject again / into a non-empty folder")
    agent_eject.add_argument("--json", action="store_true")
    agent_eject.set_defaults(func=command_agent)

    agent_babies = agent_sub.add_parser("babies", help="Agents ejected from here — where they live, and whether they still do")
    agent_babies.add_argument("--verify", action="store_true",
                              help="Read each one's signed check-in, confirm it is still where it "
                                   "declared, and tell you (settings.json `notify`) when that changes")
    agent_babies.add_argument("--no-notify", action="store_true", help="With --verify: report only, post nothing")
    agent_babies.add_argument("--export-watch", action="store_true",
                              help="Write watch.yaml for the always-on dead-man's switch")
    agent_babies.add_argument("--out", help="With --export-watch: write somewhere other than watch.yaml")
    agent_babies.add_argument("--forget", metavar="SLUG", help="Stop tracking an ejected agent (its folder is left alone)")
    agent_babies.add_argument("--drop-secret", action="store_true",
                              help="With --forget: also discard its signing secret (it can then never be verified or updated again)")
    agent_babies.add_argument("--json", action="store_true")
    agent_babies.set_defaults(func=command_agent)

    agent_push = agent_sub.add_parser("push", help="Publish this parent's prompt + runtime to an ejected agent (signed)")
    agent_push.add_argument("slug")
    agent_push.add_argument("--no-push", action="store_true", help="Commit locally; do not push to its remote")
    agent_push.add_argument("--json", action="store_true")
    agent_push.set_defaults(func=command_agent)

    agent_rehome = agent_sub.add_parser("rehome", help="Issue a one-use token letting an ejected agent claim a new home")
    agent_rehome.add_argument("slug")
    agent_rehome.add_argument("--ttl", type=int, default=60, help="Minutes the token stays valid (default 60)")
    agent_rehome.add_argument("--json", action="store_true")
    agent_rehome.set_defaults(func=command_agent)

    agent_review = agent_sub.add_parser("review", help="Judge an agent's BEHAVIOR against the 共通 AGENT_STANDARDS.md (LLM judge)")
    agent_review.add_argument("slug", nargs="?", help="agent slug (omit and use --all)")
    agent_review.add_argument("--all", action="store_true", help="review every agent")
    agent_review.add_argument("--timeout", type=int, default=300)
    agent_review.add_argument("--json", action="store_true")
    agent_review.set_defaults(func=command_agent)

    agent_fetch = agent_sub.add_parser("fetch-prompt", help="Print the agent's own prompt (its AGENT.md)")
    agent_fetch.add_argument("slug")
    agent_fetch.add_argument("--composed", action="store_true", help="Print the full composed system preamble (AGENT.md + captured references)")
    agent_fetch.add_argument("--json", action="store_true")
    agent_fetch.set_defaults(func=command_agent)

    agent_edit = agent_sub.add_parser("edit", help="Surgically edit a prompt — change only what you ask, preserve the rest")
    agent_edit.add_argument("slug")
    agent_edit.add_argument("instruction", help="What to change (only this changes)")
    agent_edit.add_argument("--input", help="Prompt to edit: a file path, or - for stdin")
    agent_edit.add_argument("--self", dest="use_self", action="store_true", help="Edit the agent's own AGENT.md")
    agent_edit.add_argument("--diff", action="store_true", help="Also print a unified diff of what changed")
    agent_edit.add_argument("--write", action="store_true", help="With --self, write the edit back to AGENT.md (backup kept)")
    agent_edit.add_argument("--mode", choices=sorted(MODE_CANDIDATES))
    agent_edit.add_argument("--prefer")
    agent_edit.add_argument("--timeout", type=int, default=300)
    agent_edit.add_argument("--force", action="store_true")
    agent_edit.add_argument("--json", action="store_true")
    agent_edit.set_defaults(func=command_agent)

    agent_shorten = agent_sub.add_parser("shorten", help="Shorten a prompt to a target 文字数 under strict global+local criteria")
    agent_shorten.add_argument("slug")
    agent_shorten.add_argument("--max", type=int, required=True, help="Target maximum 文字数 (characters)")
    agent_shorten.add_argument("--input", help="Prompt to shorten: a file path, or - for stdin")
    agent_shorten.add_argument("--self", dest="use_self", action="store_true", help="Shorten the agent's own AGENT.md")
    agent_shorten.add_argument("--diff", action="store_true", help="Also print a unified diff of what changed")
    agent_shorten.add_argument("--write", action="store_true", help="With --self, write back to AGENT.md (backup kept)")
    agent_shorten.add_argument("--mode", choices=sorted(MODE_CANDIDATES))
    agent_shorten.add_argument("--prefer")
    agent_shorten.add_argument("--timeout", type=int, default=300)
    agent_shorten.add_argument("--force", action="store_true")
    agent_shorten.add_argument("--json", action="store_true")
    agent_shorten.set_defaults(func=command_agent)

    agent_research = agent_sub.add_parser("research", help="Find, vet, and capture additional sources under the research policy")
    agent_research.add_argument("slug")
    agent_research.add_argument("topic", help="What to find / research topic")
    agent_research.add_argument("--max-sources", type=int, default=3, dest="max_sources", help="Max new sources to accept")
    agent_research.add_argument("--mode", choices=sorted(MODE_CANDIDATES))
    agent_research.add_argument("--prefer")
    agent_research.add_argument("--timeout", type=int, default=1200)
    agent_research.add_argument("--force", action="store_true")
    agent_research.add_argument("--json", action="store_true")
    agent_research.set_defaults(func=command_agent)

    agent_tasks = agent_sub.add_parser("tasks", help="List an agent's tasks and their model routing")
    agent_tasks.add_argument("slug")
    agent_tasks.add_argument("--json", action="store_true")
    agent_tasks.set_defaults(func=command_agent)

    agent_sub.add_parser("protocol", help="Print the BUILD PROTOCOL + template + validator").set_defaults(func=command_agent)

    ref.register_parser(agent_sub)
    wiki.register_parser(agent_sub)
    for name, func in (("ref", command_ref), ("wiki", command_wiki), ("wikis", command_wikis)):
        if name in agent_sub.choices:
            agent_sub.choices[name].set_defaults(func=func)
    return parser
