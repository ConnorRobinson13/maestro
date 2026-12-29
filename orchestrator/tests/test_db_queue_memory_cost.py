"""The memory, failure-queue and cost helpers on the unit of work (U-134).

The second migrate batch, following the shape #133 set for the first: these
helper bodies stop opening, committing and closing a connection each and run
inside a transaction scope instead, so a caller can compose them — claim a
failure row and append the event it produces as one commit.

What is asserted, in order of importance:

  * **Enrolment.** Handed a session, a helper writes on the caller's connection
    and never commits or closes it; handed nothing it gets a scope of its own
    and commits exactly once.
  * **The invariants that ride along.** Two are load-bearing enough to be
    pinned here rather than trusted to survive a body move:

    `claim_due_failures` carries the deepest SQL in the repo — four CTEs whose
    shape *is* the per-Module serialization guarantee (locking at the base
    scan, ROW_NUMBER over the locked pool, an oversized pool feeding the real
    LIMIT). The live-DB proof of the guarantee itself lives in
    test_host_drainer.py::TestPerModuleClaimIntegration; what is pinned here is
    that the statement still says what that test depends on, without needing a
    database to find out.

    `memory_upsert`'s dedup is a similarity *threshold*, not a wrapper: at or
    above 0.95 the item is dropped, below it the item is stored. Both sides are
    checked against fakes, and again against a real pgvector column.

    The queue's terminal transitions are all guarded on status='processing' and
    report by rowcount whether they moved a row — that guard is what keeps a
    reclaimed or replayed row from being clobbered by the worker that was still
    holding it.

The fakes record statements rather than executing them, so branch coverage is
deterministic and needs no database.
"""

from __future__ import annotations

import datetime
import os
import uuid

import psycopg2
import psycopg2.extras
import pytest

from maestro import db as mdb
from maestro.db import failure_queue as fq
from maestro.db import pool as dbpool
from maestro.db import session as dbsession

from .conftest import params_of as _params
from .conftest import sql_of as _sql
from .conftest import statements_of as _statements

# ============================================================================ #
# Fakes — a pool whose connections record what was executed on them
# ============================================================================ #

#: One canned row wide enough for every helper in this batch: the memory reads
#: want sim/rank/content, the cost reads want the token and cost columns, the
#: queue reads want status/engine/max_ts.
_ROW = {
    "id": 1,
    "module_id": 1,
    "kind": "health",
    "content": "c",
    "sim": None,
    "rank": 0.5,
    "created_at": None,
    "recall_count": 0,
    "last_recalled_at": None,
    "name": "m",
    "module": "m",
    "model": "claude",
    "composer_name": "Bach",
    "calls": 1,
    "input_tokens": 10,
    "output_tokens": 5,
    "cost_usd": 0.25,
    "status": "pending",
    "engine": "windmill",
    "n": 2,
    "max_ts": None,
}


@pytest.fixture()
def pool(recording_pool):
    return recording_pool(_ROW)


# ============================================================================ #
# The batch under migration
# ============================================================================ #
# helper -> (args, kwargs) for one representative call, kept as data so
# enrolment is asserted for every helper in the batch rather than a sample.

_EMBEDDING = [0.1] * 8
_LATER = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

_MIGRATED: dict[object, tuple[tuple, dict]] = {
    # ── memory ──
    mdb.memory_upsert: ((), dict(module_id=1, kind="gotcha", content="c", embedding=_EMBEDDING)),
    mdb.memory_search: ((), dict(module_id=1, embedding=_EMBEDDING)),
    mdb.memory_fts: ((), dict(module_id=1, query="boom")),
    mdb.memory_recent: ((), dict(module_id=1)),
    mdb.memory_touch_recall: ((1, [7]), {}),
    # ── cost / observability ──
    mdb.cost_summary: ((), {}),
    mdb.llm_cost_by_model: ((), {}),
    mdb.events_count_by_kind: ((), {}),
    # ── failure queue ──
    fq.enqueue_failure: (("windmill", 1, "u/x/y", "job-1", {"event": {}}), {}),
    fq.claim_due_failures: ((), {}),
    fq.mark_handled: ((1,), {}),
    fq.reschedule_failure: ((1,), dict(attempts=1, next_attempt_at=_LATER, last_error="boom")),
    fq.mark_dead: ((1,), dict(attempts=5, last_error="boom")),
    fq.reclaim_processing: ((), {}),
    fq.list_dead: ((), {}),
    fq.queue_depth: ((), {}),
    fq.replay_failure: ((1,), {}),
    fq.max_stored_occurred_at: (("windmill",), {}),
}


