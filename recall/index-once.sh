#!/usr/bin/env bash
# Single-flight wrapper around agent_convo_index.py.
#
# Both the fswatch watcher (surgical --file ingests) and the hourly embedding
# job run the indexer. SQLite (WAL) allows only one writer at a time, so this
# wrapper serialises them with a portable mkdir lock — no two indexer processes
# write the DB concurrently.
#
#   index-once.sh [--nowait] <agent_convo_index.py args...>
#
# --nowait : if the lock is held, exit 0 immediately instead of waiting. Used by
#            the watcher (a held lock means the hourly full-sweep is running and
#            will ingest the file anyway; the next fswatch event re-tries).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${ONE_CHAT_KIT_DATA:-$HOME/.local/share/one-chat-kit}"
LOCK="$DATA/logs/agent-convo-index.lockdir"
HOLDER="$DATA/logs/agent-convo-index.pid"
PY="${ONE_CHAT_KIT_PYTHON:-python3}"

nowait=0
if [ "${1:-}" = "--nowait" ]; then nowait=1; shift; fi

mkdir -p "$DATA/logs"

until mkdir "$LOCK" 2>/dev/null; do
  # Steal a lock that is >30 min old and whose owner no longer runs.
  holder="$(cat "$HOLDER" 2>/dev/null || true)"
  if [ -n "$(find "$LOCK" -prune -mmin +30 2>/dev/null)" ] && ! { [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; }; then
    rmdir "$LOCK" 2>/dev/null || true
    continue
  fi
  [ "$nowait" = 1 ] && exit 75   # EX_TEMPFAIL: lock held, caller may retry
  sleep 1
done
echo "$$" > "$HOLDER"
trap 'rm -f "$HOLDER"; rmdir "$LOCK" 2>/dev/null || true' EXIT

"$PY" "$HERE/agent_convo_index.py" "$@"
rc=$?
exit "$rc"
