"""
db.py
=====
PostgreSQL primary store.

WHY PostgreSQL (vs. the earlier SQLite):
- It's a real client/server RDBMS — the same shape as what a production typeahead
  backend would use — with proper concurrency (MVCC: many readers + writers without
  the single-writer limit SQLite has). That makes the "distributed systems" story
  honest. TRADE-OFF: it needs a running server + credentials, so we lose SQLite's
  zero-setup "one file" convenience. Connection details come from DATABASE_URL so
  the app is portable across machines/CI.
- Every write is still an explicit statement we COUNT (`_db_writes`), so the
  batching evidence in the report is unchanged.

SCHEMA: one table `queries(query PRIMARY KEY, count BIGINT)`. The PRIMARY KEY index
makes "increment if exists, insert if new" a single atomic UPSERT
(INSERT ... ON CONFLICT ... DO UPDATE), and BIGINT comfortably holds counts in the
tens of millions and beyond.

CONCURRENCY: FastAPI serves requests on a thread pool. A psycopg2
ThreadedConnectionPool hands each thread its own connection and recycles them —
far cheaper than a fresh TCP+auth handshake per call (which matters more for a
networked DB than it did for SQLite's local file).
"""

from __future__ import annotations

import csv
import os
import threading
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import execute_values
from psycopg2.pool import ThreadedConnectionPool

from . import config

# Process-wide counter of rows actually written — the evidence behind the
# batching report (writes with vs. without). Guarded because many request
# threads may bump it.
_write_lock = threading.Lock()
_db_writes = 0

# Lazily-created connection pool (one per process).
_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:                     # double-checked: build once
                _pool = ThreadedConnectionPool(
                    minconn=1, maxconn=config.DB_POOL_MAX, dsn=config.DATABASE_URL
                )
    return _pool


@contextmanager
def _conn():
    """Borrow a pooled connection and always return it (even on error)."""
    pool = _get_pool()
    conn = pool.getconn()
    try:
        yield conn
    finally:
        pool.putconn(conn)


def init_db() -> None:
    """Create the table and, if empty, seed it from the canonical CSV
    (config.DATA_CSV). Seeding uses execute_values (multi-row INSERT) in one
    transaction. Seeding only happens when the store is EMPTY, so it never
    clobbers counts accumulated by live /search traffic on restart."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS queries ("
                "  query TEXT PRIMARY KEY,"
                "  count BIGINT NOT NULL"
                ")"
            )
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM queries")
            (n,) = cur.fetchone()
            if n == 0:
                if not os.path.exists(config.DATA_CSV):
                    raise FileNotFoundError(
                        f"{config.DATA_CSV} missing — restore the committed dataset file"
                    )
                with open(config.DATA_CSV, newline="", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    next(reader, None)            # header
                    rows = [(q, int(c)) for q, c in (r for r in reader if len(r) == 2)]
                execute_values(
                    cur,
                    "INSERT INTO queries (query, count) VALUES %s "
                    "ON CONFLICT (query) DO NOTHING",
                    rows,
                    page_size=10_000,
                )
                conn.commit()
                print(f"[db] seeded {len(rows):,} queries into PostgreSQL")
            else:
                print(f"[db] using existing PostgreSQL store ({n:,} queries)")


def load_all() -> list[tuple[str, int]]:
    """Return every (query, count) — used to build the in-memory index at startup
    from the SOURCE OF TRUTH (the DB), so the index never diverges from it."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT query, count FROM queries")
            return cur.fetchall()


def record_search(query: str, delta: int = 1) -> int:
    """Increment-if-exists / insert-if-new, atomically. Returns the NEW count.

    The synchronous write-through path (one DB write per search). RETURNING gives
    us the post-write count in the same round trip — no follow-up SELECT."""
    global _db_writes
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO queries (query, count) VALUES (%s, %s) "
                "ON CONFLICT (query) DO UPDATE "
                "SET count = queries.count + EXCLUDED.count "
                "RETURNING count",
                (query, delta),
            )
            (new_count,) = cur.fetchone()
            conn.commit()
    with _write_lock:
        _db_writes += 1
    return new_count


def record_batch(batch: dict[str, int]) -> dict[str, int]:
    """Apply an AGGREGATED batch of {query: delta} in ONE transaction and return
    the new absolute counts. The batched counterpart of record_search: one commit
    per flush instead of one per search. _db_writes grows by the number of
    DISTINCT rows written — the real DB work — which is what makes the batching
    win visible in the report.

    Note: batch keys are unique (already aggregated upstream), so a single
    multi-row UPSERT can't hit the same row twice (which Postgres would reject)."""
    global _db_writes
    items = list(batch.items())
    if not items:
        return {}
    with _conn() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                "INSERT INTO queries (query, count) VALUES %s "
                "ON CONFLICT (query) DO UPDATE "
                "SET count = queries.count + EXCLUDED.count",
                items,
                page_size=10_000,
            )
            # Read back authoritative counts. = ANY(%s) takes a Python list
            # directly — no manual placeholder building.
            qs = [q for q, _ in items]
            cur.execute(
                "SELECT query, count FROM queries WHERE query = ANY(%s)", (qs,)
            )
            new_counts = dict(cur.fetchall())
            conn.commit()
    with _write_lock:
        _db_writes += len(items)
    return new_counts


def db_write_count() -> int:
    """How many live row-writes have hit PostgreSQL since startup (for the report)."""
    with _write_lock:
        return _db_writes
