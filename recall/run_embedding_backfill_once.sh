#!/usr/bin/env bash
set -Eeuo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${ONE_CHAT_KIT_DATA:-$HOME/.local/share/one-chat-kit}"
DB="$DATA/agent-memory.db"
LOG_DIR="$DATA/logs"
RUN_ID="${RUN_ID:-$(date +%Y%m%dT%H%M%S)}"
LOG_FILE="${LOG_FILE:-$LOG_DIR/embedding-backfill-$RUN_ID.log}"
OLLAMA_LOG="${OLLAMA_LOG:-$LOG_DIR/embedding-backfill-ollama-$RUN_ID.log}"
STATUS_FILE="$LOG_DIR/embedding-backfill.status"
PID_FILE="$LOG_DIR/embedding-backfill.pid"
INDEX_PID_FILE="$LOG_DIR/embedding-backfill-index.pid"
OLLAMA_PID_FILE="$LOG_DIR/embedding-backfill-ollama.pid"

export PATH="$PATH:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SQLITE="$(command -v sqlite3)" || { echo "sqlite3 が要ります" >&2; exit 1; }
OLLAMA="$(command -v ollama)" || { echo "Ollama が要ります: brew install ollama のあと、ollama pull bge-m3" >&2; exit 1; }

mkdir -p "$LOG_DIR"
exec >> "$LOG_FILE" 2>&1

log() {
  printf '[embedding-backfill] %s %s\n' "$(date -Iseconds)" "$*"
}

# The fswatch indexer writes agent-memory.db every few seconds. Without a busy
# timeout the CLI gives up the instant it meets that writer ("Error: in prepare,
# database is locked (5)") and, under `set -e`, kills the whole hourly run before
# it embeds anything. Wait for the writer instead; these are read-only counting queries.
sqlite_ro() {
  "$SQLITE" -cmd ".timeout 60000" "$DB" "$@"
}

embeddable_missing() {
  sqlite_ro "SELECT COUNT(*) FROM convo_entries WHERE embedding IS NULL AND length(content)>=20 AND kind IN ('title','last_prompt','history','user','assistant');"
}

count_summary() {
  sqlite_ro "SELECT printf('total=%d with_embedding=%d without_embedding=%d', COUNT(*), SUM(embedding IS NOT NULL), SUM(embedding IS NULL)) FROM convo_entries; SELECT printf('embeddable_missing=%d', COUNT(*)) FROM convo_entries WHERE embedding IS NULL AND length(content)>=20 AND kind IN ('title','last_prompt','history','user','assistant');"
}

write_status() {
  local state="$1"
  local counts
  counts="$(count_summary 2>/dev/null || true)"
  {
    printf 'state=%s\n' "$state"
    printf 'run_id=%s\n' "$RUN_ID"
    printf 'pid=%s\n' "$$"
    printf 'index_pid=%s\n' "${INDEX_PID:-}"
    printf 'ollama_pid=%s\n' "${OLLAMA_PID:-}"
    printf 'started_at=%s\n' "$STARTED_AT"
    printf 'updated_at=%s\n' "$(date -Iseconds)"
    printf 'log=%s\n' "$LOG_FILE"
    printf 'ollama_log=%s\n' "$OLLAMA_LOG"
    printf '%s\n' "$counts"
  } > "$STATUS_FILE"
}

progress_loop() {
  while true; do
    write_status "RUNNING"
    sleep 300
  done
}

cleanup() {
  local rc=$?
  trap - EXIT
  set +e

  if [[ -n "${MONITOR_PID:-}" ]] && kill -0 "$MONITOR_PID" 2>/dev/null; then
    kill "$MONITOR_PID" 2>/dev/null
    wait "$MONITOR_PID" 2>/dev/null
  fi

  if [[ "$rc" -eq 0 ]]; then
    write_status "COMPLETED"
    log "Completed successfully."
  else
    write_status "FAILED"
    log "Failed with exit code $rc."
  fi

  if [[ "${OWN_OLLAMA:-0}" == "1" ]]; then
    "$OLLAMA" stop bge-m3:latest >/dev/null 2>&1 || true
    if [[ -n "${OLLAMA_PID:-}" ]] && kill -0 "$OLLAMA_PID" 2>/dev/null; then
      kill "$OLLAMA_PID" 2>/dev/null
      wait "$OLLAMA_PID" 2>/dev/null
    fi
  fi

  rm -f "$PID_FILE" "$INDEX_PID_FILE"
  exit "$rc"
}

STARTED_AT="$(date -Iseconds)"
trap cleanup EXIT

if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  log "Another embedding backfill is already running with pid $(cat "$PID_FILE")."
  trap - EXIT
  exit 0
fi

echo "$$" > "$PID_FILE"
# 初めて動かすときは、数える前に索引を作る
[[ -f "$DB" ]] || "$HERE/index-once.sh" --no-vectors
write_status "STARTING"
log "Starting one-shot embedding backfill run_id=$RUN_ID."
log "Initial counts:"
count_summary | sed 's/^/[embedding-backfill] /'

OWN_OLLAMA=0
if curl -fsS --max-time 2 http://localhost:11434/api/version >/dev/null 2>&1; then
  log "Using existing Ollama server on localhost:11434; this runner will not stop it."
else
  OWN_OLLAMA=1
  log "Starting private Ollama server."
  OLLAMA_KEEP_ALIVE=5m OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NUM_PARALLEL=1 "$OLLAMA" serve \
    > >(grep -v 'init: embeddings required but some input tokens were not marked as outputs' >> "$OLLAMA_LOG") \
    2>&1 &
  OLLAMA_PID=$!
  echo "$OLLAMA_PID" > "$OLLAMA_PID_FILE"

  for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 http://localhost:11434/api/version >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
  curl -fsS --max-time 2 http://localhost:11434/api/version >/dev/null
fi

progress_loop &
MONITOR_PID=$!

stalled_passes=0
previous_missing=""
while true; do
  missing_before="$(embeddable_missing)"
  write_status "RUNNING"

  # Always run at least one ingest/backfill pass — the indexer is what discovers
  # new transcripts, and embeddable_missing only counts already-indexed rows.
  # (The fswatch watcher ingests in real time; this is the hourly backstop +
  # embedder.) Routed through index-once.sh so it can't collide with the watcher.
  log "Starting ingest/backfill pass; embeddable_missing=$missing_before."
  "$HERE/index-once.sh" --embed-messages --backfill-vectors &
  INDEX_PID=$!
  echo "$INDEX_PID" > "$INDEX_PID_FILE"
  wait "$INDEX_PID"
  INDEX_PID=""
  rm -f "$INDEX_PID_FILE"

  missing_after="$(embeddable_missing)"
  log "Finished pass; embeddable_missing=$missing_after."
  if [[ "$missing_after" == "0" ]]; then
    break
  fi

  if [[ "$missing_after" == "$previous_missing" ]]; then
    stalled_passes=$((stalled_passes + 1))
  else
    stalled_passes=0
  fi
  previous_missing="$missing_after"
  if [[ "$stalled_passes" -ge 3 ]]; then
    log "Embedding count stopped decreasing after 3 passes; leaving status as failed for inspection."
    exit 1
  fi

  sleep 30
done

log "Final counts:"
count_summary | sed 's/^/[embedding-backfill] /'
