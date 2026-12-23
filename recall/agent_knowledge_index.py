#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from kit_config import DATA_DIR, load_registry, private_dir
from agent_convo_index import (
    DEFAULT_OLLAMA_KEEP_ALIVE,
    chunk_text,
    embed_text_groups,
    embedding_blob,
    normalize_text,
    redact,
    time_metadata,
)


DEFAULT_DB_PATH = DATA_DIR / "agent-knowledge.db"
DEFAULT_EMBED_MODEL = "bge-m3"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/embeddings"
DEFAULT_EMBED_BATCH_SIZE = 128
DEFAULT_EMBED_CONCURRENCY = 1
DEFAULT_MAX_CONTENT_CHARS = 1800
DEFAULT_CHUNK_OVERLAP_CHARS = 260


@dataclass
class KnowledgeDocument:
    source: str
    doc_id: str
    url: str
    title: str
    parent_id: str
    updated_at: str
    content: str
    metadata: dict[str, Any]


@dataclass
class KnowledgeChunk:
    source: str
    doc_id: str
    chunk_id: str
    url: str
    title: str
    parent_id: str
    updated_at: str
    kind: str
    content: str
    metadata: dict[str, Any]


def log(message: str) -> None:
    sys.stderr.write(f"[agent-knowledge-index] {datetime.now().isoformat(timespec='seconds')} {message}\n")


def load_index_config(registry: dict[str, Any]) -> dict[str, Any]:
    config = registry.get("knowledge_index", {})
    if not isinstance(config, dict):
        config = {}
    conversation_config = registry.get("conversation_index", {})
    if not isinstance(conversation_config, dict):
        conversation_config = {}
    return {
        "db_path": Path(str(config.get("db_path", DEFAULT_DB_PATH))),
        "embedding_model": str(config.get("embedding_model", conversation_config.get("embedding_model", DEFAULT_EMBED_MODEL))),
        "ollama_url": str(config.get("ollama_url", conversation_config.get("ollama_url", DEFAULT_OLLAMA_URL))),
        "ollama_keep_alive": str(config.get("ollama_keep_alive", conversation_config.get("ollama_keep_alive", DEFAULT_OLLAMA_KEEP_ALIVE))),
        "embedding_batch_size": int(config.get("embedding_batch_size", conversation_config.get("embedding_batch_size", DEFAULT_EMBED_BATCH_SIZE))),
        "embedding_concurrency": int(config.get("embedding_concurrency", conversation_config.get("embedding_concurrency", DEFAULT_EMBED_CONCURRENCY))),
        "max_content_chars": int(config.get("max_content_chars", DEFAULT_MAX_CONTENT_CHARS)),
        "chunk_overlap_chars": int(config.get("chunk_overlap_chars", DEFAULT_CHUNK_OVERLAP_CHARS)),
    }


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;

        CREATE TABLE IF NOT EXISTS knowledge_documents (
          source TEXT NOT NULL,
          doc_id TEXT NOT NULL,
          url TEXT,
          title TEXT,
          parent_id TEXT,
          updated_at TEXT,
          updated_epoch REAL,
          date_local TEXT,
          week_local TEXT,
          indexed_at TEXT NOT NULL,
          content_hash TEXT NOT NULL,
          metadata_json TEXT,
          PRIMARY KEY (source, doc_id)
        );

        CREATE TABLE IF NOT EXISTS knowledge_chunks (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL,
          doc_id TEXT NOT NULL,
          chunk_id TEXT NOT NULL,
          url TEXT,
          title TEXT,
          parent_id TEXT,
          updated_at TEXT,
          updated_epoch REAL,
          date_local TEXT,
          week_local TEXT,
          kind TEXT,
          content TEXT NOT NULL,
          metadata_json TEXT,
          embedding BLOB
        );

        CREATE INDEX IF NOT EXISTS knowledge_chunks_source_doc_idx
          ON knowledge_chunks(source, doc_id);

        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_chunks_fts USING fts5(
          title, content, content='knowledge_chunks', content_rowid='id', tokenize='trigram'
        );

        CREATE TRIGGER IF NOT EXISTS knowledge_chunks_ai AFTER INSERT ON knowledge_chunks BEGIN
          INSERT INTO knowledge_chunks_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
        END;

        CREATE TRIGGER IF NOT EXISTS knowledge_chunks_ad AFTER DELETE ON knowledge_chunks BEGIN
          INSERT INTO knowledge_chunks_fts(knowledge_chunks_fts, rowid, title, content)
          VALUES('delete', old.id, old.title, old.content);
        END;
        """
    )
    for table in ("knowledge_documents", "knowledge_chunks"):
        ensure_column(conn, table, "updated_epoch", "REAL")
        ensure_column(conn, table, "date_local", "TEXT")
        ensure_column(conn, table, "week_local", "TEXT")
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS knowledge_documents_updated_epoch_idx
          ON knowledge_documents(updated_epoch);
        CREATE INDEX IF NOT EXISTS knowledge_documents_source_time_idx
          ON knowledge_documents(source, updated_epoch);
        CREATE INDEX IF NOT EXISTS knowledge_chunks_updated_epoch_idx
          ON knowledge_chunks(updated_epoch);
        CREATE INDEX IF NOT EXISTS knowledge_chunks_source_time_idx
          ON knowledge_chunks(source, updated_epoch);
        CREATE INDEX IF NOT EXISTS knowledge_chunks_doc_time_idx
          ON knowledge_chunks(doc_id, updated_epoch);
        CREATE INDEX IF NOT EXISTS knowledge_chunks_date_local_idx
          ON knowledge_chunks(date_local);
        """
    )
    backfill_time_columns(conn)
    conn.commit()


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def backfill_time_columns(conn: sqlite3.Connection) -> int:
    updated = 0
    for table in ("knowledge_documents", "knowledge_chunks"):
        rows = conn.execute(
            f"""
            SELECT rowid, updated_at
            FROM {table}
            WHERE updated_at != ''
              AND updated_at IS NOT NULL
              AND (updated_epoch IS NULL OR date_local IS NULL OR week_local IS NULL)
            """
        ).fetchall()
        for row_id, updated_at in rows:
            epoch, date_local, week_local = time_metadata(str(updated_at or ""))
            if epoch is None:
                continue
            conn.execute(
                f"""
                UPDATE {table}
                   SET updated_epoch = ?,
                       date_local = ?,
                       week_local = ?
                 WHERE rowid = ?
                """,
                (epoch, date_local, week_local, row_id),
            )
            updated += 1
    return updated


