"""maestro.db.session — the unit-of-work seam for the data layer.

Every helper in `maestro.db` used to own its own transaction: open a connection,
run one statement, commit, close. That makes each helper safe in isolation and
makes composition impossible — an Apply that writes a snapshot, a proposal
status, and an event spans three transactions, so a crash between them leaves
the record half-written and the recovery logic has to reason about every
intermediate state.

`transaction()` is the seam that fixes that, and is now the only way in:

    from maestro.db import transaction, snapshot_before_apply, append_event

    with transaction() as s:
        snapshot_before_apply(..., session=s)
        append_event(..., session=s)
    # one commit here; any exception inside rolls back both

Every query helper takes an optional `session=` keyword. Passing one enrols the
helper in the caller's unit of work: it runs its statements on that connection
and does not commit, because the enclosing scope owns the outcome. Omitting it
keeps the historical behaviour exactly — one connection, one commit, released
when the helper returns.

`unit(session)` is the helper-side half of that: a helper body opens
`with unit(session) as s:` and stops caring which of the two it got. There is no
other form — no helper opens, commits or closes a connection itself, because
nothing here hands one out.

Connections come from `maestro.db.pool`, so a unit of work does not pay for a
fresh connect.
"""

from __future__ import annotations

import contextlib
from collections.abc import Generator

import psycopg2

from maestro.db import pool as _pool

# ── session ───────────────────────────────────────────────────────────────────


class Session:
    """One connection, one transaction, many queries — a unit of work.

    Obtained from `transaction()`, never constructed directly. Deliberately
    small: it runs statements and does not expose commit/rollback, because the
    scope that opened it decides the outcome — normal exit commits, an exception
    rolls back. That is the whole point of the seam; a helper deep inside a unit
    must not be able to commit or discard half of it.
    """

    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    @property
    def connection(self):
        """The underlying psycopg2 connection — how a helper joins this unit."""
        return self._conn

    def execute(self, sql: str, params=None):
        """Run one statement on this transaction; returns the cursor."""
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur


@contextlib.contextmanager
def transaction() -> Generator[Session, None, None]:
    """Open a transaction scope. Commits on normal exit, rolls back on any
    exception (including KeyboardInterrupt), then releases the connection.

        with transaction() as s:
            insert_proposal(..., session=s)
            append_event(..., session=s)
    """
    lease = _pool.get_pool().acquire()
    conn = lease.connection
    try:
        yield Session(conn)
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except psycopg2.Error:  # pragma: no cover — connection already lost
            pass
        raise
    finally:
        lease.release()


@contextlib.contextmanager
def unit(session: Session | None = None) -> Generator[Session, None, None]:
    """The unit of work a helper runs in — the caller's, or one of its own.

    This is the helper-side counterpart of `transaction()`, and the only thing a
    migrated helper body needs:

        def get_module(module_id, *, session=None):
            with unit(session) as s:
                ...

    Handed a session, it yields that session unchanged: the helper's statements
    join the caller's transaction, and the scope that opened it decides the
    outcome. Handed nothing, it opens a transaction of its own — one connection
    from the pool, one commit when the helper returns, rolled back if it raises.
    That is the historical one-helper-one-transaction behaviour, expressed with
    the same seam instead of a hand-rolled connect/commit/close.
    """
    if session is not None:
        yield session
        return
    with transaction() as owned:
        yield owned
