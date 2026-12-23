#!/usr/bin/env bash
# Event-driven transcript ingestion with per-file debounce + incremental append.
#
# fswatch reports changed Claude/Codex transcripts. Instead of ingesting on every
# event, a file is marked "dirty" and only ingested once it has been QUIET for
# SETTLE seconds (per-file — a busy session never holds up a settled one). The
# ingest is INCREMENTAL: only the bytes appended since last time are parsed and
# inserted (no whole-file re-read, no delete+reinsert). Embeddings stay batched in
# the hourly job, which also re-hashes every file and corrects any incremental
# drift (self-healing backstop).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${ONE_CHAT_KIT_DATA:-$HOME/.local/share/one-chat-kit}"
# Every folder named in the settings (kit_config.py). A new account folder is picked up by the hourly
# full sweep, and here on the next restart.
WATCH_ROOTS=()
while IFS= read -r d; do
  [ -d "$d" ] && WATCH_ROOTS+=("$d")
done < <("${ONE_CHAT_KIT_PYTHON:-python3}" "$HERE/agent_convo_index.py" --print-roots)
if [ "${#WATCH_ROOTS[@]}" = 0 ]; then echo "Claude Code も Codex も、会話の記録がまだありません" >&2; exit 1; fi
FSWATCH="$(command -v fswatch)" || { echo "fswatch が要ります: brew install fswatch" >&2; exit 1; }
LOG="$DATA/logs/convo-watch.log"
PENDING="$DATA/logs/convo-watch.pending"
SETTLE=10          # seconds a file must be quiet before it is ingested
SWEEP_INTERVAL=3   # how often the sweeper checks for settled files

mkdir -p "$DATA/logs" "$PENDING"
ts() { date -Iseconds; }

# Catch up anything written while the watcher was down (full sweep, no embeddings).
# --nowait: if an hourly full-sweep already holds the lock it covers the same
# catch-up, so a restart during an hourly run starts watching immediately.
echo "[convo-watch] $(ts) starting; cold-start catch-up sweep" >> "$LOG"
nice -n 10 "$HERE/index-once.sh" --nowait --no-vectors >> "$LOG" 2>&1 || true
# cold-start covered catch-up; start debounce fresh. find, not rm "$PENDING"/*:
# past ~10k markers the glob exceeds the argument limit and nothing was removed.
find "$PENDING" -type f -delete 2>/dev/null || true

# Sweeper: ingest files that have been quiet for >= SETTLE seconds, incrementally.
sweeper() {
  local ref="$PENDING/.settle_ref" marker inflight path
  while true; do
    sleep "$SWEEP_INTERVAL"
    touch -t "$(date -v-${SETTLE}S +%Y%m%d%H%M.%S)" "$ref" 2>/dev/null || continue
    find "$PENDING" -type f ! -name '.*' ! -name '*.ingesting' ! -newer "$ref" 2>/dev/null \
    | while IFS= read -r marker; do
        inflight="$marker.ingesting"
        mv "$marker" "$inflight" 2>/dev/null || continue   # atomically claim it
        path="$(cat "$inflight" 2>/dev/null)"
        if [ -z "$path" ] || [ ! -f "$path" ]; then
          rm -f "$inflight"
          continue
        fi
        # Blocking ingest (waits for the lock instead of skipping). Only drop the
        # marker on success; on failure restore it and reset its settle timer, so
        # a held lock or a transient error never loses the dirty signal.
        if nice -n 10 "$HERE/index-once.sh" --no-vectors --incremental --file "$path" >> "$LOG" 2>&1; then
          rm -f "$inflight"
        else
          mv "$inflight" "$marker" 2>/dev/null && touch "$marker" 2>/dev/null || rm -f "$inflight"
        fi
      done
  done
}

sweeper &
SWEEPER_PID=$!
trap 'kill "$SWEEPER_PID" 2>/dev/null || true' EXIT

# fswatch: mark each changed transcript dirty (atomic write; mtime = last activity).
echo "[convo-watch] $(ts) watching (settle=${SETTLE}s)" >> "$LOG"
"$FSWATCH" -0 -r --latency 2 "${WATCH_ROOTS[@]}" \
| while IFS= read -r -d '' path; do
    case "$path" in
      *.jsonl)
        h="$(printf '%s' "$path" | md5 -q)"
        printf '%s' "$path" > "$PENDING/.$h.tmp" && mv "$PENDING/.$h.tmp" "$PENDING/$h"
        ;;
    esac
  done

echo "[convo-watch] $(ts) fswatch exited" >> "$LOG"