def content_hash(document: KnowledgeDocument) -> str:
    payload = {
        "source": document.source,
        "doc_id": document.doc_id,
        "title": document.title,
        "updated_at": document.updated_at,
        "content": document.content,
        "metadata": document.metadata,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def stable_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def as_document(obj: dict[str, Any], default_source: str) -> KnowledgeDocument | None:
    source = normalize_text(str(obj.get("source") or default_source or "notes"))
    doc_id = normalize_text(str(obj.get("doc_id") or obj.get("page_id") or obj.get("id") or ""))
    url = normalize_text(str(obj.get("url") or obj.get("page_url") or ""))
    title = normalize_text(redact(str(obj.get("title") or obj.get("name") or "(untitled)")))
    content = str(obj.get("content") or obj.get("markdown") or obj.get("text") or "")
    content = normalize_text(content)
    if not doc_id:
        if url:
            doc_id = stable_id(url)
        elif title and content:
            doc_id = stable_id(f"{source}:{title}:{content[:200]}")
    if not doc_id or not content:
        return None
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    return KnowledgeDocument(
        source=source,
        doc_id=doc_id,
        url=url,
        title=title,
        parent_id=normalize_text(str(obj.get("parent_id") or obj.get("database_id") or "")),
        updated_at=normalize_text(str(obj.get("updated_at") or obj.get("last_edited_time") or "")),
        content=content,
        metadata=metadata,
    )


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                log(f"Skipping invalid JSON line in {path}")
                continue
            if isinstance(obj, dict):
                yield obj


def iter_folder(folder: Path) -> Iterable[dict[str, Any]]:
    """Notes kept as files (a Notion or Obsidian export, meeting notes): one document per file."""
    for path in sorted(folder.rglob("*")):
        hidden = any(part.startswith(".") for part in path.relative_to(folder).parts)
        if hidden or path.suffix.lower() not in {".md", ".txt", ".csv"} or not path.is_file():
            continue
        yield {
            "doc_id": str(path.resolve()),
            "url": str(path.resolve()),
            "title": path.stem,
            "parent_id": str(path.parent.relative_to(folder)),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
            "content": path.read_text(encoding="utf-8", errors="replace"),
        }


def iter_stdin_jsonl() -> Iterable[dict[str, Any]]:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            log("Skipping invalid JSON line from stdin")
            continue
        if isinstance(obj, dict):
            yield obj


def document_chunks(document: KnowledgeDocument, max_chars: int, overlap_chars: int) -> list[KnowledgeChunk]:
    chunks: list[KnowledgeChunk] = []
    title_chunk = document.title.strip()
    if title_chunk and title_chunk != "(untitled)":
        chunks.append(
            KnowledgeChunk(
                source=document.source,
                doc_id=document.doc_id,
                chunk_id="title",
                url=document.url,
                title=document.title,
                parent_id=document.parent_id,
                updated_at=document.updated_at,
                kind="title",
                content=title_chunk,
                metadata=document.metadata,
            )
        )
    for index, text in enumerate(chunk_text(document.content, max_chars, overlap_chars)):
        chunks.append(
            KnowledgeChunk(
                source=document.source,
                doc_id=document.doc_id,
                chunk_id=f"chunk-{index:04d}",
                url=document.url,
                title=document.title,
                parent_id=document.parent_id,
                updated_at=document.updated_at,
                kind="content",
                content=text,
                metadata=document.metadata,
            )
        )
    return chunks


def should_embed_chunk(chunk: KnowledgeChunk) -> bool:
    return len(chunk.content) >= 20


def ingest_document(
    conn: sqlite3.Connection,
    document: KnowledgeDocument,
    *,
    do_vectors: bool,
    force: bool,
    index_config: dict[str, Any],
) -> int:
    digest = content_hash(document)
    existing = conn.execute(
        "SELECT content_hash FROM knowledge_documents WHERE source = ? AND doc_id = ?",
        (document.source, document.doc_id),
    ).fetchone()
    if not force and existing and existing[0] == digest:
        return 0

    chunks = document_chunks(document, index_config["max_content_chars"], index_config["chunk_overlap_chars"])
    updated_epoch, date_local, week_local = time_metadata(document.updated_at)
    embedding_by_index: dict[int, bytes | None] = {}
    if do_vectors:
        targets = [(index, chunk.content) for index, chunk in enumerate(chunks) if should_embed_chunk(chunk)]
        batch_size = max(1, int(index_config["embedding_batch_size"]))
        batches = [targets[start : start + batch_size] for start in range(0, len(targets), batch_size)]
        text_groups = [[content for _, content in batch] for batch in batches]
        vector_groups = embed_text_groups(
            text_groups,
            index_config["embedding_model"],
            index_config["ollama_url"],
            index_config["ollama_keep_alive"],
            max(1, int(index_config["embedding_concurrency"])),
        )
        for batch, vectors in zip(batches, vector_groups):
            for (index, _), vector in zip(batch, vectors):
                embedding_by_index[index] = embedding_blob(vector)

    conn.execute("DELETE FROM knowledge_chunks WHERE source = ? AND doc_id = ?", (document.source, document.doc_id))
    conn.execute(
        """
        INSERT OR REPLACE INTO knowledge_documents (
          source, doc_id, url, title, parent_id, updated_at, updated_epoch,
          date_local, week_local, indexed_at, content_hash, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            document.source,
            document.doc_id,
            document.url,
            document.title,
            document.parent_id,
            document.updated_at,
            updated_epoch,
            date_local,
            week_local,
            datetime.now(timezone.utc).isoformat(),
            digest,
            json.dumps(document.metadata, ensure_ascii=False, sort_keys=True),
        ),
    )
    for index, chunk in enumerate(chunks):
        conn.execute(
            """
            INSERT INTO knowledge_chunks (
              source, doc_id, chunk_id, url, title, parent_id, updated_at, updated_epoch,
              date_local, week_local, kind, content, metadata_json, embedding
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chunk.source,
                chunk.doc_id,
                chunk.chunk_id,
                chunk.url,
                chunk.title,
                chunk.parent_id,
                chunk.updated_at,
                updated_epoch,
                date_local,
                week_local,
                chunk.kind,
                chunk.content,
                json.dumps(chunk.metadata, ensure_ascii=False, sort_keys=True),
                embedding_by_index.get(index),
            ),
        )
    return len(chunks)


def backfill_missing_embeddings(
    conn: sqlite3.Connection,
    *,
    index_config: dict[str, Any],
    limit: int | None,
) -> int:
    sql = """
        SELECT id, content
        FROM knowledge_chunks
        WHERE embedding IS NULL AND length(content) >= 20
        ORDER BY id DESC
    """
    params: tuple[int, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)

    updated = 0
    cursor = conn.execute(sql, params)
    batch_size = max(1, int(index_config["embedding_batch_size"]))
    concurrency = max(1, int(index_config["embedding_concurrency"]))
    while True:
        rows = cursor.fetchmany(batch_size * concurrency)
        if not rows:
            break
        row_groups = [rows[start : start + batch_size] for start in range(0, len(rows), batch_size)]
        text_groups = [[str(content) for _, content in row_group] for row_group in row_groups]
        vector_groups = embed_text_groups(
            text_groups,
            index_config["embedding_model"],
            index_config["ollama_url"],
            index_config["ollama_keep_alive"],
            concurrency,
        )
        for row_group, vectors in zip(row_groups, vector_groups):
            for (row_id, _), vector in zip(row_group, vectors):
                blob = embedding_blob(vector)
                if blob is None:
                    continue
                conn.execute("UPDATE knowledge_chunks SET embedding = ? WHERE id = ?", (blob, row_id))
                updated += 1
        if updated:
            conn.commit()
            log(f"Backfilled {updated} embeddings...")
    conn.commit()
    return updated


def configured_jsonl_paths(registry: dict[str, Any], source: str) -> list[Path]:
    sources = registry.get("knowledge_sources", {})
    source_config = sources.get(source, {}) if isinstance(sources, dict) else {}
    paths: list[Path] = []
    if isinstance(source_config, dict):
        cache_path = source_config.get("cache_path")
        if cache_path:
            paths.append(Path(str(cache_path)).expanduser())
        for path in source_config.get("cache_paths", []) or []:
            paths.append(Path(str(path)).expanduser())
    return paths


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Index shared agent knowledge sources into SQLite")
    parser.add_argument("--source", default="notes", help="Source label for JSONL records that omit source")
    parser.add_argument("--jsonl", action="append", default=[], help="JSONL file, or a folder of .md/.txt/.csv files, containing knowledge documents")
    parser.add_argument("--stdin-jsonl", action="store_true", help="Read JSONL documents from stdin")
    parser.add_argument("--configured", action="store_true", help="Index configured cache paths for the source from the settings file")
    parser.add_argument("--no-vectors", action="store_true", help="Skip embedding generation")
    parser.add_argument("--backfill-vectors", action="store_true", help="Generate missing embeddings for already-indexed chunks")
    parser.add_argument("--vector-limit", type=int, default=None, help="Maximum number of missing embeddings to backfill")
    parser.add_argument("--force", action="store_true", help="Reindex unchanged documents")
    parser.add_argument("--init", action="store_true", help="Only initialize the database")
    parser.add_argument("--db-path", default=None, help="Override the registry database path")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    registry = load_registry()
    index_config = load_index_config(registry)
    if args.db_path:
        index_config["db_path"] = Path(args.db_path)
    private_dir(index_config["db_path"].parent)
    conn = sqlite3.connect(index_config["db_path"], timeout=30)
    index_config["db_path"].chmod(0o600)
    try:
        init_db(conn)
        if args.init:
            return 0

        paths = [Path(value) for value in args.jsonl]
        if args.configured:
            paths.extend(configured_jsonl_paths(registry, args.source))

        documents: list[KnowledgeDocument] = []
        for path in paths:
            if not path.exists():
                log(f"Skipping missing JSONL path: {path}")
                continue
            for obj in iter_folder(path) if path.is_dir() else iter_jsonl(path):
                document = as_document(obj, args.source)
                if document:
                    documents.append(document)
        if args.stdin_jsonl:
            for obj in iter_stdin_jsonl():
                document = as_document(obj, args.source)
                if document:
                    documents.append(document)

        updated_docs = 0
        updated_chunks = 0
        for document in documents:
            count = ingest_document(
                conn,
                document,
                do_vectors=not args.no_vectors,
                force=args.force,
                index_config=index_config,
            )
            if count:
                updated_docs += 1
                updated_chunks += count
        conn.commit()
        if documents:
            log(f"Indexed {updated_docs}/{len(documents)} documents and {updated_chunks} chunks.")

        if args.backfill_vectors and not args.no_vectors:
            updated = backfill_missing_embeddings(conn, index_config=index_config, limit=args.vector_limit)
            log(f"Backfilled {updated} missing embeddings.")

        stats = conn.execute("SELECT COUNT(*), COUNT(DISTINCT source || ':' || doc_id) FROM knowledge_chunks").fetchone()
        log(f"Database now has {stats[0]} chunks across {stats[1]} documents.")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
