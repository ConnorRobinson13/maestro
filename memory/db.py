"""Postgres (pgvector) storage + hybrid search for session memory.

Reuses the project convention: psycopg2 + DATABASE_URL (agents/mahler/db.py). Hooks run on
the host, so DATABASE_URL is loaded from infra/.env (the 'localhost outside Docker' variant).
"""

import os
import pathlib

import psycopg2

from .ollama import vec_literal

_ENV_FILE = pathlib.Path(__file__).resolve().parents[1] / "infra" / ".env"

# Skip re-inserting a near-identical fact (cosine similarity above this).
DEDUP_SIM = 0.95


def _load_env() -> None:
    """Populate DATABASE_URL etc. from infra/.env if not already in the environment."""
    if os.environ.get("DATABASE_URL") or not _ENV_FILE.exists():
        return
    for line in _ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip())


def _conn():
    _load_env()
    return psycopg2.connect(os.environ["DATABASE_URL"])


def is_duplicate(cur, vec: list[float]) -> bool:
    """True if a stored memory is near-identical to this embedding."""
    cur.execute(
        """SELECT 1 - (embedding <=> %s::vector) AS sim
           FROM cc_memory.memories
           WHERE embedding IS NOT NULL
           ORDER BY embedding <=> %s::vector
           LIMIT 1""",
        (vec_literal(vec), vec_literal(vec)),
    )
    row = cur.fetchone()
    return bool(row and row[0] is not None and row[0] >= DEDUP_SIM)


def insert_memory(session_id: str, kind: str, content: str, vec: list[float]) -> bool:
    """Insert one memory item unless a near-duplicate already exists. Returns True if stored."""
    conn = _conn()
    try:
        cur = conn.cursor()
        if is_duplicate(cur, vec):
            return False
        cur.execute(
            """INSERT INTO cc_memory.memories (session_id, kind, content, embedding, content_tsv)
               VALUES (%s, %s, %s, %s::vector, to_tsvector('english', %s))""",
            (session_id, kind, content, vec_literal(vec), content),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def vector_search(vec: list[float], k: int = 20) -> list[dict]:
    """Top-k by cosine similarity. Returns id/kind/content/sim."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT id, kind, content, 1 - (embedding <=> %s::vector) AS sim
               FROM cc_memory.memories
               WHERE embedding IS NOT NULL
               ORDER BY embedding <=> %s::vector
               LIMIT %s""",
            (vec_literal(vec), vec_literal(vec), k),
        )
        return [
            {"id": r[0], "kind": r[1], "content": r[2], "sim": float(r[3])}
            for r in cur.fetchall()
        ]
    finally:
        conn.close()


def fts_search(query: str, k: int = 20) -> list[dict]:
    """Top-k by full-text (BM25-ish) rank. Returns id/kind/content/rank."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT m.id, m.kind, m.content, ts_rank_cd(m.content_tsv, q) AS rank
               FROM cc_memory.memories m, websearch_to_tsquery('english', %s) q
               WHERE m.content_tsv @@ q
               ORDER BY rank DESC
               LIMIT %s""",
            (query, k),
        )
        return [
            {"id": r[0], "kind": r[1], "content": r[2], "rank": float(r[3])}
            for r in cur.fetchall()
        ]
    finally:
        conn.close()


def mark_captured(session_id: str) -> None:
    """Record that a session has been processed (idempotent)."""
    if not session_id:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO cc_memory.captured_sessions (session_id) VALUES (%s) "
            "ON CONFLICT (session_id) DO NOTHING",
            (session_id,),
        )
        conn.commit()
    finally:
        conn.close()


def captured_session_ids() -> set:
    """All session ids already processed (or baselined)."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT session_id FROM cc_memory.captured_sessions")
        return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


def ledger_is_empty() -> bool:
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM cc_memory.captured_sessions LIMIT 1")
        return cur.fetchone() is None
    finally:
        conn.close()


def baseline_sessions(session_ids: list[str]) -> None:
    """Seed the ledger so pre-existing transcripts are never backfilled."""
    if not session_ids:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO cc_memory.captured_sessions (session_id) VALUES (%s) "
            "ON CONFLICT (session_id) DO NOTHING",
            [(s,) for s in session_ids],
        )
        conn.commit()
    finally:
        conn.close()


def touch_recall(ids: list[int]) -> None:
    """Bump recall stats for items that were surfaced (feeds future decay/pruning)."""
    if not ids:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """UPDATE cc_memory.memories
               SET recall_count = recall_count + 1, last_recalled_at = NOW()
               WHERE id = ANY(%s)""",
            (ids,),
        )
        conn.commit()
    finally:
        conn.close()
