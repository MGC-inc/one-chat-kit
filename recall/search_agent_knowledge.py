#!/usr/bin/env python3
from __future__ import annotations

import argparse
import heapq
import json
import math
import sqlite3
import struct
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from kit_config import DATA_DIR, HERE, load_registry

from agent_convo_index import embed_text, fts_source


INDEXER = HERE / "agent_knowledge_index.py"
DEFAULT_DB_PATH = DATA_DIR / "agent-knowledge.db"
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
    source: str
    doc_id: str
    title: str
    url: str
    updated_at: str
    parent_id: str
    kind: str
    snippet: str
    score: float
    text_score: float
    vector_score: float


def load_index_config(registry: dict[str, Any]) -> dict[str, Any]:
    config = registry.get("knowledge_index", {})
    if not isinstance(config, dict):
        config = {}
    conversation_config = registry.get("conversation_index", {})
    if not isinstance(conversation_config, dict):
        conversation_config = {}
    vector_weight = float(config.get("vector_weight", conversation_config.get("vector_weight", DEFAULT_VECTOR_WEIGHT)))
    text_weight = float(config.get("text_weight", conversation_config.get("text_weight", DEFAULT_TEXT_WEIGHT)))
    total = vector_weight + text_weight
    if total <= 0:
        vector_weight, text_weight = DEFAULT_VECTOR_WEIGHT, DEFAULT_TEXT_WEIGHT
        total = vector_weight + text_weight
    return {
        "db_path": Path(str(config.get("db_path", DEFAULT_DB_PATH))),
        "embedding_model": str(config.get("embedding_model", conversation_config.get("embedding_model", DEFAULT_EMBED_MODEL))),
        "ollama_url": str(config.get("ollama_url", conversation_config.get("ollama_url", DEFAULT_OLLAMA_URL))),
        "ollama_keep_alive": str(config.get("ollama_keep_alive", conversation_config.get("ollama_keep_alive", DEFAULT_OLLAMA_KEEP_ALIVE))),
        "vector_weight": vector_weight / total,
        "text_weight": text_weight / total,
        "default_limit": int(config.get("default_limit", conversation_config.get("default_limit", DEFAULT_LIMIT))),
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


def normalize_scores(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    high = max(values.values())
    low = min(values.values())
    if math.isclose(high, low):
        return {key: 1.0 for key in values}
    span = high - low
    return {key: (value - low) / span for key, value in values.items()}


def row_key(row: sqlite3.Row) -> str:
    return f"{row['source']}|{row['doc_id']}|{row['chunk_id']}|{row['entry_id']}"


def fts_rank_scores(rows: list[sqlite3.Row]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for row in rows:
        key = row_key(row)
        score = -float(row["rank"])
        if key not in scores or score > scores[key]:
            scores[key] = score
    return scores


def choose_snippet(row: sqlite3.Row) -> str:
    snippet = row["snippet"] if "snippet" in row.keys() else None
    if snippet:
        return normalize_text(str(snippet))
    return normalize_text(str(row["content"] or ""))[:280]


def fts_candidates(conn: sqlite3.Connection, query: str, *, source: str, limit: int) -> list[sqlite3.Row]:
    where_parts = ["1=1"]
    params: list[Any] = []
    if source != "all":
        where_parts.append("k.source = ?")
        params.append(source)
    where_clause = " AND ".join(where_parts)

    rows: list[sqlite3.Row] = []
    seen_ids: set[int] = set()
    for match_query in build_match_query(query):
        if rows and '" OR "' in match_query:
            break
        columns, source_sql, match_sql, match_values = fts_source("knowledge_chunks_fts", "k", match_query)
        sql = f"""
            SELECT
              k.id AS entry_id,
              k.source,
              k.doc_id,
              k.chunk_id,
              k.url,
              k.title,
              k.parent_id,
              k.updated_at,
              k.kind,
              k.content,
              k.embedding,
              {columns}
            FROM {source_sql}
            WHERE {match_sql} AND {where_clause}
            ORDER BY rank, k.id DESC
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
    source: str,
    result_limit: int,
) -> list[sqlite3.Row]:
    where_parts = ["embedding IS NOT NULL"]
    params: list[Any] = []
    if source != "all":
        where_parts.append("source = ?")
        params.append(source)
    sql = f"""
        SELECT id AS entry_id, source, doc_id, chunk_id, url, title, parent_id, updated_at, kind, content, embedding
        FROM knowledge_chunks
        WHERE {' AND '.join(where_parts)}
    """
    try:
        import numpy as np
    except ImportError:
        scored: list[tuple[float, sqlite3.Row]] = []
        for row in conn.execute(sql, params):
            score = cosine_similarity(query_embedding, embedding_from_blob(row["embedding"]))
            if score >= MIN_VECTOR_SCORE:
                scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in scored[:result_limit]]

    query_vector = np.asarray(query_embedding, dtype=np.float64)
    query_norm = float(np.linalg.norm(query_vector))
    if query_vector.size == 0 or query_norm <= 0:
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
        if len(scored) < result_limit:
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


def embed_query(query: str, *, embedding_model: str, ollama_url: str, ollama_keep_alive: str) -> list[float]:
    return embed_text(query, embedding_model, ollama_url, ollama_keep_alive) or []


def search_database(
    conn: sqlite3.Connection,
    query: str,
    *,
    source: str,
    limit: int,
    semantic: bool,
    text_only: bool,
    index_config: dict[str, Any],
) -> list[Match]:
    fts_rows = fts_candidates(conn, query, source=source, limit=max(limit * 6, 30))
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
            ranked_rows = vector_candidates(
                conn,
                query_embedding,
                source=source,
                result_limit=max(limit * 8, 40),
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
                    vector_scores = {key: score for key, score in raw_scores.items() if score >= MIN_VECTOR_ONLY_SCORE}
                    vector_rows = {key: row for key, row in vector_rows.items() if key in vector_scores}

    merged: dict[str, Match] = {}
    for row in fts_rows:
        key = row_key(row)
        merged[key] = Match(
            source=row["source"],
            doc_id=row["doc_id"],
            title=row["title"] or "(untitled)",
            url=row["url"] or "",
            updated_at=row["updated_at"] or "",
            parent_id=row["parent_id"] or "",
            kind=row["kind"] or "",
            snippet=choose_snippet(row),
            score=text_scores.get(key, 0.0) * index_config["text_weight"],
            text_score=text_scores.get(key, 0.0),
            vector_score=0.0,
        )

    for key, row in vector_rows.items():
        score = vector_scores.get(key, 0.0)
        if not semantic and key not in merged:
            continue
        if key in merged:
            merged[key].vector_score = score
            merged[key].score += score * index_config["vector_weight"]
        else:
            merged[key] = Match(
                source=row["source"],
                doc_id=row["doc_id"],
                title=row["title"] or "(untitled)",
                url=row["url"] or "",
                updated_at=row["updated_at"] or "",
                parent_id=row["parent_id"] or "",
                kind=row["kind"] or "",
                snippet=normalize_text(str(row["content"] or ""))[:280],
                score=score * index_config["vector_weight"],
                text_score=0.0,
                vector_score=score,
            )

    matches = list(merged.values())
    matches.sort(key=lambda item: (item.score, parse_time(item.updated_at)), reverse=True)
    return matches[:limit]


def render_text(matches: list[Match], *, mode: str) -> str:
    if not matches:
        return "No matching knowledge documents found."
    lines: list[str] = [f"Mode: {mode}"]
    for index, match in enumerate(matches, 1):
        lines.append(f"{index}. [{match.source}] {match.title}")
        if match.url:
            lines.append(f"   url: {match.url}")
        if match.updated_at:
            lines.append(f"   updated: {match.updated_at}")
        lines.append(f"   doc: {match.doc_id}")
        lines.append(f"   kind: {match.kind}")
        lines.append(f"   score: {match.score:.3f} (text={match.text_score:.3f}, vector={match.vector_score:.3f})")
        lines.append(f"   match: {match.snippet}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Search shared agent knowledge sources")
    parser.add_argument("query", help="Search text")
    parser.add_argument("--source", default="all", help="Knowledge source label, such as notes, or all")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--semantic", action="store_true", help="Allow vector-only semantic fallback and expansion")
    parser.add_argument("--hybrid", action="store_true", help="Use vectors to rerank exact/keyword matches")
    parser.add_argument("--text-only", action="store_true", help="Use FTS only and skip vector reranking")
    parser.add_argument("--init", action="store_true", help="Initialize the knowledge index if it does not exist")
    parser.add_argument("--db-path", default=None, help="Override the registry database path")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    registry = load_registry()
    index_config = load_index_config(registry)
    if args.db_path:
        index_config["db_path"] = Path(args.db_path)
    db_path = index_config["db_path"]

    if args.init or not db_path.exists():
        import subprocess

        try:
            init_cmd = [sys.executable, str(INDEXER), "--init"]
            if args.db_path:
                init_cmd.extend(["--db-path", args.db_path])
            subprocess.run(init_cmd, check=True)
        except subprocess.CalledProcessError:
            print(f"Shared knowledge index is missing and bootstrap failed. Try: python3 {INDEXER} --init", file=sys.stderr)
            return 1

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        limit = args.limit if args.limit is not None else index_config["default_limit"]
        text_only = args.text_only or not (args.semantic or args.hybrid)
        matches = search_database(
            conn,
            args.query,
            source=args.source,
            limit=limit,
            semantic=args.semantic,
            text_only=text_only,
            index_config=index_config,
        )
    finally:
        conn.close()

    if args.json:
        print(
            json.dumps(
                [
                    {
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
                    for match in matches
                ],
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