def _helper_id(helper) -> str:
    return f"{helper.__module__.rsplit('.', 1)[-1]}.{helper.__name__}"


@pytest.mark.parametrize("helper", _MIGRATED, ids=_helper_id)
class TestHelpersRunInTheSharedScope:
    def test_joins_the_callers_unit_of_work(self, pool, helper):
        """Handed a session, a helper writes on the caller's connection and
        leaves commit/close to the scope that opened it."""
        args, kwargs = _MIGRATED[helper]
        with dbsession.transaction() as s:
            helper(*args, session=s, **kwargs)
            conn = s.connection
            assert conn.calls == [], "the enclosing transaction owns commit/close"
            assert _sql(conn), "the helper must run its statements on the session"

        assert len(pool.made) == 1, "a session-bearing helper must not open a connection"
        assert conn.calls[0] == "commit", "one commit, at the end of the unit"

    def test_without_a_session_it_is_its_own_unit(self, pool, helper):
        """The historical one-helper-one-transaction behaviour, unchanged: one
        connection, one commit, returned to the pool."""
        args, kwargs = _MIGRATED[helper]
        helper(*args, **kwargs)

        assert len(pool.made) == 1
        conn = pool.made[0]
        assert conn.calls[0] == "commit"
        assert not conn.closed, "the connection goes back to the pool, not away"


# ============================================================================ #
# memory_upsert — the similarity threshold
# ============================================================================ #


def _upsert(module_id: int = 1, **kwargs) -> bool:
    return mdb.memory_upsert(
        module_id=module_id, kind="gotcha", content="the disk filled up",
        embedding=_EMBEDDING, **kwargs,
    )


class TestMemoryDedupThreshold:
    """0.95 cosine similarity is where a memory stops being new."""

    @pytest.mark.parametrize("sim", [0.95, 0.99, 1.0])
    def test_at_or_above_the_threshold_the_item_is_dropped(self, pool, sim):
        """And nothing is written — dedup must not leave half a row behind."""
        pool.state["row"]["sim"] = sim

        assert _upsert() is False
        assert "INSERT" not in _sql(pool.made[0])

    def test_the_threshold_is_where_it_has_always_been(self):
        assert mdb._DEDUP_SIM == 0.95

    def test_just_below_the_threshold_the_item_is_stored(self, pool):
        pool.state["row"]["sim"] = mdb._DEDUP_SIM - 0.001

        assert _upsert() is True
        assert "INSERT INTO maestro.memory" in _sql(pool.made[0])

    def test_an_empty_module_memory_stores_the_first_item(self, pool):
        """Nothing to compare against — nothing to dedup on."""
        pool.state["rows"] = False

        assert _upsert() is True
        assert "INSERT INTO maestro.memory" in _sql(pool.made[0])

    def test_the_dedup_probe_is_scoped_to_the_module(self, pool):
        """Isolation: a near-duplicate in another Module must not suppress this
        one, so the probe carries the module_id."""
        pool.state["row"]["sim"] = 0.5

        _upsert(module_id=42)

        probe_sql, probe_params = _statements(pool.made[0])[0]
        assert "WHERE module_id = %s" in probe_sql
        assert 42 in probe_params


class TestMemoryTouchRecall:
    def test_an_empty_id_list_never_reaches_the_database(self, pool):
        mdb.memory_touch_recall(1, [])

        assert pool.made == []

    def test_the_update_is_scoped_to_the_module(self, pool):
        mdb.memory_touch_recall(7, [1, 2])

        sql, params = _statements(pool.made[0])[0]
        assert "WHERE module_id = %s" in sql
        assert params == (7, [1, 2])


# ============================================================================ #
# claim_due_failures — the shape of the claim IS the guarantee
# ============================================================================ #


