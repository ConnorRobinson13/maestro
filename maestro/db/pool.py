"""maestro.db.pool — reusable connections, one pool per DATABASE_URL.

Historically every helper in `maestro.db` opened its own psycopg2 connection,
committed, and closed it again — a TCP connect plus auth handshake per query.
This module keeps idle connections around and hands them back out instead.
Its only caller is `maestro.db.session`: a unit of work leases a connection for
its scope and releases it at the end, and releasing means "return to the pool"
rather than "hang up".

The pool is deliberately not a limiter. It bounds what it *retains* (default 10
idle connections, `MAESTRO_DB_POOL_SIZE`) and nothing else:

  Lazy
    Connections are opened on demand, never up front, so a one-shot script or a
    test run pays for exactly the connections it uses.

  Unbounded concurrency
    Before pooling, callers each opened their own connection and no burst could
    be refused. `acquire()` keeps that property — an empty idle list means a new
    connection, not a "pool exhausted" error. Connections beyond the retention
    size are closed on release rather than kept.

  Self-healing across a database restart
    A connection can die while sitting idle (Postgres restarted, `docker
    compose down`, a network blip). `acquire()` proves each one still works
    before handing it over and discards the dead, so the pool refills with live
    connections instead of raising until the host restarts. The check runs in
    autocommit mode so the caller receives an *idle* connection — otherwise the
    caller's `NOW()` would resolve to the check's transaction start, not their
    own.

Pools are keyed on the resolved DATABASE_URL. Tests point that env var at a
throwaway database mid-run; keying on the URL means such a pool can never serve
a connection to the wrong database.
"""

from __future__ import annotations

import os
import pathlib
import threading

import psycopg2
import psycopg2.extras

# ── environment ───────────────────────────────────────────────────────────────

_ENV_FILE = pathlib.Path(__file__).resolve().parents[2] / "infra" / ".env"


def _load_env() -> None:
    if os.environ.get("DATABASE_URL") or not _ENV_FILE.exists():
        return
    for line in _ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip())


def dsn() -> str:
    """The DATABASE_URL every connection in this process is opened against."""
    _load_env()
    return os.environ["DATABASE_URL"]


# ── connections ───────────────────────────────────────────────────────────────

#: How many idle connections a pool keeps for reuse. Not a concurrency cap —
#: see the module docstring. Override with MAESTRO_DB_POOL_SIZE, documented
#: alongside MAESTRO_DRAINER_WORKERS in infra/.env.example, which is where the
#: two are explained together.
_DEFAULT_POOL_SIZE = 10


def _pool_size() -> int:
    try:
        return max(1, int(os.environ.get("MAESTRO_DB_POOL_SIZE", _DEFAULT_POOL_SIZE)))
    except ValueError:
        return _DEFAULT_POOL_SIZE


def _connect(url: str):
    # RealDictCursor so callers get column-keyed dicts, not positional tuples.
    return psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor)


def _is_alive(conn) -> bool:
    """Round-trip a trivial query to prove the connection still works."""
    if conn.closed:
        return False
    try:
        conn.autocommit = True  # ping without leaving a transaction open
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except psycopg2.Error:
        return False
    finally:
        try:
            conn.autocommit = False
        except psycopg2.Error:  # pragma: no cover — connection already broken
            pass


def _discard(conn) -> None:
    try:
        conn.close()
    except psycopg2.Error:  # pragma: no cover — already gone
        pass


class Lease:
    """A borrowed connection and the right to hand it back, exactly once.

    Releasing twice would let two callers use one connection at the same time,
    so the second release is ignored rather than trusted.
    """

    __slots__ = ("connection", "_pool", "_released")

    def __init__(self, pool: ConnectionPool, conn):
        self.connection = conn
        self._pool = pool
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._pool.release(self.connection)


class ConnectionPool:
    """Idle connections for one DATABASE_URL, safe to share across threads."""

    def __init__(self, url: str, size: int):
        self._url = url
        self._size = size
        self._idle: list = []
        self._lock = threading.Lock()
        self._closed = False

    def acquire(self) -> Lease:
        """Borrow a live connection — reused if one is idle, opened if not."""
        while True:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                return Lease(self, _connect(self._url))
            if _is_alive(conn):
                return Lease(self, conn)
            _discard(conn)  # died while idle; try the next one

    def release(self, conn) -> None:
        """Take a connection back: keep it for reuse, or close it.

        Rolled back first — a connection must never be reused mid-transaction,
        and a helper that read without committing leaves one open. Rollback on
        an idle connection is free (psycopg2 sends nothing).
        """
        try:
            if conn.closed:
                return
            conn.rollback()
        except psycopg2.Error:
            _discard(conn)
            return
        with self._lock:
            if not self._closed and len(self._idle) < self._size:
                self._idle.append(conn)
                return
        _discard(conn)

    def closeall(self) -> None:
        """Close every idle connection. Leased ones close on release."""
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for conn in idle:
            _discard(conn)


# ── registry ──────────────────────────────────────────────────────────────────

_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()


def get_pool(url: str | None = None) -> ConnectionPool:
    """The pool for `url` (default: the resolved DATABASE_URL), created once."""
    url = url or dsn()
    with _pools_lock:
        pool = _pools.get(url)
        if pool is None:
            pool = ConnectionPool(url, _pool_size())
            _pools[url] = pool
        return pool


def close_all_pools() -> None:
    """Close every pooled connection (host shutdown, test teardown)."""
    with _pools_lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        pool.closeall()
