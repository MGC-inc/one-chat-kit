#!/usr/bin/env python3
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import glob
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import struct
import sys
import time
from typing import Any, Iterable
from urllib import error, request
from zoneinfo import ZoneInfo

from kit_config import DATA_DIR, DEFAULTS, load_registry, private_dir


DEFAULT_DATA_ROOT = DATA_DIR
DEFAULT_DB_PATH = DEFAULT_DATA_ROOT / "agent-memory.db"
DEFAULT_EMBED_MODEL = "bge-m3"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/embeddings"
DEFAULT_OLLAMA_KEEP_ALIVE = "5m"
DEFAULT_EMBED_BATCH_SIZE = 32
DEFAULT_EMBED_CONCURRENCY = 1
DEFAULT_MAX_CONTENT_CHARS = 1600
DEFAULT_CHUNK_OVERLAP_CHARS = 240
LOCAL_TIMEZONE = str(load_registry()["context_index"].get("timezone") or DEFAULTS["context_index"]["timezone"])
LOCK_DIR = DATA_DIR / "logs" / "agent-convo-index.lockdir"   # index-once.sh と同じ場所
LOCK_PID = DATA_DIR / "logs" / "agent-convo-index.pid"       # who holds it
# 鍵やパスワードらしい文字は、索引に入れる前に伏せる（完全ではない。大事な鍵は会話に貼らないこと）
SECRET = re.compile(
    r"(?:sk|pk|ghp|gho|xox[abp]|AKIA|AIza)[-_A-Za-z0-9]{12,}"
    r"|(?i:(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*)\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
INCLUDE_TOOL_OUTPUT = bool(load_registry()["conversation_index"].get("include_tool_output"))


@dataclass
class Entry:
    provider: str
    file_path: str
    session_id: str
    title: str
    cwd: str
    timestamp: str
    kind: str
    role: str
    content: str


def log(message: str) -> None:
    sys.stderr.write(f"[agent-convo-index] {datetime.now().isoformat(timespec='seconds')} {message}\n")


def load_index_config(registry: dict[str, Any]) -> dict[str, Any]:
    config = registry.get("conversation_index", {})
    if not isinstance(config, dict):
        config = {}
    return {
        "db_path": Path(str(config.get("db_path", DEFAULT_DB_PATH))),
        "embedding_model": str(config.get("embedding_model", DEFAULT_EMBED_MODEL)),
        "ollama_url": str(config.get("ollama_url", DEFAULT_OLLAMA_URL)),
        "ollama_keep_alive": str(config.get("ollama_keep_alive", DEFAULT_OLLAMA_KEEP_ALIVE)),
        "embedding_batch_size": int(config.get("embedding_batch_size", DEFAULT_EMBED_BATCH_SIZE)),
        "embedding_concurrency": int(config.get("embedding_concurrency", DEFAULT_EMBED_CONCURRENCY)),
        "max_content_chars": int(config.get("max_content_chars", DEFAULT_MAX_CONTENT_CHARS)),
        "chunk_overlap_chars": int(config.get("chunk_overlap_chars", DEFAULT_CHUNK_OVERLAP_CHARS)),
    }


def _env_truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def current_session_ids() -> list[str]:
    """Session ids of the live agent session(s) driving the current process.

    Recall tools exclude these so a session never surfaces its own in-progress
    turns ("self-pollution"): the convo watcher indexes the live transcript
    continuously, so without this a mid-session search would echo back the very
    conversation the agent is already holding in context. Resolution order:

      * AGENT_CHAT_SEARCH_INCLUDE_CURRENT truthy -> exclude nothing (opt back in)
      * AGENT_CHAT_SEARCH_EXCLUDE_SESSIONS      -> explicit comma-separated ids
      * CLAUDE_CODE_SESSION_ID                  -> the host Claude Code session

    Reading from the environment (rather than argv) lets the value propagate
    into child processes such as the ``--ask`` retriever automatically, and lets
    hosts that expose no session env var opt in via the EXCLUDE_SESSIONS var.
    """
    if _env_truthy(os.environ.get("AGENT_CHAT_SEARCH_INCLUDE_CURRENT")):
        return []
    raw_ids: list[str] = list((os.environ.get("AGENT_CHAT_SEARCH_EXCLUDE_SESSIONS", "") or "").split(","))
    raw_ids.append(os.environ.get("CLAUDE_CODE_SESSION_ID", "") or "")
    seen: set[str] = set()
    session_ids: list[str] = []
    for raw in raw_ids:
        sid = raw.strip()
        if sid and sid not in seen:
            seen.add(sid)
            session_ids.append(sid)
    return session_ids


def session_exclusion_sql(column: str, session_ids: list[str]) -> tuple[str, list[str]]:
    """Build a ``<column> NOT IN (?, ?, ...)`` fragment plus its bind params for
    excluding the given session ids. Returns ("", []) when there is nothing to
    exclude, so callers can append the fragment unconditionally."""
    if not session_ids:
        return "", []
    placeholders = ",".join("?" for _ in session_ids)
    return f"{column} NOT IN ({placeholders})", list(session_ids)


def normalize_text(value: str) -> str:
    return " ".join(value.strip().split())


def redact(value: str) -> str:
    return SECRET.sub("［伏せ字］", value)


def split_short_terms(expression: str) -> tuple[str, list[str]]:
    """The trigram index (needed for Japanese, which has no spaces) cannot match words under three
    characters. Split an expression of quoted terms into what the index can match and the short words
    that must be looked up in the text itself."""
    terms = [term.replace('""', '"') for term in re.findall(r'"((?:[^"]|"")*)"', expression)]
    joiner = " OR " if '" OR "' in expression else " "
    long_terms = ['"' + term.replace('"', '""') + '"' for term in terms if len(term) >= 3]
    short_terms = [term for term in terms if term and len(term) < 3]
    if joiner == " OR " and long_terms:
        short_terms = []
    return joiner.join(long_terms), short_terms


def fts_source(fts_table: str, alias: str, expression: str) -> tuple[str, str, str, list[str]]:
    """(rank and snippet columns, FROM clause, WHERE clause, bind values) for one expression."""
    base = fts_table[: -len("_fts")]
    match, short_terms = split_short_terms(expression)
    where = [f"(instr(lower({alias}.content), lower(?)) > 0 OR instr(lower(coalesce({alias}.title, '')), lower(?)) > 0)" for _ in short_terms]
    values = [term for term in short_terms for _ in range(2)]
    if not match:
        return "0.0 AS rank, NULL AS snippet", f"{base} {alias}", " AND ".join(where) or "0", values
    return (
        f"bm25({fts_table}, 5.0, 1.0) AS rank, snippet({fts_table}, 1, '【', '】', '...', 64) AS snippet",
        f"{fts_table} JOIN {base} {alias} ON {fts_table}.rowid = {alias}.id",
        " AND ".join([f"{fts_table} MATCH ?", *where]),
        [match, *values],
    )


def parse_iso_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def time_metadata(value: str, timezone_name: str = LOCAL_TIMEZONE) -> tuple[float | None, str, str]:
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None, "", ""
    epoch = parsed.timestamp()
    local = parsed.astimezone(ZoneInfo(timezone_name))
    iso_year, iso_week, _ = local.isocalendar()
    return epoch, local.date().isoformat(), f"{iso_year:04d}-W{iso_week:02d}"


def trunc_text(value: str, max_chars: int) -> str:
    value = normalize_text(redact(value))
    return value[:max_chars]


def chunk_text(value: str, max_chars: int, overlap_chars: int) -> list[str]:
    value = normalize_text(redact(value))
    if not value:
        return []
    if max_chars <= 0 or len(value) <= max_chars:
        return [value]

    overlap = max(0, min(overlap_chars, max_chars // 2))
    chunks: list[str] = []
    start = 0
    while start < len(value):
        hard_end = min(len(value), start + max_chars)
        end = hard_end
        if hard_end < len(value):
            boundary = value.rfind(" ", start + max_chars // 2, hard_end)
            if boundary > start:
                end = boundary
        chunk = value[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(value):
            break
        start = max(end - overlap, start + 1)
    return chunks


ZSTD = shutil.which("zstd")


@contextlib.contextmanager
def open_transcript(path: Path):
    """Open a transcript as text. Codex compresses finished rollouts to
    ``*.jsonl.zst``; those are streamed through ``zstd -dc``."""
    if path.name.endswith(".zst"):
        if not ZSTD:
            raise OSError("zstd is not installed (brew install zstd)")
        proc = subprocess.Popen([ZSTD, "-dcq", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            yield io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
        finally:
            proc.stdout.close()
            proc.kill()
            proc.wait()
    else:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield fh


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with open_transcript(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def extract_texts(value: Any, max_chars: int, overlap_chars: int) -> list[str]:
    texts: list[str] = []
    if isinstance(value, str):
        texts.extend(chunk_text(value, max_chars, overlap_chars))
    elif isinstance(value, list):
        for item in value:
            texts.extend(extract_texts(item, max_chars, overlap_chars))
    elif isinstance(value, dict):
        if not INCLUDE_TOOL_OUTPUT and value.get("type") in {"tool_result", "tool_use"}:
            return texts
        for key in ("text", "content", "display", "customTitle", "lastPrompt", "thread_name"):
            if key in value:
                texts.extend(extract_texts(value[key], max_chars, overlap_chars))
    return texts


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA busy_timeout=10000;

        CREATE TABLE IF NOT EXISTS indexed_files (
          file_path TEXT PRIMARY KEY,
          provider TEXT NOT NULL,
          file_hash TEXT NOT NULL,
          indexed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS convo_entries (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          provider TEXT NOT NULL,
          file_path TEXT NOT NULL,
          session_id TEXT NOT NULL,
          title TEXT,
          cwd TEXT,
          timestamp TEXT,
          timestamp_epoch REAL,
          date_local TEXT,
          week_local TEXT,
          kind TEXT,
          role TEXT,
          content TEXT NOT NULL,
          embedding BLOB
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS convo_entries_fts USING fts5(
          title, content, content='convo_entries', content_rowid='id', tokenize='trigram'
        );

        CREATE TRIGGER IF NOT EXISTS convo_entries_ai AFTER INSERT ON convo_entries BEGIN
          INSERT INTO convo_entries_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
        END;

        CREATE TRIGGER IF NOT EXISTS convo_entries_ad AFTER DELETE ON convo_entries BEGIN
          INSERT INTO convo_entries_fts(convo_entries_fts, rowid, title, content)
          VALUES('delete', old.id, old.title, old.content);
        END;
        """
    )
    added_time_columns = any([
        ensure_column(conn, "convo_entries", "timestamp_epoch", "REAL"),
        ensure_column(conn, "convo_entries", "date_local", "TEXT"),
        ensure_column(conn, "convo_entries", "week_local", "TEXT"),
    ])
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS convo_entries_timestamp_epoch_idx
          ON convo_entries(timestamp_epoch);
        CREATE INDEX IF NOT EXISTS convo_entries_provider_time_idx
          ON convo_entries(provider, timestamp_epoch);
        CREATE INDEX IF NOT EXISTS convo_entries_session_time_idx
          ON convo_entries(session_id, timestamp_epoch);
        CREATE INDEX IF NOT EXISTS convo_entries_date_local_idx
          ON convo_entries(date_local);
        -- Re-ingest deletes by file_path; without this every file was a full scan
        -- of the whole table.
        CREATE INDEX IF NOT EXISTS convo_entries_file_path_idx
          ON convo_entries(file_path);
        """
    )
    ensure_column(conn, "indexed_files", "bytes_ingested", "INTEGER DEFAULT 0")
    # File size/mtime at the last full ingest: lets the sweep skip unchanged files
    # without reading them.
    ensure_column(conn, "indexed_files", "stat_size", "INTEGER")
    ensure_column(conn, "indexed_files", "stat_mtime_ns", "INTEGER")
    # One-time migration for the time columns. New rows get them on insert, so it
    # only runs when the columns were just added: on every start it would read
    # the whole table, because rows with unparsable timestamps never drop out.
    if added_time_columns:
        backfill_time_columns(conn)
    conn.commit()


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> bool:
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        return True
    return False


def backfill_time_columns(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT id, timestamp
        FROM convo_entries
        WHERE timestamp != ''
          AND timestamp IS NOT NULL
          AND (timestamp_epoch IS NULL OR date_local IS NULL OR week_local IS NULL)
        """
    ).fetchall()
    updated = 0
    for row_id, timestamp in rows:
        epoch, date_local, week_local = time_metadata(str(timestamp or ""))
        if epoch is None:
            continue
        conn.execute(
            """
            UPDATE convo_entries
               SET timestamp_epoch = ?,
                   date_local = ?,
                   week_local = ?
             WHERE id = ?
            """,
            (epoch, date_local, week_local, row_id),
        )
        updated += 1
    return updated


def embed_text(text: str, embedding_model: str, ollama_url: str, keep_alive: str = DEFAULT_OLLAMA_KEEP_ALIVE) -> list[float] | None:
    payload = json.dumps({"model": embedding_model, "prompt": text, "keep_alive": keep_alive}).encode("utf-8")
    req = request.Request(ollama_url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    embedding = data.get("embedding")
    if isinstance(embedding, list) and embedding:
        return [float(x) for x in embedding]
    return None


def batch_ollama_url(ollama_url: str) -> str:
    if ollama_url.endswith("/api/embeddings"):
        return ollama_url[: -len("/api/embeddings")] + "/api/embed"
    return ollama_url.rstrip("/") + "/embed"


def embed_texts(
    texts: list[str],
    embedding_model: str,
    ollama_url: str,
    keep_alive: str = DEFAULT_OLLAMA_KEEP_ALIVE,
) -> list[list[float] | None]:
    if not texts:
        return []
    payload = json.dumps({"model": embedding_model, "input": texts, "keep_alive": keep_alive}).encode("utf-8")
    req = request.Request(batch_ollama_url(ollama_url), data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=max(60, min(600, 10 * len(texts)))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embeddings = data.get("embeddings")
        if isinstance(embeddings, list) and len(embeddings) == len(texts):
            return [
                [float(x) for x in values] if isinstance(values, list) and values else None
                for values in embeddings
            ]
    except Exception:
        pass
    return [embed_text(text, embedding_model, ollama_url, keep_alive) for text in texts]


def embedding_blob(values: list[float] | None) -> bytes | None:
    if not values:
        return None
    return struct.pack(f"<{len(values)}f", *values)


def embed_text_groups(
    text_groups: list[list[str]],
    embedding_model: str,
    ollama_url: str,
    keep_alive: str,
    concurrency: int,
) -> list[list[list[float] | None]]:
    if not text_groups:
        return []
    workers = max(1, min(concurrency, len(text_groups)))
    if workers == 1:
        return [embed_texts(texts, embedding_model, ollama_url, keep_alive) for texts in text_groups]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(
            lambda texts: embed_texts(texts, embedding_model, ollama_url, keep_alive),
            text_groups,
        ))


def should_embed_entry(entry: Entry, *, embed_messages: bool = False) -> bool:
    # Keep vectors focused on session-level recall so full-corpus indexing stays fast.
    if len(entry.content) < 20:
        return False
    if entry.kind in {"title", "last_prompt", "history"}:
        return True
    return embed_messages and entry.kind in {"user", "assistant"}


def epoch_ms_to_iso(value: int | float | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc).isoformat()


def _expand(patterns: Any) -> list[Path]:
    """Expand registry path globs (a string or a list), sorted for a stable order."""
    if not patterns:
        return []
    if isinstance(patterns, (str, Path)):
        patterns = [patterns]
    out: list[Path] = []
    for pattern in patterns:
        out.extend(Path(p) for p in sorted(glob.glob(os.path.expanduser(str(pattern)))))
    return out


def _unique_existing(paths: Iterable[Path | str | None], *, want_dir: bool) -> list[Path]:
    """Keep paths that exist, dropping any that resolve to one already kept (an account
    folder whose projects/ is a symlink to ~/.claude/projects adds nothing)."""
    seen: set[str] = set()
    out: list[Path] = []
    for raw in paths:
        if not raw:
            continue
        path = Path(raw)
        if not (path.is_dir() if want_dir else path.is_file()):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        out.append(path)
    return out


def source_layout(registry: dict[str, Any]) -> dict[str, dict[str, list[Path]]]:
    """Every transcript root and metadata file per provider, in priority order.

    The primary roots (~/.claude/projects, ~/.codex/sessions) come first; the
    ``extra_*`` globs add other per-account stores and Codex's archive."""
    sources = registry.get("conversation_sources", {})
    claude = sources.get("claude", {})
    codex = sources.get("codex", {})
    return {
        "claude": {
            "roots": _unique_existing([claude.get("projects_root")] + _expand(claude.get("extra_projects_roots")), want_dir=True),
            "meta": _unique_existing([claude.get("history_path")] + _expand(claude.get("extra_history_paths")), want_dir=False),
        },
        "codex": {
            "roots": _unique_existing([codex.get("sessions_root")] + _expand(codex.get("extra_sessions_roots")), want_dir=True),
            "meta": _unique_existing([codex.get("index_path")] + _expand(codex.get("extra_index_paths")), want_dir=False),
        },
    }


def transcript_key(path: Path | str) -> str:
    """One chat = one key. Codex rollouts are named rollout-<time>-<uuid>.jsonl and
    Claude transcripts <uuid>.jsonl; the same chat appears under several paths (an
    account switcher may keep hard links in each account, and Codex compresses finished
    ones to .jsonl.zst), so the file name without .zst identifies it."""
    name = os.path.basename(str(path))
    return name[:-4] if name.endswith(".zst") else name


def is_transcript_name(name: str) -> bool:
    return name.endswith(".jsonl") or name.endswith(".jsonl.zst")


def root_transcripts(provider: str, root: Path) -> Iterable[Path]:
    if provider == "claude":
        yield from root.glob("*/*.jsonl")
    else:
        yield from root.rglob("*.jsonl")
        yield from root.rglob("*.jsonl.zst")


def _under(path_s: str, root: Path) -> bool:
    root_s = str(root).rstrip("/") + "/"
    return path_s.startswith(root_s)


def indexed_twins(conn: sqlite3.Connection | None, provider: str, path: Path) -> list[str]:
    """Indexed paths of the same chat (same key) other than ``path`` itself."""
    if conn is None:
        return []
    key = transcript_key(path)
    rows = conn.execute(
        "SELECT file_path FROM indexed_files WHERE provider = ? AND (file_path LIKE ? OR file_path LIKE ?)",
        (provider, "%/" + key, "%/" + key + ".zst"),
    ).fetchall()
    return [r[0] for r in rows if r[0] != str(path) and transcript_key(r[0]) == key]


def discover_source_files(
    registry: dict[str, Any],
    only_files: set[str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[tuple[str, Path]]:
    layout = source_layout(registry)
    files: list[tuple[str, Path]] = []
    if only_files is not None:
        # Scoped: build directly from the given paths, inferring provider from
        # which source root they live under. No tree walk — cost is O(targets).
        seen: set[str] = set()
        for raw in sorted(only_files):
            path = Path(raw)
            ps = str(path)
            if ps in seen:
                continue
            seen.add(ps)
            for provider in ("claude", "codex"):
                if any(ps == str(meta) for meta in layout[provider]["meta"]):
                    files.append((provider, path))
                    break
                if is_transcript_name(path.name) and any(_under(ps, root) for root in layout[provider]["roots"]):
                    # Another name of this chat already indexed: use that one when it
                    # is the same file (hard link), skip when it is a separate live copy.
                    chosen: Path | None = path
                    for twin in indexed_twins(conn, provider, path):
                        if not os.path.exists(twin):
                            continue
                        try:
                            same = path.exists() and os.path.samefile(twin, path)
                        except OSError:
                            same = False
                        chosen = Path(twin) if same else None
                        break
                    if chosen is not None and (chosen == path or str(chosen) not in seen):
                        files.append((provider, chosen))
                        seen.add(str(chosen))
                    break
    else:
        indexed: set[str] = set()
        if conn is not None:
            indexed = {row[0] for row in conn.execute("SELECT file_path FROM indexed_files")}
        for provider in ("claude", "codex"):
            files.extend((provider, meta) for meta in layout[provider]["meta"])
            best: dict[str, tuple[tuple[int, int, int], Path]] = {}
            for rank, root in enumerate(layout[provider]["roots"]):
                for path in root_transcripts(provider, root):
                    # Prefer the name already indexed, then the uncompressed copy, then
                    # the higher-priority root.
                    score = (0 if str(path) in indexed else 1, 1 if path.name.endswith(".zst") else 0, rank)
                    key = transcript_key(path)
                    if key not in best or score < best[key][0]:
                        if path.exists():  # a symlink into an unplugged SSD does not
                            best[key] = (score, path)
            files.extend((provider, path) for _, path in best.values())

    existing = []
    for provider, path in files:
        try:
            existing.append((path.stat().st_mtime, provider, path))
        except OSError:
            continue
    existing.sort(key=lambda item: item[0], reverse=True)
    return [(provider, path) for _, provider, path in existing]


def claude_lookup(meta_paths: list[Path], max_chars: int) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    title_by_session: dict[str, str] = {}
    cwd_by_session: dict[str, str] = {}
    ts_by_session: dict[str, str] = {}
    for history_path in meta_paths:
        for obj in iter_jsonl(history_path):
            session_id = str(obj.get("sessionId", "") or "")
            if not session_id:
                continue
            display = trunc_text(str(obj.get("display", "")), max_chars)
            if display and session_id not in title_by_session:
                title_by_session[session_id] = display
            project = str(obj.get("project", "") or "")
            if project and session_id not in cwd_by_session:
                cwd_by_session[session_id] = project
            ts = epoch_ms_to_iso(obj.get("timestamp"))
            if ts and session_id not in ts_by_session:
                ts_by_session[session_id] = ts
    return title_by_session, cwd_by_session, ts_by_session


def claude_history_entries(history_path: Path, lookup: tuple[dict[str, str], dict[str, str], dict[str, str]], session_titles: dict[str, str], max_chars: int) -> Iterable[Entry]:
    title_by_session, cwd_by_session, _ = lookup
    for obj in iter_jsonl(history_path):
        session_id = str(obj.get("sessionId", "") or "")
        text = trunc_text(str(obj.get("display", "")), max_chars)
        if not session_id or not text:
            continue
        yield Entry(
            provider="claude",
            file_path=str(history_path),
            session_id=session_id,
            title=session_titles.get(session_id) or title_by_session.get(session_id, text),
            cwd=str(obj.get("project", "") or cwd_by_session.get(session_id, "")),
            timestamp=epoch_ms_to_iso(obj.get("timestamp")),
            kind="history",
            role="user",
            content=text,
        )


def claude_file_entries(path: Path, lookup: tuple[dict[str, str], dict[str, str], dict[str, str]], max_chars: int, overlap_chars: int) -> Iterable[Entry]:
    g_title, g_cwd, g_ts = lookup
    title_by: dict[str, str] = {}
    cwd_by: dict[str, str] = {}
    ts_by: dict[str, str] = {}
    for obj in iter_jsonl(path):
        session_id = str(obj.get("sessionId", "") or path.stem)
        if obj.get("type") == "custom-title":
            text = trunc_text(str(obj.get("customTitle", "")), max_chars)
            if text:
                title_by[session_id] = text
        elif obj.get("type") == "last-prompt" and session_id not in title_by and session_id not in g_title:
            text = trunc_text(str(obj.get("lastPrompt", "")), max_chars)
            if text:
                title_by[session_id] = text
        cwd = str(obj.get("cwd", "") or "")
        if cwd and session_id not in cwd_by and session_id not in g_cwd:
            cwd_by[session_id] = cwd
        ts = str(obj.get("timestamp", "") or "")
        if ts and session_id not in ts_by and session_id not in g_ts:
            ts_by[session_id] = ts

    for obj in iter_jsonl(path):
        session_id = str(obj.get("sessionId", "") or path.stem)
        obj_type = str(obj.get("type", "") or "")
        title = title_by.get(session_id, g_title.get(session_id, path.stem))
        cwd = cwd_by.get(session_id, g_cwd.get(session_id, path.parent.name))
        timestamp = str(obj.get("timestamp", "") or ts_by.get(session_id, g_ts.get(session_id, "")))

        if obj_type == "custom-title":
            text = trunc_text(str(obj.get("customTitle", "")), max_chars)
            if text:
                yield Entry("claude", str(path), session_id, title, cwd, timestamp, "title", "meta", text)
        elif obj_type == "last-prompt":
            for text in chunk_text(str(obj.get("lastPrompt", "")), max_chars, overlap_chars):
                yield Entry("claude", str(path), session_id, title, cwd, timestamp, "last_prompt", "user", text)
        elif obj_type in {"user", "assistant"}:
            role = str((obj.get("message") or {}).get("role", obj_type))
            for text in extract_texts((obj.get("message") or {}).get("content"), max_chars, overlap_chars):
                if text:
                    yield Entry("claude", str(path), session_id, title, cwd, timestamp, role, role, text)


def codex_lookup(meta_paths: list[Path], max_chars: int) -> tuple[dict[str, str], dict[str, str]]:
    title_by_session: dict[str, str] = {}
    ts_by_session: dict[str, str] = {}
    for index_path in meta_paths:
        for obj in iter_jsonl(index_path):
            session_id = str(obj.get("id", "") or "")
            if not session_id:
                continue
            title = trunc_text(str(obj.get("thread_name", "")), max_chars)
            if title:
                title_by_session[session_id] = title
            updated = str(obj.get("updated_at", "") or "")
            if updated:
                ts_by_session[session_id] = updated
    return title_by_session, ts_by_session


def codex_index_entries(index_path: Path, max_chars: int) -> Iterable[Entry]:
    for obj in iter_jsonl(index_path):
        session_id = str(obj.get("id", "") or "")
        title = trunc_text(str(obj.get("thread_name", "")), max_chars)
        if session_id and title:
            yield Entry("codex", str(index_path), session_id, title, "", str(obj.get("updated_at", "") or ""), "title", "meta", title)


def codex_file_entries(path: Path, lookup: tuple[dict[str, str], dict[str, str]], max_chars: int, overlap_chars: int) -> Iterable[Entry]:
    title_by_session, ts_by_session = lookup
    session_id = ""
    cwd = ""
    file_time = ""
    for obj in iter_jsonl(path):
        outer_type = str(obj.get("type", "") or "")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        if outer_type == "session_meta":
            session_id = str(payload.get("id", "") or session_id)
            cwd = str(payload.get("cwd", "") or cwd)
            file_time = str(payload.get("timestamp", "") or file_time)
        elif outer_type == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role", "") or "")
            if role not in {"user", "assistant"}:
                continue
            for text in extract_texts(payload.get("content"), max_chars, overlap_chars):
                if not text:
                    continue
                title = title_by_session.get(session_id, transcript_key(path)[:-6])
                timestamp = str(obj.get("timestamp", "") or ts_by_session.get(session_id, file_time))
                yield Entry("codex", str(path), session_id or transcript_key(path)[:-6], title, cwd, timestamp, role, role, text)


def ingest_entries(
    conn: sqlite3.Connection,
    file_path: Path,
    entries: Iterable[Entry],
    do_vectors: bool,
    *,
    embedding_model: str,
    ollama_url: str,
    ollama_keep_alive: str,
    embedding_batch_size: int,
    embedding_concurrency: int,
    embed_messages: bool,
) -> int:
    entry_list = list(entries)
    embedding_by_index: dict[int, bytes | None] = {}
    if do_vectors:
        embed_targets = [
            (index, entry.content)
            for index, entry in enumerate(entry_list)
            if should_embed_entry(entry, embed_messages=embed_messages)
        ]
        batch_size = max(1, embedding_batch_size)
        batches = [
            embed_targets[start : start + batch_size]
            for start in range(0, len(embed_targets), batch_size)
        ]
        text_groups = [[content for _, content in batch] for batch in batches]
        vector_groups = embed_text_groups(
            text_groups,
            embedding_model,
            ollama_url,
            ollama_keep_alive,
            embedding_concurrency,
        )
        for batch, vectors in zip(batches, vector_groups):
            for (index, _), vector in zip(batch, vectors):
                embedding_by_index[index] = embedding_blob(vector)

    cur = conn.cursor()
    cur.execute("DELETE FROM convo_entries WHERE file_path = ?", (str(file_path),))
    count = 0
    for index, entry in enumerate(entry_list):
        embedding = embedding_by_index.get(index)
        timestamp_epoch, date_local, week_local = time_metadata(entry.timestamp)
        cur.execute(
            """
            INSERT INTO convo_entries (
              provider, file_path, session_id, title, cwd, timestamp, timestamp_epoch,
              date_local, week_local, kind, role, content, embedding
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.provider,
                entry.file_path,
                entry.session_id,
                entry.title,
                entry.cwd,
                entry.timestamp,
                timestamp_epoch,
                date_local,
                week_local,
                entry.kind,
                entry.role,
                entry.content,
                embedding,
            ),
        )
        count += 1
    return count


def backfill_missing_embeddings(
    conn: sqlite3.Connection,
    *,
    embedding_model: str,
    ollama_url: str,
    ollama_keep_alive: str,
    embedding_batch_size: int,
    embedding_concurrency: int,
    embed_messages: bool,
    limit: int | None,
) -> int:
    where_parts = ["embedding IS NULL", "length(content) >= 20"]
    if embed_messages:
        where_parts.append("kind IN ('title', 'last_prompt', 'history', 'user', 'assistant')")
    else:
        where_parts.append("kind IN ('title', 'last_prompt', 'history')")

    sql = f"""
        SELECT id, content
        FROM convo_entries
        WHERE {' AND '.join(where_parts)}
        ORDER BY id DESC
    """
    params: tuple[int, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)

    updated = 0
    cursor = conn.execute(sql, params)
    batch_size = max(1, embedding_batch_size)
    concurrency = max(1, embedding_concurrency)
    while True:
        rows = cursor.fetchmany(batch_size * concurrency)
        if not rows:
            break
        row_groups = [
            rows[start : start + batch_size]
            for start in range(0, len(rows), batch_size)
        ]
        text_groups = [[str(content) for _, content in row_group] for row_group in row_groups]
        vector_groups = embed_text_groups(
            text_groups,
            embedding_model,
            ollama_url,
            ollama_keep_alive,
            concurrency,
        )
        for row_group, vectors in zip(row_groups, vector_groups):
            for (row_id, _), vector in zip(row_group, vectors):
                blob = embedding_blob(vector)
                if blob is None:
                    continue
                conn.execute("UPDATE convo_entries SET embedding = ? WHERE id = ?", (blob, row_id))
                updated += 1
        if updated:
            conn.commit()
            log(f"Backfilled {updated} embeddings...")
    conn.commit()
    return updated


def adopt_vanished_twin(conn: sqlite3.Connection, provider: str, path: Path, file_hash: str, st: os.stat_result) -> bool:
    """Carry over rows of the same chat indexed under a name that no longer exists.

    Codex compresses a finished x.jsonl to x.jsonl.zst and removes the original;
    the rows indexed from x.jsonl are the same chat, so re-point them (keeping their
    embeddings) instead of indexing the chat a second time. Returns True when the
    rows can stand as they are; False when ``path`` still needs a full ingest (the
    old rows are then dropped so the chat is not listed twice)."""
    for twin in indexed_twins(conn, provider, path):
        if os.path.lexists(twin):
            continue  # still there (maybe on an unplugged SSD): not a rename
        row = conn.execute("SELECT bytes_ingested FROM indexed_files WHERE file_path = ?", (twin,)).fetchone()
        twin_bytes = int(row[0]) if row and row[0] is not None else -1
        same_content = (path.name.endswith(".zst") and not twin.endswith(".zst")) or twin_bytes == st.st_size
        if same_content:
            conn.execute("UPDATE convo_entries SET file_path = ? WHERE file_path = ?", (str(path), twin))
            conn.execute("DELETE FROM indexed_files WHERE file_path = ?", (twin,))
            conn.execute(
                "INSERT OR REPLACE INTO indexed_files (file_path, provider, file_hash, indexed_at, bytes_ingested, stat_size, stat_mtime_ns) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(path), provider, file_hash, datetime.now(timezone.utc).isoformat(), st.st_size, st.st_size, st.st_mtime_ns),
            )
            conn.commit()
            log(f"Re-pointed {provider}: {twin} -> {path}")
            return True
        conn.execute("DELETE FROM convo_entries WHERE file_path = ?", (twin,))
        conn.execute("DELETE FROM indexed_files WHERE file_path = ?", (twin,))
    return False


def reindex(
    conn: sqlite3.Connection,
    registry: dict[str, Any],
    *,
    no_vectors: bool,
    force: bool,
    embed_messages: bool,
    backfill_vectors: bool,
    vector_limit: int | None,
    only_files: set[str] | None = None,
) -> None:
    index_config = load_index_config(registry)
    max_chars = index_config["max_content_chars"]
    overlap = index_config["chunk_overlap_chars"]
    source_files = discover_source_files(registry, only_files, conn)
    layout = source_layout(registry)
    meta_paths = {str(p) for provider in layout for p in layout[provider]["meta"]}
    lookups: dict[str, Any] = {}

    def lookup(provider: str) -> Any:
        if provider not in lookups:
            if provider == "claude":
                lookups[provider] = claude_lookup(layout["claude"]["meta"], max_chars)
            else:
                lookups[provider] = codex_lookup(layout["codex"]["meta"], max_chars)
        return lookups[provider]

    def entries_for(provider: str, path: Path) -> Iterable[Entry]:
        if str(path) in meta_paths:
            if provider == "claude":
                titles = {
                    r[0]: r[1]
                    for r in conn.execute(
                        "SELECT session_id, content FROM convo_entries WHERE provider = 'claude' AND kind = 'title' ORDER BY id"
                    )
                }
                return claude_history_entries(path, lookup(provider), titles, max_chars)
            return codex_index_entries(path, max_chars)
        if provider == "claude":
            return claude_file_entries(path, lookup(provider), max_chars, overlap)
        return codex_file_entries(path, lookup(provider), max_chars, overlap)

    total_entries = 0
    updated_files = 0
    for provider, path in source_files:
        try:
            st = path.stat()
        except OSError as exc:
            log(f"Skipping vanished file (not indexed): {path} ({exc.__class__.__name__})")
            continue
        row = conn.execute(
            "SELECT file_hash, stat_size, stat_mtime_ns FROM indexed_files WHERE file_path = ?", (str(path),)
        ).fetchone()
        # Unchanged since its last full ingest: skip without reading it. This keeps
        # the hourly sweep off chats moved to an external drive. An incremental append
        # changes size/mtime, so those files are still re-hashed and corrected.
        if not force and row and row[1] == st.st_size and row[2] == st.st_mtime_ns:
            continue
        try:
            file_hash = sha256_file(path)
        except OSError as exc:
            # `paths` was enumerated at scan start; a transcript can be rotated or
            # deleted before we reach it. That is normal: skip it and go on, so one
            # vanished file never aborts the whole sweep.
            log(f"Skipping vanished file (not indexed): {path} ({exc.__class__.__name__})")
            continue
        if not force and row and row[0] == file_hash:
            conn.execute(
                "UPDATE indexed_files SET stat_size = ?, stat_mtime_ns = ? WHERE file_path = ?",
                (st.st_size, st.st_mtime_ns, str(path)),
            )
            conn.commit()
            continue
        if not row and str(path) not in meta_paths and adopt_vanished_twin(conn, provider, path, file_hash, st):
            continue
        try:
            entries = list(entries_for(provider, path))
        except OSError as exc:
            log(f"Skipping unreadable file (not indexed): {path} ({exc.__class__.__name__})")
            continue
        count = ingest_entries(
            conn,
            path,
            entries,
            not no_vectors,
            embedding_model=index_config["embedding_model"],
            ollama_url=index_config["ollama_url"],
            ollama_keep_alive=index_config["ollama_keep_alive"],
            embedding_batch_size=index_config["embedding_batch_size"],
            embedding_concurrency=index_config["embedding_concurrency"],
            embed_messages=embed_messages,
        )
        try:
            st_now = path.stat()
        except OSError:
            st_now = st
        conn.execute(
            "INSERT OR REPLACE INTO indexed_files (file_path, provider, file_hash, indexed_at, bytes_ingested, stat_size, stat_mtime_ns) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(path), provider, file_hash, datetime.now(timezone.utc).isoformat(), complete_bytes(path, st_now.st_size),
                # Record the stat only if the file did not change while it was read.
                st.st_size if st_now.st_size == st.st_size and st_now.st_mtime_ns == st.st_mtime_ns else None,
                st.st_mtime_ns,
            ),
        )
        conn.commit()
        total_entries += count
        updated_files += 1
        log(f"Indexed {provider}: {path} ({count} entries)")

    log(f"Done. {updated_files} files updated.")
    if backfill_vectors and not no_vectors:
        updated = backfill_missing_embeddings(
            conn,
            embedding_model=index_config["embedding_model"],
            ollama_url=index_config["ollama_url"],
            ollama_keep_alive=index_config["ollama_keep_alive"],
            embedding_batch_size=index_config["embedding_batch_size"],
            embedding_concurrency=index_config["embedding_concurrency"],
            embed_messages=embed_messages,
            limit=vector_limit,
        )
        log(f"Backfilled {updated} missing embeddings.")
    if only_files is None:  # whole-table count is slow; only the full sweep reports it
        stats = conn.execute("SELECT COUNT(*), COUNT(DISTINCT session_id) FROM convo_entries").fetchone()
        log(f"Database now has {stats[0]} entries across {stats[1]} sessions.")


def complete_bytes(path: Path, size: int) -> int:
    """Bytes up to the last finished line: a line still being written is read again next time."""
    if path.name.endswith(".zst"):
        return size
    with path.open("rb") as fh:
        end = size
        while end > 0:
            start = max(0, end - 65536)
            fh.seek(start)
            found = fh.read(end - start).rfind(b"\n")
            if found >= 0:
                return start + found + 1
            end = start
    return 0


def get_ingested_bytes(conn: sqlite3.Connection, file_path: Path) -> int | None:
    row = conn.execute(
        "SELECT bytes_ingested FROM indexed_files WHERE file_path = ?", (str(file_path),)
    ).fetchone()
    if not row or row[0] is None:
        return None
    return int(row[0])


def _existing_title_cwd(conn: sqlite3.Connection, session_id: str, fallback_title: str, fallback_cwd: str) -> tuple[str, str]:
    """Reuse the title/cwd already stored for this session, so incremental appends
    keep the same labels without re-reading the whole file for the lookup."""
    row = conn.execute(
        "SELECT title, cwd FROM convo_entries WHERE session_id = ? ORDER BY id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    title = (row[0] if row and row[0] else "") or fallback_title
    cwd = (row[1] if row and row[1] else "") or fallback_cwd
    return title, cwd


def append_entries(conn: sqlite3.Connection, entries: list[Entry]) -> int:
    """Insert entries without deleting existing rows for the file (append-only).
    Embeddings are left NULL — the hourly backfill embeds them. Does NOT commit;
    the caller commits the inserts together with the byte-offset update so the two
    can never diverge (which would duplicate lines on a crash-retry)."""
    cur = conn.cursor()
    count = 0
    for entry in entries:
        timestamp_epoch, date_local, week_local = time_metadata(entry.timestamp)
        cur.execute(
            """
            INSERT INTO convo_entries (
              provider, file_path, session_id, title, cwd, timestamp, timestamp_epoch,
              date_local, week_local, kind, role, content, embedding
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.provider, entry.file_path, entry.session_id, entry.title, entry.cwd,
                entry.timestamp, timestamp_epoch, date_local, week_local, entry.kind,
                entry.role, entry.content, None,
            ),
        )
        count += 1
    return count


def parse_new_lines(conn: sqlite3.Connection, provider: str, path: Path, source: dict[str, Any], index_config: dict[str, Any], text: str) -> list[Entry]:
    """Parse a chunk of newly-appended transcript lines into entries. Mirrors the
    per-object logic in claude_entries/codex_entries, but pulls session context
    (title/cwd, and the codex session_meta at the top of the file) from cheap
    sources instead of re-reading the whole file."""
    max_chars = index_config["max_content_chars"]
    overlap = index_config["chunk_overlap_chars"]
    entries: list[Entry] = []

    if provider == "claude":
        ctx: dict[str, tuple[str, str]] = {}
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            session_id = str(obj.get("sessionId", "") or path.stem)
            if session_id not in ctx:
                ctx[session_id] = _existing_title_cwd(conn, session_id, path.stem, path.parent.name)
            title, cwd = ctx[session_id]
            obj_type = str(obj.get("type", "") or "")
            timestamp = str(obj.get("timestamp", "") or "")
            if obj_type == "custom-title":
                text_val = trunc_text(str(obj.get("customTitle", "")), max_chars)
                if text_val:
                    entries.append(Entry("claude", str(path), session_id, title, cwd, timestamp, "title", "meta", text_val))
            elif obj_type == "last-prompt":
                for text_val in chunk_text(str(obj.get("lastPrompt", "")), max_chars, overlap):
                    entries.append(Entry("claude", str(path), session_id, title, cwd, timestamp, "last_prompt", "user", text_val))
            elif obj_type in {"user", "assistant"}:
                role = str((obj.get("message") or {}).get("role", obj_type))
                for text_val in extract_texts((obj.get("message") or {}).get("content"), max_chars, overlap):
                    if text_val:
                        entries.append(Entry("claude", str(path), session_id, title, cwd, timestamp, role, role, text_val))
        return entries

    # codex: session_meta lives at the top of the rollout file (before the new bytes)
    session_id = ""
    cwd = ""
    file_time = ""
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    meta = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(meta, dict) and str(meta.get("type", "") or "") == "session_meta":
                    payload = meta.get("payload") if isinstance(meta.get("payload"), dict) else {}
                    session_id = str(payload.get("id", "") or "")
                    cwd = str(payload.get("cwd", "") or "")
                    file_time = str(payload.get("timestamp", "") or "")
                    break
    except OSError:
        pass
    title = _existing_title_cwd(conn, session_id, path.stem, cwd)[0] if session_id else path.stem
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        outer_type = str(obj.get("type", "") or "")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        if outer_type == "session_meta":
            session_id = str(payload.get("id", "") or session_id)
            cwd = str(payload.get("cwd", "") or cwd)
            file_time = str(payload.get("timestamp", "") or file_time)
        elif outer_type == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role", "") or "")
            if role not in {"user", "assistant"}:
                continue
            for text_val in extract_texts(payload.get("content"), max_chars, overlap):
                if not text_val:
                    continue
                timestamp = str(obj.get("timestamp", "") or file_time)
                entries.append(Entry("codex", str(path), session_id or path.stem, title, cwd, timestamp, role, role, text_val))
    return entries


def incremental_reindex(conn: sqlite3.Connection, registry: dict[str, Any], only_files: set[str]) -> None:
    """Append-only ingest for changed files: read only the bytes added since the
    last ingest. Falls back to a full single-file reindex when the file is new or
    shrank (rewrite/truncation). The hourly full sweep re-hashes and corrects any
    drift, so this path can stay cheap and optimistic."""
    index_config = load_index_config(registry)
    sources = registry.get("conversation_sources", {})
    total = 0
    for provider, path in discover_source_files(registry, only_files, conn):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        prev = get_ingested_bytes(conn, path)
        if prev is None or size < prev or path.name.endswith(".zst"):
            # never seen, or shrank/rewrote -> safe full ingest of just this file
            reindex(
                conn, registry, no_vectors=True, force=False, embed_messages=False,
                backfill_vectors=False, vector_limit=None, only_files={str(path)},
            )
            continue
        if size <= prev:
            continue
        with path.open("rb") as fh:
            fh.seek(prev)
            chunk = fh.read()
        newline = chunk.rfind(b"\n")
        if newline < 0:
            continue  # only a partial line so far; wait for the rest
        complete = chunk[: newline + 1]
        new_offset = prev + len(complete)
        text = complete.decode("utf-8", errors="replace")
        entries = parse_new_lines(conn, provider, path, sources.get(provider, {}), index_config, text)
        appended = append_entries(conn, entries)
        conn.execute(
            "UPDATE indexed_files SET bytes_ingested = ?, indexed_at = ? WHERE file_path = ?",
            (new_offset, datetime.now(timezone.utc).isoformat(), str(path)),
        )
        conn.commit()
        total += appended
        log(f"Incremental {provider}: {path.name} (+{appended} entries, {prev}->{new_offset} bytes)")
    # No whole-table count here: on a large index it takes minutes per watcher event. The full sweep logs totals.
    log(f"Done (incremental). +{total} entries.")


def left_behind() -> bool:
    """Whoever took the lock was stopped before giving it back (Claude Code ends a command after two minutes).
    A holder that still runs keeps it: the first index of many chats can take longer than half an hour."""
    age = time.time() - LOCK_DIR.stat().st_mtime
    if age < 5:      # a new holder may not have written its number yet
        return False
    try:
        os.kill(int(LOCK_PID.read_text()), 0)
    except ProcessLookupError:
        return True
    except (OSError, ValueError):
        return age > 1800
    return age > 6 * 3600      # the number may belong to another program by now


@contextlib.contextmanager
def index_lock(wait: bool = True):
    """One writer at a time, shared with index-once.sh. Yields False when it is held and wait is off."""
    private_dir(LOCK_DIR.parent)
    while True:
        try:
            LOCK_DIR.mkdir()
            LOCK_PID.write_text(str(os.getpid()))
            break
        except FileExistsError:
            try:
                if left_behind():
                    LOCK_DIR.rmdir()
                    continue
            except OSError:
                continue
            if not wait:
                yield False
                return
            time.sleep(1)
    try:
        yield True
    finally:
        for give_back in (LOCK_PID.unlink, LOCK_DIR.rmdir):
            with contextlib.suppress(OSError):
                give_back()


def import_old_recall(conn: sqlite3.Connection) -> None:
    """Chats the first version of recall.py had indexed and whose transcript is gone from disk since."""
    old = DATA_DIR / "recall.db"
    if not old.exists() or conn.execute("SELECT 1 FROM indexed_files WHERE file_path = ?", (str(old),)).fetchone():
        return
    source = sqlite3.connect(old)
    try:
        rows = source.execute("SELECT file, who, at, body FROM says ORDER BY id").fetchall()
    except sqlite3.DatabaseError:
        rows = []
    finally:
        source.close()
    gone: dict[str, bool] = {}
    entries: list[Entry] = []
    for file, who, at, body in rows:
        if file not in gone:
            gone[file] = not os.path.exists(file)
        if gone[file]:
            provider = "codex" if Path(file).name.startswith("rollout-") else "claude"
            stem = Path(file).stem
            entries += [Entry(provider, file, stem, stem, "", at or "", who, who, text)
                        for text in chunk_text(body, DEFAULT_MAX_CONTENT_CHARS, DEFAULT_CHUNK_OVERLAP_CHARS)]
    append_entries(conn, entries)
    conn.execute("INSERT INTO indexed_files (file_path, provider, file_hash, indexed_at) VALUES (?, 'claude', '', ?)",
                 (str(old), datetime.now(timezone.utc).isoformat()))
    conn.commit()


def refresh_changed(quiet: bool = True) -> bool:
    """Bring the index up to date before a search: new files in full, grown files from where the last
    read stopped. No background program is needed for this. False when another indexer is running."""
    registry = load_registry()
    db_path = load_index_config(registry)["db_path"]
    private_dir(db_path.parent)
    with index_lock(wait=not db_path.exists()) as held:
        if not held:
            return False
        conn = sqlite3.connect(db_path, timeout=30)
        os.chmod(db_path, 0o600)
        screen = sys.stderr
        with contextlib.redirect_stderr(io.StringIO()) if quiet else contextlib.nullcontext():
            try:
                init_db(conn)
                import_old_recall(conn)
                known = {row[0]: row[1:] for row in conn.execute("SELECT file_path, bytes_ingested, stat_size, stat_mtime_ns FROM indexed_files")}
                layout = source_layout(registry)
                meta = {str(p) for provider in layout for p in layout[provider]["meta"]}
                whole: set[str] = set()
                grown: set[str] = set()
                for _, path in discover_source_files(registry, None, conn):
                    name = str(path)
                    if name.endswith(".zst") and not ZSTD:
                        continue
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    seen = known.get(name)
                    if seen is None:
                        whole.add(name)
                    elif name in meta or name.endswith(".zst"):
                        if (st.st_size, st.st_mtime_ns) != (seen[1], seen[2]):
                            whole.add(name)
                    elif st.st_size != seen[0]:
                        grown.add(name)
                megabytes = sum(os.path.getsize(name) for name in whole) // 1_000_000
                if megabytes >= 50:
                    print(f"まだ読んでいない会話が約{megabytes:,}MBあります。索引を作るので、しばらくかかります。途中で止めても、次は続きから読みます", file=screen, flush=True)
                if whole:
                    reindex(conn, registry, no_vectors=True, force=False, embed_messages=False,
                            backfill_vectors=False, vector_limit=None, only_files=whole)
                if grown:
                    incremental_reindex(conn, registry, grown)
            finally:
                conn.close()
    return True


def print_roots() -> None:
    """Folders for watch_agent_convos.sh, one a line."""
    layout = source_layout(load_registry())
    print("\n".join(str(root) for provider in ("claude", "codex") for root in layout[provider]["roots"]))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Index Claude and Codex conversation history into SQLite")
    parser.add_argument("--no-vectors", action="store_true", help="Skip embedding generation")
    parser.add_argument("--embed-messages", action="store_true", help="Embed user/assistant chunks, not only title/session-recall rows")
    parser.add_argument("--backfill-vectors", action="store_true", help="Generate missing embeddings for already-indexed rows")
    parser.add_argument("--vector-limit", type=int, default=None, help="Maximum number of missing embeddings to backfill")
    parser.add_argument("--force", action="store_true", help="Reindex all known files")
    parser.add_argument(
        "--file",
        action="append",
        default=None,
        metavar="PATH",
        help="Ingest only these transcript file(s); repeatable. Skips the full-tree sweep.",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="With --file: append only new lines since the last ingest (byte-offset) instead of re-reading the whole file. Falls back to a full ingest if the file shrank or was never seen.",
    )
    parser.add_argument("--print-roots", action="store_true", help="List the transcript folders being indexed")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.print_roots:
        print_roots()
        return 0
    registry = load_registry()
    index_config = load_index_config(registry)
    private_dir(index_config["db_path"].parent)
    only_files: set[str] | None = None
    if args.file:
        only_files = set()
        for raw in args.file:
            try:
                only_files.add(str(Path(raw).resolve()))
            except OSError:
                only_files.add(str(Path(raw)))
    conn = sqlite3.connect(index_config["db_path"], timeout=30)
    os.chmod(index_config["db_path"], 0o600)
    try:
        init_db(conn)
        import_old_recall(conn)
        if only_files is not None and args.incremental:
            incremental_reindex(conn, registry, only_files)
        else:
            reindex(
                conn,
                registry,
                no_vectors=args.no_vectors,
                force=args.force,
                embed_messages=args.embed_messages,
                backfill_vectors=args.backfill_vectors,
                vector_limit=args.vector_limit,
                only_files=only_files,
            )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
