#!/usr/bin/env bash
# agent_git.sh <agent-dir> ["<commit message>"] — commit an agent's OWN changes to its OWN git repo.
#
# Every agent folder is a standalone git repo. The kit ignores experts/people/*/, so an
# agent's self-updates (custom.md, notes/, ledgers, generated artifacts) never enter the kit's
# history and never collide with another agent's commit.
#
# Prints the short commit hash on its own line, or "none" when there was nothing to commit.
# Revert later:  git -C <agent-dir> revert <hash>
#
# Deliberately does NOT pull, rebase, push, or touch any remote. These repos are local-only:
# reversibility is the goal, distribution is not. If an agent ever needs a remote, add it to that
# one agent's repo explicitly — never to this shared helper.
set -uo pipefail

DIR="${1:-}"
if [[ -z "$DIR" || ! -d "$DIR" ]]; then
  echo "usage: agent_git.sh <agent-dir> [\"<commit message>\"]" >&2
  echo "none"; exit 1
fi
DIR="$(cd "$DIR" && pwd)"
SLUG="$(basename "$DIR")"
MSG="${2:-$SLUG: self-update}"

# Self-healing: a fresh clone, a newly scaffolded agent, or a folder someone copied in has no repo
# yet. Initialise on first use rather than making every caller check.
if [[ ! -d "$DIR/.git" ]]; then
  git -C "$DIR" init -q -b main || { echo "none"; exit 1; }
fi

# Stage everything inside this agent (its own .gitignore decides what is state vs source).
git -C "$DIR" add -A >/dev/null 2>&1 || true

if git -C "$DIR" diff --cached --quiet 2>/dev/null && \
   git -C "$DIR" rev-parse --verify -q HEAD >/dev/null 2>&1; then
  echo "none"; exit 0
fi

git -C "$DIR" commit -q -m "$MSG" --trailer "Automated-by: $SLUG" >/dev/null 2>&1 || { echo "none"; exit 1; }
git -C "$DIR" rev-parse --short HEAD