class TestClaimStatementShape:
    """Four CTEs, each one load-bearing."""

    def _claim_sql(self, pool, **kwargs) -> str:
        fq.claim_due_failures(**kwargs)
        return _sql(pool.made[0])

    def test_the_lock_is_taken_at_the_base_scan(self, pool):
        """FOR UPDATE cannot reference a CTE alias in PG16 — the lock has to be
        in `locked`, and SKIP LOCKED is what keeps drainers from blocking."""
        sql = self._claim_sql(pool)

        assert "FOR UPDATE SKIP LOCKED" in sql.split("deduped AS")[0]

    def test_the_cross_cycle_guard_skips_modules_already_in_flight(self, pool):
        sql = self._claim_sql(pool)

        assert "NOT EXISTS" in sql
        assert "inf.status = 'processing'" in sql

    def test_the_intra_batch_guard_keeps_one_row_per_module(self, pool):
        sql = self._claim_sql(pool)

        assert "ROW_NUMBER() OVER" in sql
        assert "PARTITION BY module_id" in sql
        assert "WHERE rn = 1" in sql

    def test_null_module_rows_are_exempt_from_both_guards(self, pool):
        sql = self._claim_sql(pool)

        assert "fq.module_id IS NULL" in sql
        assert "WHEN module_id IS NULL THEN 1" in sql

    def test_only_due_pending_or_failed_rows_are_candidates(self, pool):
        sql = self._claim_sql(pool)

        assert "fq.status IN ('pending', 'failed')" in sql
        assert "fq.next_attempt_at <= NOW()" in sql

    def test_the_locked_pool_is_ten_times_the_limit(self, pool):
        """Dedup discards rows, so the locked pool must be wider than the limit
        or one busy module could starve the batch."""
        fq.claim_due_failures(limit=7)

        assert _params(pool.made[0])[0] == (70, 7)

    def test_the_default_limit_is_unchanged(self, pool):
        fq.claim_due_failures()

        assert _params(pool.made[0])[0] == (100, 10)

    def test_claimed_rows_come_back_flipped_to_processing(self, pool):
        sql = self._claim_sql(pool)

        assert "SET status = 'processing'" in sql
        assert "RETURNING fq.*" in sql

    def test_the_whole_claim_is_one_statement(self, pool):
        """Atomicity: select, dedup and flip cannot be separate round trips or
        two drainers could interleave between them."""
        fq.claim_due_failures()

        assert len(_statements(pool.made[0])) == 1


# ============================================================================ #
# Terminal transitions — guarded on 'processing', reported by rowcount
# ============================================================================ #

_TRANSITIONS = {
    "mark_handled": ((1,), {}, "'handled'"),
    "reschedule_failure": (
        (1,),
        dict(attempts=2, next_attempt_at=_LATER, last_error="boom"),
        "'failed'",
    ),
    "mark_dead": ((1,), dict(attempts=5, last_error="boom"), "'dead'"),
}


@pytest.mark.parametrize("name", sorted(_TRANSITIONS))
class TestQueueTransitionGuards:
    """A row reclaimed by a restart or replayed by an operator must not be
    clobbered by the worker that was still holding it."""

    def test_the_transition_is_guarded_on_processing(self, pool, name):
        args, kwargs, target = _TRANSITIONS[name]

        getattr(fq, name)(*args, **kwargs)

        sql = _sql(pool.made[0])
        assert f"SET status = {target}" in sql
        assert "WHERE id = %s AND status = 'processing'" in sql

    def test_a_moved_row_reports_true(self, pool, name):
        args, kwargs, _ = _TRANSITIONS[name]

        assert getattr(fq, name)(*args, **kwargs) is True

    def test_a_row_that_did_not_move_reports_false(self, pool, name):
        """rowcount 0 — somebody else already transitioned it."""
        args, kwargs, _ = _TRANSITIONS[name]
        pool.state["rowcount"] = 0

        assert getattr(fq, name)(*args, **kwargs) is False


