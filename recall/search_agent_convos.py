#!/usr/bin/env python3
from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from kit_config import DATA_DIR, HERE, load_registry, ollama_ready
from agent_convo_index import current_session_ids, fts_source, session_exclusion_sql


INDEXER = HERE / "agent_convo_index.py"
KNOWLEDGE_SEARCH = HERE / "search_agent_knowledge.py"
AGENT_CONTEXT = HERE / "agent_context.py"
DEFAULT_DB_PATH = DATA_DIR / "agent-memory.db"
COMMAND = f"python3 {HERE / 'recall.py'}"
DEFAULT_EMBED_MODEL = "bge-m3"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/embeddings"
DEFAULT_OLLAMA_KEEP_ALIVE = "5m"
DEFAULT_VECTOR_WEIGHT = 0.65
DEFAULT_TEXT_WEIGHT = 0.35
DEFAULT_LIMIT = 10
MIN_VECTOR_SCORE = 0.35
MIN_VECTOR_ONLY_SCORE = float(load_registry()["conversation_index"]["min_vector_only_score"])


@dataclass
class Match:
    provider: str
    session_id: str
    title: str
    timestamp: str
    cwd: str
    file_path: str
    snippet: str
    kind: str
    score: float
    text_score: float
    vector_score: float
    entry_id: int = 0


def load_index_config(registry: dict[str, Any]) -> dict[str, Any]:
    config = registry.get("conversation_index", {})
    if not isinstance(config, dict):
        config = {}
    vector_weight = float(config.get("vector_weight", DEFAULT_VECTOR_WEIGHT))
    text_weight = float(config.get("text_weight", DEFAULT_TEXT_WEIGHT))
    total = vector_weight + text_weight
    if total <= 0:
        vector_weight, text_weight = DEFAULT_VECTOR_WEIGHT, DEFAULT_TEXT_WEIGHT
        total = vector_weight + text_weight
    return {
        "db_path": Path(str(config.get("db_path", DEFAULT_DB_PATH))),
        "embedding_model": str(config.get("embedding_model", DEFAULT_EMBED_MODEL)),
        "ollama_url": str(config.get("ollama_url", DEFAULT_OLLAMA_URL)),
        "ollama_keep_alive": str(config.get("ollama_keep_alive", DEFAULT_OLLAMA_KEEP_ALIVE)),
        "vector_weight": vector_weight / total,
        "text_weight": text_weight / total,
        "default_limit": int(config.get("default_limit", DEFAULT_LIMIT)),
    }


def parse_time(value: str) -> float:
    if not value:
        return 0.0
    try:
        if value.endswith("Z"):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def normalize_text(value: str) -> str:
    return " ".join(value.strip().split())


