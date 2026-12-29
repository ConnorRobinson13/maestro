"""Unit-of-work seam: connection pool, Session, transaction() (U-131).

Two layers of coverage:

  * Unit tests (no DB) drive maestro.db.pool and maestro.db.session against a
    fake pool, so checkout/checkin, liveness discard, exhaustion overflow and
    commit/rollback ordering are asserted deterministically.
  * Integration tests (live Postgres, marked `integration`) prove the thing the
    seam exists for: several writes inside one transaction() commit together,
    and an exception inside the scope rolls all of them back.

The signature-compatibility test is the guardrail the expand half left behind:
every public helper must still be callable with its historical signature, and
must additionally accept `session=`. The `session=` keyword outlives the
connect-per-call form it was introduced beside.
"""

from __future__ import annotations

import inspect
import os
import uuid

import psycopg2
import pytest

from maestro import db as mdb
from maestro.db import failure_queue as fq
from maestro.db import pool as dbpool
from maestro.db import session as dbsession

# ============================================================================ #
# Fakes
# ============================================================================ #


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.rowcount = 0

    def execute(self, sql, params=None):
        if self._conn.broken:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        self._conn.statements.append((sql, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeConn:
    """Minimal psycopg2-connection stand-in that records lifecycle calls."""

    def __init__(self, name="c", broken=False):
        self.name = name
        self.broken = broken
        self.closed = 0
        self.autocommit = False
        self.statements: list[tuple] = []
        self.calls: list[str] = []

    def cursor(self, *a, **kw):
        return FakeCursor(self)

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")
        self.closed = 1


@pytest.fixture()
def fake_pool(monkeypatch):
    """A real ConnectionPool whose connections are fakes.

    The pool's own logic (reuse, retention, liveness) is what is under test, so
    only `_connect` is replaced.
    """
    made: list[FakeConn] = []

    def _connect(url):
        conn = FakeConn(name=f"c{len(made) + 1}")
        made.append(conn)
        return conn

    monkeypatch.setattr(dbpool, "_connect", _connect)
    pool = dbpool.ConnectionPool("postgresql://fake/db", size=2)
    pool.made = made  # type: ignore[attr-defined] — test handle on what it opened
    monkeypatch.setattr(dbpool, "get_pool", lambda url=None: pool)
    return pool


# ============================================================================ #
# 1. The pool
# ============================================================================ #


class TestConnectionPool:
    def test_idle_connection_is_reused_rather_than_reopened(self, fake_pool):
        """The whole point: a second caller must not pay for a fresh connect."""
        first = fake_pool.acquire()
        conn = first.connection
        first.release()

        second = fake_pool.acquire()

        assert second.connection is conn
        assert len(fake_pool.made) == 1

    def test_concurrent_callers_each_get_a_connection(self, fake_pool):
        """Retention is bounded; concurrency is not. Before pooling nobody could
        be refused a connection, and a burst past the pool size still isn't."""
        leases = [fake_pool.acquire() for _ in range(5)]

        conns = [lease.connection for lease in leases]
        assert len(set(id(c) for c in conns)) == 5, "no connection handed out twice"

    def test_connections_beyond_the_retention_size_are_closed(self, fake_pool):
        leases = [fake_pool.acquire() for _ in range(5)]
        for lease in leases:
            lease.release()

        kept = [c for c in fake_pool.made if not c.closed]
        assert len(kept) == fake_pool._size == 2
        assert len([c for c in fake_pool.made if c.closed]) == 3

    def test_release_rolls_back_before_pooling(self, fake_pool):
        """A read-only helper commits nothing, so its transaction is still open;
        the next borrower must never inherit it."""
        lease = fake_pool.acquire()
        lease.connection.cursor().execute("SELECT 1")
        lease.release()

        assert lease.connection.calls[-1] == "rollback"

    def test_release_is_idempotent(self, fake_pool):
        """A double release would hand one connection to two callers at once."""
        lease = fake_pool.acquire()
        lease.release()
        lease.release()

        a = fake_pool.acquire()
        b = fake_pool.acquire()
        assert a.connection is not b.connection

    def test_acquire_proves_the_connection_is_alive(self, fake_pool):
        conn = fake_pool.acquire()
        conn.release()

        reused = fake_pool.acquire()

        assert any("SELECT 1" in sql for sql, _ in reused.connection.statements)

    def test_liveness_check_leaves_no_open_transaction(self, fake_pool):
        """The check runs in autocommit so the caller starts idle — NOW() must
        mean the caller's transaction, not the check's."""
        lease = fake_pool.acquire()
        lease.release()

        assert fake_pool.acquire().connection.autocommit is False

    def test_connection_that_died_while_idle_is_replaced(self, fake_pool):
        """Postgres restarts; the pooled connection is dead but looks fine until
        it is used. Callers must not see that as an error."""
        lease = fake_pool.acquire()
        conn = lease.connection
        lease.release()
        conn.broken = True  # the database went away while it sat idle

        replacement = fake_pool.acquire()

        assert replacement.connection is not conn
        assert conn.closed, "the dead connection must be discarded, not re-pooled"

    def test_closeall_closes_idle_connections(self, fake_pool):
        fake_pool.acquire().release()
        fake_pool.closeall()

        assert all(c.closed for c in fake_pool.made)


class TestPoolRegistry:
    def test_pool_is_reused_per_dsn(self, monkeypatch):
        monkeypatch.setattr(dbpool, "_pools", {})

        a = dbpool.get_pool("postgresql://x/one")
        b = dbpool.get_pool("postgresql://x/one")
        c = dbpool.get_pool("postgresql://x/two")

        assert a is b
        assert c is not a

    def test_dsn_change_gets_its_own_pool(self, monkeypatch):
        """Tests point DATABASE_URL at a throwaway database mid-run; the pool is
        keyed on the URL so that never serves connections to the wrong DB."""
        monkeypatch.setattr(dbpool, "_pools", {})
        monkeypatch.setenv("DATABASE_URL", "postgresql://x/first")
        first = dbpool.get_pool()
        monkeypatch.setenv("DATABASE_URL", "postgresql://x/second")
        second = dbpool.get_pool()

        assert first is not second
        assert (first._url, second._url) == ("postgresql://x/first", "postgresql://x/second")

    def test_retention_is_configurable(self, monkeypatch):
        """MAESTRO_DB_POOL_SIZE is the knob an operator turns when the drainer
        runs more workers than the pool keeps connections (see
        infra/.env.example, where the two are documented together)."""
        monkeypatch.setattr(dbpool, "_pools", {})
        monkeypatch.setenv("MAESTRO_DB_POOL_SIZE", "25")

        assert dbpool.get_pool("postgresql://x/sized")._size == 25

    @pytest.mark.parametrize("value", ["", "lots", "0", "-3"])
    def test_an_unusable_setting_never_leaves_the_pool_broken(self, monkeypatch, value):
        """A typo in .env must not produce a pool that retains nothing (or a
        crash at the first query) — fall back rather than fail."""
        monkeypatch.setattr(dbpool, "_pools", {})
        monkeypatch.setenv("MAESTRO_DB_POOL_SIZE", value)

        assert dbpool.get_pool(f"postgresql://x/{value or 'empty'}")._size >= 1

    def test_close_all_pools_empties_the_registry(self, monkeypatch):
        monkeypatch.setattr(dbpool, "_pools", {})
        pool = dbpool.get_pool("postgresql://x/one")

        dbpool.close_all_pools()

        assert dbpool._pools == {}
        assert pool._closed


# ============================================================================ #
# 2. transaction() — the unit of work
# ============================================================================ #


def _outcome(conn) -> str:
    """What the scope decided: the FIRST commit/rollback on the connection.

    Anything after it is the pool's housekeeping rollback on release, not the
    unit of work's verdict.
    """
    return conn.calls[0] if conn.calls else ""


class TestTransaction:
    def test_commits_once_at_the_end(self, fake_pool):
        seen: dict = {}
        with dbsession.transaction() as s:
            seen["conn"] = s.connection
            s.execute("INSERT 1")
            s.execute("INSERT 2")
            assert seen["conn"].calls == [], "must not commit between statements"

        assert _outcome(seen["conn"]) == "commit"
        assert len(seen["conn"].statements) == 2, "the two inserts, one transaction"

    def test_rolls_back_and_reraises_on_exception(self, fake_pool):
        boom = RuntimeError("boom")
        seen: dict = {}
        with pytest.raises(RuntimeError) as excinfo:
            with dbsession.transaction() as s:
                seen["conn"] = s.connection
                s.execute("INSERT 1")
                raise boom

        assert excinfo.value is boom
        assert _outcome(seen["conn"]) == "rollback"
        assert "commit" not in seen["conn"].calls

    def test_connection_is_released_on_success(self, fake_pool):
        with dbsession.transaction():
            pass
        assert fake_pool.acquire().connection is fake_pool.made[0], "not returned to the pool"

    def test_connection_is_released_on_failure(self, fake_pool):
        with pytest.raises(ValueError):
            with dbsession.transaction():
                raise ValueError("nope")
        assert fake_pool.acquire().connection is fake_pool.made[0], "not returned to the pool"

    def test_rollback_on_generatorexit_style_unwind(self, fake_pool):
        """BaseException (KeyboardInterrupt, GeneratorExit) must roll back too —
        a half-written unit of work is exactly what the seam exists to prevent."""
        seen: dict = {}
        with pytest.raises(KeyboardInterrupt):
            with dbsession.transaction() as s:
                seen["conn"] = s.connection
                s.execute("INSERT 1")
                raise KeyboardInterrupt
        assert _outcome(seen["conn"]) == "rollback"

    def test_session_execute_returns_a_cursor(self, fake_pool):
        with dbsession.transaction() as s:
            cur = s.execute("SELECT 1", (1,))
            assert hasattr(cur, "fetchone")


# ============================================================================ #
# 3. There is one way in
# ============================================================================ #


class TestTheOnlyWayIn:
    """The contract half of expand–contract (#135): the connect-per-call form
    is not deprecated, it is absent."""

    def test_nothing_hands_out_a_connection_of_its_own(self):
        assert not hasattr(dbsession, "connection")
        assert not hasattr(mdb, "_conn")
        assert [n for n in vars(dbsession) if n.endswith("Handle")] == []

    def test_a_session_cannot_decide_the_units_outcome(self, fake_pool):
        """A helper deep inside a unit must not be able to commit or discard
        half of it — so Session exposes neither. The scope that opened it
        decides; a helper that cannot complete raises."""
        with dbsession.transaction() as s:
            assert not hasattr(s, "commit")
            assert not hasattr(s, "rollback")


# ============================================================================ #
# 4. Backwards compatibility of the helper surface
# ============================================================================ #

_HELPER_MODULES = (mdb, fq)


def _public_helpers(module):
    for name, obj in vars(module).items():
        if name.startswith("_") or not inspect.isfunction(obj):
            continue
        if obj.__module__ != module.__name__:
            continue  # re-exported from elsewhere
        yield name, obj


class TestHelperSignatures:
    @pytest.mark.parametrize("module", _HELPER_MODULES, ids=lambda m: m.__name__)
    def test_every_helper_accepts_a_session(self, module):
        missing = []
        for name, fn in _public_helpers(module):
            params = inspect.signature(fn).parameters
            p = params.get("session")
            if p is None or p.kind is not inspect.Parameter.KEYWORD_ONLY or p.default is not None:
                missing.append(name)
        assert missing == [], f"helpers without a keyword-only session=None: {missing}"

    @pytest.mark.parametrize("module", _HELPER_MODULES, ids=lambda m: m.__name__)
    def test_session_is_the_only_added_parameter(self, module):
        """Guardrail for the expand half: no call site changes, so no other
        parameter may appear, change order, or lose its default."""
        expected = {
            "create_module": (
                "name", "engine_adapter", "runnable_ref", "composer_name",
                "compute_config", "channels", "apply_zone", "secret_handle",
                "engine_workspace", "session",
            ),
            "list_modules": ("include_archived", "session"),
            "update_module": ("module_id", "session", "fields"),
            "append_event": ("module_id", "kind", "payload", "summary", "session"),
            "enqueue_failure": (
                "engine", "module_id", "runnable_ref", "job_id", "raw_payload",
                "occurred_at", "session",
            ),
            "claim_due_failures": ("limit", "session"),
            "update_proposal_status": ("proposal_id", "status", "expected", "applied_version", "session"),
        }
        for name, fn in _public_helpers(module):
            if name in expected:
                assert tuple(inspect.signature(fn).parameters) == expected[name]


# ============================================================================ #
# 5. Live-DB integration — the acceptance criterion
# ============================================================================ #


def _pg_available() -> bool:
    try:
        dbpool._load_env()
        url = os.environ.get("DATABASE_URL")
        if not url:
            return False
        psycopg2.connect(url).close()
        return True
    except Exception:
        return False


_PG_SKIP = not _pg_available()
_PG_SKIP_REASON = (
    "Maestro Postgres unreachable (start infra: docker compose -f infra/docker-compose.yml up -d)"
    if _PG_SKIP
    else ""
)


@pytest.mark.integration
@pytest.mark.skipif(_PG_SKIP, reason=_PG_SKIP_REASON)
class TestUnitOfWorkIntegration:
    """Several writes, one transaction, against the real database."""

    def setup_method(self):
        self.name = f"__test_uow_{uuid.uuid4().hex[:8]}"
        self.module_id: int | None = None

    def teardown_method(self):
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM maestro.events WHERE module_id IN "
                "(SELECT id FROM maestro.modules WHERE name = %s)",
                (self.name,),
            )
            cur.execute("DELETE FROM maestro.modules WHERE name = %s", (self.name,))
            conn.commit()
        finally:
            conn.close()

    def _module_row(self) -> dict | None:
        return mdb.get_module_by_name(self.name)

    def test_commit_lands_every_write_in_the_unit(self):
        with dbsession.transaction() as s:
            mod = mdb.create_module(
                name=self.name,
                engine_adapter="fake",
                runnable_ref="u/test/uow",
                composer_name="Bach",
                session=s,
            )
            mdb.append_event(
                module_id=mod["id"], kind="health", summary="one", session=s
            )
            mdb.append_event(
                module_id=mod["id"], kind="health", summary="two", session=s
            )

        row = self._module_row()
        assert row is not None
        # Set, not sequence: rows written in one transaction share a created_at
        # (NOW() is transaction-start time), so the timeline's DESC order over
        # created_at cannot separate them. Something the migration tickets
        # (#132–#134) have to weigh when they fold Apply's writes into one unit.
        assert {e["summary"] for e in mdb.list_events(row["id"])} == {"one", "two"}

    def test_exception_rolls_the_whole_unit_back(self):
        with pytest.raises(RuntimeError):
            with dbsession.transaction() as s:
                mod = mdb.create_module(
                    name=self.name,
                    engine_adapter="fake",
                    runnable_ref="u/test/uow",
                    composer_name="Bach",
                    session=s,
                )
                mdb.append_event(
                    module_id=mod["id"], kind="health", summary="doomed", session=s
                )
                raise RuntimeError("apply blew up half way through")

        assert self._module_row() is None, "the module write must not survive the rollback"

    def test_writes_are_invisible_until_the_scope_exits(self):
        with dbsession.transaction() as s:
            mdb.create_module(
                name=self.name,
                engine_adapter="fake",
                runnable_ref="u/test/uow",
                composer_name="Bach",
                session=s,
            )
            # A *different* connection (the legacy per-call path) must not see
            # the uncommitted row — proof the unit is genuinely one transaction.
            assert self._module_row() is None

        assert self._module_row() is not None

    def test_helpers_still_commit_on_their_own_without_a_session(self):
        mod = mdb.create_module(
            name=self.name,
            engine_adapter="fake",
            runnable_ref="u/test/uow",
            composer_name="Bach",
        )
        row = self._module_row()
        assert row is not None and row["id"] == mod["id"]