class TestReclaimAndReplay:
    def test_reclaim_returns_the_number_of_rows_freed(self, pool):
        pool.state["rowcount"] = 3

        assert fq.reclaim_processing() == 3

        sql = _sql(pool.made[0])
        assert "SET status = 'pending'" in sql
        assert "WHERE status = 'processing'" in sql

    def test_replay_resets_the_backoff_state(self, pool):
        row = fq.replay_failure(3)

        sql = _sql(pool.made[0])
        assert "status = 'pending'" in sql
        assert "attempts = 0" in sql
        assert "last_error = NULL" in sql
        assert row is not None and row["id"] == 1

    def test_replaying_a_row_that_does_not_exist_returns_none(self, pool):
        pool.state["rows"] = False

        assert fq.replay_failure(999) is None


class TestPollCursor:
    def test_the_cursor_is_the_latest_occurrence_not_the_latest_enqueue(self, pool):
        """MAX(occurred_at), never MAX(created_at) — erring later loses data."""
        pool.state["row"]["max_ts"] = datetime.datetime(2026, 3, 4, 5, 6, 7, tzinfo=datetime.UTC)

        assert fq.max_stored_occurred_at("windmill") == "2026-03-04T05:06:07+00:00"
        assert "MAX(occurred_at)" in _sql(pool.made[0])

    def test_no_stored_occurrence_yields_none(self, pool):
        pool.state["row"]["max_ts"] = None

        assert fq.max_stored_occurred_at("windmill") is None


class TestEnqueue:
    def test_a_duplicate_job_is_dropped_not_raised(self, pool):
        """ON CONFLICT returns no row; the event is already durably stored."""
        pool.state["rows"] = False

        assert fq.enqueue_failure("windmill", 1, "u/x/y", "job-1", {"e": {}}) is None
        assert "ON CONFLICT (engine, job_id) DO NOTHING" in _sql(pool.made[0])

    def test_the_payload_is_adapted_as_jsonb(self, pool):
        fq.enqueue_failure("windmill", 1, "u/x/y", "job-1", {"e": {}})

        assert isinstance(_params(pool.made[0])[0][4], psycopg2.extras.Json)


# ============================================================================ #
# Cost reads — the archived-Module exclusion
# ============================================================================ #


class TestCostReads:
    def test_archived_modules_are_excluded_from_the_summary(self, pool):
        mdb.cost_summary()

        assert "m.archived_at IS NULL" in _sql(pool.made[0])

    def test_archived_modules_are_excluded_from_the_metrics_view(self, pool):
        """/costs and /metrics must agree, so archived spend drops off both."""
        mdb.llm_cost_by_model()

        assert "m.archived_at IS NULL" in _sql(pool.made[0])

    def test_the_since_window_is_applied_in_the_join(self, pool):
        """A Module with zero spend must still appear, so the window cannot move
        into the WHERE clause."""
        mdb.cost_summary(since="2026-01-01T00:00:00Z")

        join = _sql(pool.made[0]).split("WHERE m.archived_at")[0]
        assert "e.created_at >= %s" in join
        assert _params(pool.made[0])[0] == ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")

    def test_the_summary_totals_the_rows(self, pool):
        out = mdb.cost_summary()

        assert out["modules"][0]["cost_usd"] == 0.25
        assert out["total"] == {
            "calls": 1,
            "input_tokens": 10,
            "output_tokens": 5,
            "cost_usd": 0.25,
        }