def quote_fts_value(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def embedding_from_blob(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    dims = len(blob) // 4
    if dims <= 0:
        return []
    return list(struct.unpack(f"<{dims}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for left, right in zip(a, b):
        dot += left * right
        norm_a += left * left
        norm_b += right * right
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / math.sqrt(norm_a * norm_b)


def build_match_query(query: str) -> list[str]:
    normalized = normalize_text(query)
    if not normalized:
        return []
    variants = [quote_fts_value(normalized)]
    terms = [part for part in normalized.split(" ") if part]
    if terms:
        quoted_terms = [quote_fts_value(term) for term in terms]
        variants.append(" ".join(quoted_terms))  # every word first; any word only when nothing has them all
        variants.append(" OR ".join(quoted_terms))
    deduped: list[str] = []
    seen: set[str] = set()
    for value in variants:
        if value and value not in seen:
            deduped.append(value)
            seen.add(value)
    return deduped


def run_bootstrap_index(indexer: Path) -> None:
    subprocess.run(
        [sys.executable, str(indexer), "--no-vectors"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def maybe_refresh_index(indexer: Path, refresh: bool) -> None:
    if refresh:
        subprocess.run([sys.executable, str(indexer), "--no-vectors"], check=True)


def fts_candidates(
    conn: sqlite3.Connection,
    query: str,
    *,
    provider: str,
    include_assistant: bool,
    limit: int,
    exclude_sessions: list[str] | None = None,
) -> list[sqlite3.Row]:
    where_parts = ["1=1"]
    params: list[Any] = []
    if provider != "all":
        where_parts.append("e.provider = ?")
        params.append(provider)
    if not include_assistant:
        where_parts.append("e.role != 'assistant'")
    exclude_clause, exclude_params = session_exclusion_sql("e.session_id", exclude_sessions or [])
    if exclude_clause:
        where_parts.append(exclude_clause)
        params.extend(exclude_params)
    where_clause = " AND ".join(where_parts)

    rows: list[sqlite3.Row] = []
    seen_ids: set[int] = set()
    for match_query in build_match_query(query):
        if rows and '" OR "' in match_query:
            break
        columns, source_sql, match_sql, match_values = fts_source("convo_entries_fts", "e", match_query)
        sql = f"""
            SELECT
              e.id AS entry_id,
              e.provider,
              e.session_id,
              e.title,
              e.timestamp,
              e.cwd,
              e.file_path,
              e.kind,
              e.role,
              e.content,
              e.embedding,
              {columns}
            FROM {source_sql}
            WHERE {match_sql} AND {where_clause}
            ORDER BY rank, e.id DESC
            LIMIT ?
        """
        try:
            batch = conn.execute(sql, [*match_values, *params, limit]).fetchall()
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "no such column" in message or "syntax error" in message:
                continue
            raise
        for row in batch:
            if row["entry_id"] not in seen_ids:
                seen_ids.add(row["entry_id"])
                rows.append(row)
    return rows


def vector_candidates(
    conn: sqlite3.Connection,
    query_embedding: list[float],
    *,
    provider: str,
    include_assistant: bool,
    result_limit: int | None = None,
    exclude_sessions: list[str] | None = None,
) -> list[sqlite3.Row]:
    where_parts = ["embedding IS NOT NULL"]
    params: list[Any] = []
    if provider != "all":
        where_parts.append("provider = ?")
        params.append(provider)
    if not include_assistant:
        where_parts.append("role != 'assistant'")
    exclude_clause, exclude_params = session_exclusion_sql("session_id", exclude_sessions or [])
    if exclude_clause:
        where_parts.append(exclude_clause)
        params.extend(exclude_params)
    sql = f"""
        SELECT id AS entry_id, provider, session_id, title, timestamp, cwd, file_path, kind, role, content, embedding
        FROM convo_entries
        WHERE {' AND '.join(where_parts)}
    """
    try:
        import numpy as np
    except ImportError:
        np = None

    if np is not None:
        return vector_candidates_numpy(conn, sql, params, query_embedding, result_limit=result_limit, np=np)

    scored: list[tuple[float, sqlite3.Row]] = []
    for row in conn.execute(sql, params):
        score = cosine_similarity(query_embedding, embedding_from_blob(row["embedding"]))
        if score >= MIN_VECTOR_SCORE:
            scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    if result_limit is not None:
        scored = scored[:result_limit]
    return [row for _, row in scored]


def vector_candidates_numpy(
    conn: sqlite3.Connection,
    sql: str,
    params: list[Any],
    query_embedding: list[float],
    *,
    result_limit: int | None,
    np: Any,
) -> list[sqlite3.Row]:
    query_vector = np.asarray(query_embedding, dtype=np.float64)
    if query_vector.size == 0:
        return []
    query_norm = float(np.linalg.norm(query_vector))
    if query_norm <= 0:
        return []

    batch_size = 2048
    counter = 0
    scored: list[tuple[float, int, sqlite3.Row]] = []
    batch_rows: list[sqlite3.Row] = []
    batch_vectors: list[Any] = []

    def record_score(score: float, row: sqlite3.Row) -> None:
        nonlocal counter
        if not math.isfinite(score) or score < MIN_VECTOR_SCORE:
            return
        item = (score, counter, row)
        counter += 1
        if result_limit is None:
            scored.append(item)
        elif len(scored) < result_limit:
            heapq.heappush(scored, item)
        elif score > scored[0][0]:
            heapq.heapreplace(scored, item)

    def flush_batch() -> None:
        if not batch_rows:
            return
        matrix = np.vstack(batch_vectors).astype(np.float64, copy=False)
        valid_mask = np.isfinite(matrix).all(axis=1) & (np.max(np.abs(matrix), axis=1) < 1e6)
        if not valid_mask.all():
            matrix = matrix[valid_mask]
            rows = [row for row, valid in zip(batch_rows, valid_mask.tolist()) if valid]
        else:
            rows = batch_rows
        if matrix.size == 0:
            batch_rows.clear()
            batch_vectors.clear()
            return
        norms = np.linalg.norm(matrix, axis=1)
        denom = norms * query_norm
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            scores = np.divide(
                matrix @ query_vector,
                denom,
                out=np.zeros_like(norms),
                where=denom > 0,
            )
        for score, row in zip(scores.tolist(), rows):
            record_score(float(score), row)
        batch_rows.clear()
        batch_vectors.clear()

    for row in conn.execute(sql, params):
        vector = np.frombuffer(row["embedding"], dtype="<f4")
        if vector.size != query_vector.size:
            continue
        batch_rows.append(row)
        batch_vectors.append(vector)
        if len(batch_rows) >= batch_size:
            flush_batch()
    flush_batch()

    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, _, row in scored]


def normalize_scores(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    high = max(values.values())
    low = min(values.values())
    if math.isclose(high, low):
        return {key: 1.0 for key in values}
    span = high - low
    return {key: (value - low) / span for key, value in values.items()}


def fts_rank_scores(rows: list[sqlite3.Row]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for row in rows:
        key = row_key(row)
        score = -float(row["rank"])
        if key not in scores or score > scores[key]:
            scores[key] = score
    return scores


def row_key(row: sqlite3.Row) -> str:
    return f"{row['provider']}|{row['session_id']}|{row['kind']}|{row['file_path']}|{row['entry_id']}"


def match_display_key(match: Match) -> str:
    title = normalize_text(match.title).strip("*#`_ ")
    snippet = normalize_text(match.snippet).strip("*#`_ ")
    if match.kind == "title":
        snippet = title
    return "|".join(
        [
            match.provider,
            match.session_id,
            match.kind,
            match.file_path,
            title,
            snippet,
        ]
    )


def dedupe_matches(matches: list[Match]) -> list[Match]:
    deduped: list[Match] = []
    seen: set[str] = set()
    for match in matches:
        key = match_display_key(match)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(match)
    return deduped


def choose_snippet(row: sqlite3.Row) -> str:
    snippet = row["snippet"] if "snippet" in row.keys() else None
    if snippet:
        return normalize_text(str(snippet))
    return normalize_text(str(row["content"] or ""))[:280]


def embed_query(query: str, *, embedding_model: str, ollama_url: str, ollama_keep_alive: str) -> list[float]:
    from agent_convo_index import embed_text  # local shared implementation

    return embed_text(query, embedding_model, ollama_url, ollama_keep_alive) or []


def search_database(
    conn: sqlite3.Connection,
    query: str,
    *,
    provider: str,
    include_assistant: bool,
    limit: int,
    semantic: bool,
    text_only: bool,
    index_config: dict[str, Any],
    exclude_sessions: list[str] | None = None,
) -> list[Match]:
    fts_rows = fts_candidates(conn, query, provider=provider, include_assistant=include_assistant, limit=max(limit * 12, 80), exclude_sessions=exclude_sessions)
    if not fts_rows and not semantic:
        return []
    text_scores = normalize_scores(fts_rank_scores(fts_rows))

    vector_rows: dict[str, sqlite3.Row] = {}
    vector_scores: dict[str, float] = {}
    if not text_only:
        query_embedding = embed_query(
            query,
            embedding_model=index_config["embedding_model"],
            ollama_url=index_config["ollama_url"],
            ollama_keep_alive=index_config["ollama_keep_alive"],
        )
        if query_embedding:
            vector_limit = max(limit * 8, 40)
            ranked_rows = vector_candidates(
                conn,
                query_embedding,
                provider=provider,
                include_assistant=include_assistant,
                result_limit=vector_limit,
                exclude_sessions=exclude_sessions,
            )
            if ranked_rows:
                raw_scores: dict[str, float] = {}
                for row in ranked_rows:
                    key = row_key(row)
                    score = cosine_similarity(query_embedding, embedding_from_blob(row["embedding"]))
                    if key not in raw_scores or score > raw_scores[key]:
                        raw_scores[key] = score
                        vector_rows[key] = row
                if fts_rows:
                    vector_scores = normalize_scores(raw_scores)
                else:
                    vector_scores = {
                        key: score for key, score in raw_scores.items() if score >= MIN_VECTOR_ONLY_SCORE
                    }
                    vector_rows = {key: row for key, row in vector_rows.items() if key in vector_scores}

    merged: dict[str, Match] = {}

    for row in fts_rows:
        snippet = choose_snippet(row)
        key = row_key(row)
        merged[key] = Match(
            provider=row["provider"],
            session_id=row["session_id"],
            title=row["title"] or "(untitled)",
            timestamp=row["timestamp"] or "",
            cwd=row["cwd"] or "",
            file_path=row["file_path"],
            snippet=snippet,
            kind=row["kind"],
            score=text_scores.get(key, 0.0) * index_config["text_weight"],
            text_score=text_scores.get(key, 0.0),
            vector_score=0.0,
            entry_id=int(row["entry_id"]),
        )

    for key, row in vector_rows.items():
        snippet = normalize_text(str(row["content"] or ""))[:280]
        score = vector_scores.get(key, 0.0)
        if not semantic and key not in merged:
            continue
        if key in merged:
            merged[key].vector_score = score
            merged[key].score += score * index_config["vector_weight"]
        else:
            merged[key] = Match(
                provider=row["provider"],
                session_id=row["session_id"],
                title=row["title"] or "(untitled)",
                timestamp=row["timestamp"] or "",
                cwd=row["cwd"] or "",
                file_path=row["file_path"],
                snippet=snippet,
                kind=row["kind"],
                score=score * index_config["vector_weight"],
                text_score=0.0,
                vector_score=score,
                entry_id=int(row["entry_id"]),
            )

    matches = list(merged.values())
    matches.sort(key=lambda item: (item.score, parse_time(item.timestamp)), reverse=True)
    return dedupe_matches(matches)[:limit]


def render_text(matches: list[Match], *, mode: str) -> str:
    if not matches:
        return "No matching conversations found."
    lines: list[str] = [f"Mode: {mode}"]
    for index, match in enumerate(matches, 1):
        lines.append(f"{index}. [{match.provider}] {match.title}")
        if match.timestamp:
            lines.append(f"   time: {match.timestamp}")
        if match.cwd:
            lines.append(f"   cwd: {match.cwd}")
        lines.append(f"   kind: {match.kind}")
        lines.append(f"   session: {match.session_id}")
        lines.append(f"   file: {match.file_path}")
        lines.append(f"   score: {match.score:.3f} (text={match.text_score:.3f}, vector={match.vector_score:.3f})")
        lines.append(f"   match: {match.snippet}")
        if match.entry_id:
            lines.append(f"   expand: {COMMAND} fetch --entry-id {match.entry_id} --before 3 --after 3")
    return "\n".join(lines)


def render_combined_text(items: list[dict[str, Any]], *, mode: str) -> str:
    if not items:
        return "No matching conversations or knowledge documents found."
    lines: list[str] = [f"Mode: {mode}"]
    for index, item in enumerate(items, 1):
        if item["result_type"] == "chat":
            match: Match = item["match"]
            lines.append(f"{index}. [chat:{match.provider}] {match.title}")
            if match.timestamp:
                lines.append(f"   time: {match.timestamp}")
            if match.cwd:
                lines.append(f"   cwd: {match.cwd}")
            lines.append(f"   kind: {match.kind}")
            lines.append(f"   session: {match.session_id}")
            lines.append(f"   file: {match.file_path}")
            lines.append(f"   score: {match.score:.3f} (text={match.text_score:.3f}, vector={match.vector_score:.3f})")
            lines.append(f"   match: {match.snippet}")
            if match.entry_id:
                lines.append(f"   expand: {COMMAND} fetch --entry-id {match.entry_id} --before 3 --after 3")
        else:
            match = item["match"]
            lines.append(f"{index}. [knowledge:{match.source}] {match.title}")
            if match.url:
                lines.append(f"   url: {match.url}")
            if match.updated_at:
                lines.append(f"   updated: {match.updated_at}")
            lines.append(f"   doc: {match.doc_id}")
            lines.append(f"   kind: {match.kind}")
            lines.append(f"   score: {match.score:.3f} (text={match.text_score:.3f}, vector={match.vector_score:.3f})")
            lines.append(f"   match: {match.snippet}")
    return "\n".join(lines)


def chat_match_json(match: Match) -> dict[str, Any]:
    return {
        "provider": match.provider,
        "session_id": match.session_id,
        "title": match.title,
        "timestamp": match.timestamp,
        "cwd": match.cwd,
        "file_path": match.file_path,
        "snippet": match.snippet,
        "kind": match.kind,
        "score": round(match.score, 6),
        "text_score": round(match.text_score, 6),
        "vector_score": round(match.vector_score, 6),
    }


def combined_json(item: dict[str, Any]) -> dict[str, Any]:
    if item["result_type"] == "chat":
        data = chat_match_json(item["match"])
        data["result_type"] = "chat"
        return data
    match = item["match"]
    return {
        "result_type": "knowledge",
        "source": match.source,
        "doc_id": match.doc_id,
        "title": match.title,
        "url": match.url,
        "updated_at": match.updated_at,
        "parent_id": match.parent_id,
        "kind": match.kind,
        "snippet": match.snippet,
        "score": round(match.score, 6),
        "text_score": round(match.text_score, 6),
        "vector_score": round(match.vector_score, 6),
    }


def resolve_jsonl_path(file_path: str) -> str | None:
    """Return the actual path to a JSONL file, falling back to the Codex archived_sessions dir."""
    import os
    if os.path.exists(file_path):
        return file_path
    # Codex moves active sessions to archived_sessions after they close
    if "/sessions/" in file_path:
        basename = os.path.basename(file_path)
        sessions_dir = os.path.dirname(os.path.dirname(file_path))  # strip date subfolder
        candidate = os.path.join(sessions_dir, "archived_sessions", basename)
        if os.path.exists(candidate):
            return candidate
    return None


def find_thinking_in_jsonl(file_path: str, timestamp: str, content_start: str) -> str | None:
    """Return the thinking text that immediately preceded a text block in the JSONL, or None."""
    actual_path = resolve_jsonl_path(file_path)
    if actual_path is None:
        return None
    ts_prefix = timestamp[:19]
    probe = content_start[:50]
    try:
        with open(actual_path, encoding="utf-8") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return None
    for i, raw in enumerate(raw_lines):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not obj.get("timestamp", "").startswith(ts_prefix):
            continue
        msg = obj.get("message", {})
        if msg.get("role") != "assistant":
            continue
        for block in msg.get("content", []):
            if isinstance(block, dict) and block.get("type") == "text":
                if block.get("text", "")[:50] == probe:
                    # Found the matching text line — look at line before for thinking
                    if i > 0:
                        try:
                            prev = json.loads(raw_lines[i - 1])
                        except json.JSONDecodeError:
                            break
                        prev_msg = prev.get("message", {})
                        for pb in prev_msg.get("content", []):
                            if isinstance(pb, dict) and pb.get("type") == "thinking":
                                return pb.get("thinking", "") or None
    return None


def run_fetch(entry_id: int, before: int, after: int, full: bool, thinking: bool, db_path: Path) -> int:
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        target = conn.execute("SELECT * FROM convo_entries WHERE id = ?", [entry_id]).fetchone()
        if target is None:
            print(f"Entry {entry_id} not found in database.", file=sys.stderr)
            return 1
        session_id = target["session_id"]
        file_path = target["file_path"]

        siblings = conn.execute(
            "SELECT * FROM convo_entries WHERE session_id = ? AND file_path = ? ORDER BY id",
            [session_id, file_path],
        ).fetchall()

        pos = next((i for i, e in enumerate(siblings) if e["id"] == entry_id), None)
        if pos is None:
            siblings = conn.execute(
                "SELECT * FROM convo_entries WHERE session_id = ? ORDER BY id",
                [session_id],
            ).fetchall()
            pos = next((i for i, e in enumerate(siblings) if e["id"] == entry_id), 0)

        start = max(0, pos - before)
        end = min(len(siblings), pos + after + 1)
        window = siblings[start:end]

        base = f"{COMMAND} fetch --entry-id {entry_id}"
        jsonl_available = resolve_jsonl_path(file_path) is not None

        lines: list[str] = [
            f"Fetch context: entry {entry_id}  (pos {pos + 1}/{len(siblings)} in session)",
            f"Session : {session_id}",
            f"File    : {file_path}",
            f"Window  : {end - start} of {len(siblings)} entries shown",
            f"",
            f"Options:",
            f"  {base} --before <N> --after <N>   ← widen/shift window",
            f"  {base} --full                       ← show all {len(siblings)} entries in session",
        ]
        if jsonl_available:
            lines.append(f"  {base} --thinking                   ← include reasoning blocks (Claude only)")
            lines.append(f"  {base} --thinking --full            ← both")
        lines.append("")
        # --full means show every entry in the session, not just the window
        if full:
            window = siblings

        for entry in window:
            is_target = entry["id"] == entry_id
            marker = ">>>" if is_target else "   "
            role = entry["role"] or entry["kind"] or "?"
            ts = entry["timestamp"] or ""
            content = normalize_text(str(entry["content"] or ""))

            # Recover thinking block from raw JSONL for assistant text entries (never truncated)
            thinking_text: str | None = None
            if thinking and role == "assistant" and ts and entry["content"]:
                thinking_text = find_thinking_in_jsonl(file_path, ts, str(entry["content"]))

            header = f"{marker} [{entry['id']}] {role}  {ts}"
            lines.append(header)
            if thinking_text:
                lines.append("    ╔─ thinking ─────────────────────────────────────────")
                for tl in thinking_text.splitlines():
                    lines.append(f"    ║ {tl}")
                lines.append("    ╚────────────────────────────────────────────────────")
            for text_line in content.splitlines():
                lines.append(f"    {text_line}")
            lines.append("")


        print("\n".join(lines))
        return 0
    finally:
        conn.close()


def run_fetch_cmd(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="recall.py fetch",
        description="Expand context around a matched entry using its DB entry-id",
    )
    parser.add_argument("--entry-id", type=int, required=True, help="DB entry id shown in search output")
    parser.add_argument("--before", type=int, default=3, metavar="N", help="Entries to show before the match (default 3)")
    parser.add_argument("--after", type=int, default=3, metavar="N", help="Entries to show after the match (default 3)")
    parser.add_argument("--full", action="store_true", help="Show the entire session (all entries), not just the --before/--after window")
    parser.add_argument("--thinking", action="store_true", help="Show extended thinking blocks recovered from raw JSONL")
    args = parser.parse_args(argv)

    registry = load_registry()
    index_config = load_index_config(registry)
    return run_fetch(args.entry_id, args.before, args.after, args.full, args.thinking, index_config["db_path"])


def ask_sources_from_args(args: argparse.Namespace) -> str:
    if args.sources:
        return args.sources
    if args.knowledge:
        if args.knowledge_source == "all":
            return "knowledge"
        return args.knowledge_source
    if args.include_knowledge:
        if args.knowledge_source == "all":
            return "chat,knowledge"
        return f"chat,{args.knowledge_source}"
    if args.provider == "all":
        return "chat"
    return args.provider


def run_agent_context_ask(args: argparse.Namespace) -> int:
    if args.refresh:
        try:
            maybe_refresh_index(INDEXER, True)
        except subprocess.CalledProcessError as exc:
            print("Index refresh failed; aborting context ask.", file=sys.stderr)
            return exc.returncode or 1

    cmd = [
        sys.executable,
        str(AGENT_CONTEXT),
        "ask",
        args.query,
        "--range",
        args.range or "all",
        "--sources",
        ask_sources_from_args(args),
    ]
    if args.since:
        cmd.extend(["--since", args.since])
    if args.until:
        cmd.extend(["--until", args.until])
    if args.limit is not None:
        cmd.extend(["--limit", str(args.limit)])
    if args.retrieval_query is not None:
        cmd.extend(["--retrieval-query", args.retrieval_query])
    if not args.assistant:
        cmd.append("--no-assistant")
    if args.json:
        cmd.append("--json")
    if args.no_llm:
        cmd.append("--no-llm")
    if args.llm_timeout is not None:
        cmd.extend(["--llm-timeout", str(args.llm_timeout)])
    if args.no_cache:
        cmd.append("--no-cache")
    return subprocess.run(cmd, check=False).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Search Claude and Codex conversation history from the shared index")
    parser.add_argument("query", help="Search text")
    parser.add_argument("--provider", choices=["all", "claude", "codex"], default="all")
    parser.add_argument("--ask", action="store_true", help="Route to agent_context.py ask for prompt/time-window answering")
    parser.add_argument("--knowledge", action="store_true", help="Search the shared knowledge index instead of chat transcripts")
    parser.add_argument("--include-knowledge", action="store_true", help="Search chat transcripts and knowledge, then return one ranked list")
    parser.add_argument("--knowledge-source", default="all", help="Knowledge source to search when --knowledge is set, such as notes")
    parser.add_argument("--sources", default=None, help="Context sources for --ask, such as chat,notes")
    parser.add_argument("--range", default=None, help="Time range for --ask; defaults to all for search-CLI compatibility")
    parser.add_argument("--since", default=None, help="Inclusive local/ISO start time for --ask")
    parser.add_argument("--until", default=None, help="Exclusive local/ISO end time for --ask")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--retrieval-query", default=None, help="With --ask, use this query for retrieval while using the positional query as the synthesis prompt. Pass an empty string to retrieve the full time window.")
    parser.add_argument("--assistant", action="store_true", help="Include assistant messages")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--semantic", action="store_true", help="Allow vector-only semantic fallback and expansion")
    parser.add_argument("--hybrid", action="store_true", help="Use vectors to rerank exact/keyword matches")
    parser.add_argument("--text-only", action="store_true", help="Use FTS only and skip vector reranking")
    parser.add_argument("--no-llm", action="store_true", help="With --ask, return cached extractive output instead of LLM synthesis")
    parser.add_argument("--llm-timeout", type=int, default=None, help="With --ask, override LLM timeout seconds")
    parser.add_argument("--no-cache", action="store_true", help="With --ask, bypass summary-cache reads and refresh summaries")
    parser.add_argument("--refresh", action="store_true", help="Refresh the shared index before searching")
    parser.add_argument("--exclude-session", action="append", default=None, metavar="ID", help="Session id to exclude from results (repeatable); adds to the current live session, which is already excluded by default")
    parser.add_argument("--include-current", action="store_true", help="Include the current/live session in results (by default it is excluded so a search never surfaces its own in-progress turns)")
    return parser


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "fetch":
        return run_fetch_cmd(sys.argv[2:])

    args = build_parser().parse_args()

    # Resolve current-session exclusion into the environment so the same policy
    # applies to the direct search below and to the --ask subprocess (which
    # inherits os.environ). current_session_ids() reads these vars.
    if args.include_current:
        os.environ["AGENT_CHAT_SEARCH_INCLUDE_CURRENT"] = "1"
    if args.exclude_session:
        existing = os.environ.get("AGENT_CHAT_SEARCH_EXCLUDE_SESSIONS", "")
        os.environ["AGENT_CHAT_SEARCH_EXCLUDE_SESSIONS"] = ",".join(
            part for part in [existing, *args.exclude_session] if part
        )

    if args.ask:
        return run_agent_context_ask(args)

    if args.knowledge:
        cmd = [sys.executable, str(KNOWLEDGE_SEARCH), args.query, "--source", args.knowledge_source]
        if args.limit is not None:
            cmd.extend(["--limit", str(args.limit)])
        if args.json:
            cmd.append("--json")
        if args.semantic:
            cmd.append("--semantic")
        if args.hybrid:
            cmd.append("--hybrid")
        if args.text_only:
            cmd.append("--text-only")
        return subprocess.run(cmd, check=False).returncode

    registry = load_registry()
    index_config = load_index_config(registry)
    db_path = index_config["db_path"]

    if not db_path.exists():
        try:
            run_bootstrap_index(INDEXER)
        except subprocess.CalledProcessError:
            print(
                f"Shared conversation index is missing and bootstrap failed. Try: python3 {INDEXER}",
                file=sys.stderr,
            )
            return 1

    try:
        maybe_refresh_index(INDEXER, args.refresh)
    except subprocess.CalledProcessError:
        print("Index refresh failed; continuing with the last successful database.", file=sys.stderr)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        limit = args.limit if args.limit is not None else index_config["default_limit"]
        text_only = args.text_only or not (args.semantic or args.hybrid)
        if not text_only and not ollama_ready(index_config["ollama_url"]):
            print("Ollama が動いていないので、言葉だけで探します（README の「意味で探す」を見てください）", file=sys.stderr)
        matches = search_database(
            conn,
            args.query,
            provider=args.provider,
            include_assistant=args.assistant,
            limit=limit,
            semantic=args.semantic,
            text_only=text_only,
            index_config=index_config,
            exclude_sessions=current_session_ids(),
        )
    finally:
        conn.close()

    knowledge_matches: list[Any] = []
    if args.include_knowledge:
        import search_agent_knowledge

        knowledge_registry = search_agent_knowledge.load_registry()
        knowledge_config = search_agent_knowledge.load_index_config(knowledge_registry)
        knowledge_db_path = knowledge_config["db_path"]
        if not knowledge_db_path.exists():
            subprocess.run([sys.executable, str(HERE / "agent_knowledge_index.py"), "--init"], check=False)
        if knowledge_db_path.exists():
            knowledge_conn = sqlite3.connect(knowledge_db_path)
            knowledge_conn.row_factory = sqlite3.Row
            try:
                knowledge_matches = search_agent_knowledge.search_database(
                    knowledge_conn,
                    args.query,
                    source=args.knowledge_source,
                    limit=limit,
                    semantic=args.semantic,
                    text_only=text_only,
                    index_config=knowledge_config,
                )
            finally:
                knowledge_conn.close()

    if args.include_knowledge:
        combined: list[dict[str, Any]] = [
            {"result_type": "chat", "match": match, "score": match.score, "time": parse_time(match.timestamp)}
            for match in matches
        ]
        combined.extend(
            {
                "result_type": "knowledge",
                "match": match,
                "score": match.score,
                "time": search_agent_knowledge.parse_time(match.updated_at),
            }
            for match in knowledge_matches
        )
        combined.sort(key=lambda item: (item["score"], item["time"]), reverse=True)
        combined = combined[:limit]
        if args.json:
            print(json.dumps([combined_json(item) for item in combined], ensure_ascii=False, indent=2))
        else:
            mode = "semantic" if args.semantic else "hybrid" if args.hybrid else "fts"
            print(render_combined_text(combined, mode=mode))
        return 0

    if args.json:
        print(
            json.dumps(
                [chat_match_json(match) for match in matches],
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        mode = "semantic" if args.semantic else "hybrid" if args.hybrid else "fts"
        print(render_text(matches, mode=mode))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