# ============================================================================ #
# Live-DB integration — composition, and the threshold against pgvector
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
class TestBatchIntegration:
    """Against the real database. Rows are created and removed by these tests
    alone — the dev database is shared."""

    def setup_method(self):
        self.name = f"__test_u134_{uuid.uuid4().hex[:8]}"
        self.engine = f"u134-{uuid.uuid4().hex[:12]}"
        self.module = mdb.create_module(
            name=self.name,
            engine_adapter="fake",
            runnable_ref="u/test/u134",
            composer_name="Bach",
        )

    def teardown_method(self):
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM maestro.failure_queue WHERE engine = %s", (self.engine,))
            cur.execute("DELETE FROM maestro.memory WHERE module_id = %s", (self.module["id"],))
            cur.execute("DELETE FROM maestro.events WHERE module_id = %s", (self.module["id"],))
            cur.execute("DELETE FROM maestro.modules WHERE id = %s", (self.module["id"],))
            conn.commit()
        finally:
            conn.close()

    def _vector(self, tilt: float = 0.0) -> list[float]:
        """A 768-dim embedding; `tilt` rotates it away from the untilted one."""
        vec = [0.05] * 768
        vec[0] = 0.05 + tilt
        return vec

    def _queue_row(self, job_id: str) -> dict | None:
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(
                "SELECT * FROM maestro.failure_queue WHERE engine = %s AND job_id = %s",
                (self.engine, job_id),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def test_a_queue_write_and_its_event_commit_as_one_unit(self):
        with dbsession.transaction() as s:
            fq.enqueue_failure(
                self.engine, self.module["id"], "u/test/u134", "job-ok", {"event": {}}, session=s
            )
            mdb.append_event(
                module_id=self.module["id"], kind="failure", summary="queued", session=s
            )

        assert self._queue_row("job-ok") is not None
        assert [e["summary"] for e in mdb.list_events(self.module["id"])] == ["queued"]

    def test_an_exception_rolls_the_queue_write_back_with_the_event(self):
        with pytest.raises(RuntimeError):
            with dbsession.transaction() as s:
                fq.enqueue_failure(
                    self.engine,
                    self.module["id"],
                    "u/test/u134",
                    "job-doomed",
                    {"event": {}},
                    session=s,
                )
                mdb.append_event(
                    module_id=self.module["id"], kind="failure", summary="doomed", session=s
                )
                raise RuntimeError("routing blew up after the enqueue")

        assert self._queue_row("job-doomed") is None, "the queue row must not survive"
        assert mdb.list_events(self.module["id"]) == []

    def test_the_queue_lifecycle_is_unchanged_without_a_session(self):
        """Enqueue → claim → reschedule → replay, each its own transaction, the
        way the drainer actually calls them."""
        row = fq.enqueue_failure(
            self.engine, self.module["id"], "u/test/u134", "job-life", {"event": {}}
        )
        assert row is not None

        assert (
            fq.enqueue_failure(
                self.engine, self.module["id"], "u/test/u134", "job-life", {"event": {}}
            )
            is None
        ), "the (engine, job_id) dedup still collapses a re-delivery"

        claimed = [r for r in fq.claim_due_failures(limit=50) if r["id"] == row["id"]]
        assert claimed and claimed[0]["status"] == "processing"

        assert fq.reschedule_failure(
            row["id"],
            attempts=1,
            next_attempt_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=30),
            last_error="boom",
        )
        assert not fq.mark_handled(row["id"]), "no longer 'processing' — must not clobber"

        stored = self._queue_row("job-life")
        assert stored is not None
        assert stored["status"] == "failed" and stored["attempts"] == 1

        replayed = fq.replay_failure(row["id"])
        assert replayed is not None
        assert replayed["status"] == "pending" and replayed["attempts"] == 0

    def test_the_dedup_threshold_holds_against_pgvector(self):
        """The invariant, measured by the database's own cosine distance."""
        assert mdb.memory_upsert(
            module_id=self.module["id"],
            kind="gotcha",
            content="the disk filled up",
            embedding=self._vector(),
        )

        assert not mdb.memory_upsert(
            module_id=self.module["id"],
            kind="gotcha",
            content="the disk filled up again",
            embedding=self._vector(),
        ), "an identical embedding is a duplicate"

        assert mdb.memory_upsert(
            module_id=self.module["id"],
            kind="gotcha",
            content="the token expired",
            embedding=self._vector(tilt=5.0),
        ), "a genuinely different embedding must still be stored"

        assert len(mdb.memory_recent(module_id=self.module["id"])) == 2

    def test_a_rolled_back_memory_write_leaves_nothing_to_dedup_against(self):
        with pytest.raises(RuntimeError):
            with dbsession.transaction() as s:
                mdb.memory_upsert(
                    module_id=self.module["id"],
                    kind="gotcha",
                    content="never happened",
                    embedding=self._vector(),
                    session=s,
                )
                raise RuntimeError("the verb failed after writing memory")

        assert mdb.memory_recent(module_id=self.module["id"]) == []
        assert mdb.memory_upsert(
            module_id=self.module["id"],
            kind="gotcha",
            content="never happened",
            embedding=self._vector(),
        ), "the rolled-back item must not shadow the retry"
