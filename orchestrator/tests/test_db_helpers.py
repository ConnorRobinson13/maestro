"""The module / event / proposal / global-context helpers on the unit of work (U-133).

`transaction()` and `Session` arrived with #131; this file covers the migrate
half for the first batch of helpers — their bodies now run inside a transaction
scope rather than opening, committing and closing a connection each.

Three things are asserted, in this order of importance:

  * **Enrolment.** A helper handed a session writes on the caller's connection
    and never commits or closes it; a helper handed nothing gets a scope of its
    own and commits exactly once. That is the behaviour the migration is for.
  * **The invariants that ride along.** `update_proposal_status` picks one of
    four timestamp branches, `update_module` is guarded by a column allowlist,
    and `list_events` hides LLM-telemetry rows. Moving a body is exactly the
    kind of change that quietly loses one of those, so each is pinned here —
    the SQL-level tests against fakes for the branch shape, and a live-DB
    integration test for what actually lands in the columns.

The fakes record statements rather than executing them, so the branch coverage
is deterministic and needs no database. They live in conftest.py — three files
drive the data layer this way.
"""

from __future__ import annotations

import os
import pathlib
import uuid
from typing import Any

import psycopg2
import psycopg2.extras
import pytest

from maestro import db as mdb
from maestro.db import pool as dbpool
from maestro.db import session as dbsession

from .conftest import params_of as _params
from .conftest import sql_of as _sql

# ============================================================================ #
# Fakes — a pool whose connections record what was executed on them
# ============================================================================ #

#: Every column any migrated helper reads off a row, so one canned row serves
#: all of them (`get_global_context` wants content, the memory-shaped reads
#: want sim, everything else wants an id).
_ROW = {"id": 1, "name": "m", "content": "ctx", "sim": None}


@pytest.fixture()
def pool(recording_pool):
    return recording_pool(_ROW)


# ============================================================================ #
# The batch under migration
# ============================================================================ #
# name -> (args, kwargs) that make one representative call. Kept as data so
# enrolment is asserted for every helper in the batch rather than a sample.

_MIGRATED: dict[str, tuple[tuple, dict]] = {
    "create_module": (
        (),
        dict(name="m", engine_adapter="windmill", runnable_ref="u/x/y", composer_name="Bach"),
    ),
    "list_modules": ((), {}),
    "list_archived_modules": ((), {}),
    "set_module_archived": ((1, True), {}),
    "get_module": ((1,), {}),
    "get_module_by_name": (("m",), {}),
    "update_module": ((1,), {"apply_zone": "green"}),
    "update_agent_state": ((1, {"k": "v"}), {}),
    "append_event": ((), dict(module_id=1, kind="health", summary="s")),
    "list_events": ((1,), {}),
    "insert_proposal": ((), dict(module_id=1, diff="d", rationale="r", confidence=0.5)),
    "list_proposals": ((1,), {}),
    "get_proposal": ((1,), {}),
    "update_proposal_status": ((1, "approved"), {}),
    "get_global_context": ((), {}),
    "set_global_context": (("ctx",), {}),
}


@pytest.mark.parametrize("name", sorted(_MIGRATED))
class TestHelpersRunInTheSharedScope:
    def test_joins_the_callers_unit_of_work(self, pool, name):
        """Handed a session, a helper writes on the caller's connection and
        leaves commit/close to the scope that opened it."""
        args, kwargs = _MIGRATED[name]
        with dbsession.transaction() as s:
            getattr(mdb, name)(*args, session=s, **kwargs)
            conn = s.connection
            assert conn.calls == [], "the enclosing transaction owns commit/close"
            assert _sql(conn), "the helper must run its statements on the session"

        assert len(pool.made) == 1, "a session-bearing helper must not open a connection"
        assert conn.calls[0] == "commit", "one commit, at the end of the unit"

    def test_without_a_session_it_is_its_own_unit(self, pool, name):
        """The historical one-helper-one-transaction behaviour, unchanged: one
        connection, one commit, returned to the pool."""
        args, kwargs = _MIGRATED[name]
        getattr(mdb, name)(*args, **kwargs)

        assert len(pool.made) == 1
        conn = pool.made[0]
        assert conn.calls[0] == "commit"
        assert not conn.closed, "the connection goes back to the pool, not away"


# ============================================================================ #
# The proposal status transition — four branches, four timestamp outcomes
# ============================================================================ #


class TestProposalStatusBranches:
    """Which column a transition stamps is a real invariant, not a wrapper."""

    def _stmt(self, pool, *args, **kwargs) -> tuple[str, dict]:
        mdb.update_proposal_status(*args, **kwargs)
        conn = pool.made[0]
        return _sql(conn), _params(conn)[0]

    @pytest.mark.parametrize("status", ["approved", "rejected"])
    def test_review_stamps_reviewed_at(self, pool, status):
        sql, params = self._stmt(pool, 7, status)
        assert "reviewed_at = NOW()" in sql
        assert "applied_at" not in sql
        assert (params["status"], params["id"]) == (status, 7)

    def test_applied_with_a_version_stamps_both_in_one_update(self, pool):
        sql, params = self._stmt(pool, 7, "applied", applied_version="v9")
        assert "applied_at = NOW()" in sql
        assert "applied_version = COALESCE(%(version)s, applied_version)" in sql
        assert (params["version"], params["id"]) == ("v9", 7)

    def test_applied_without_a_version_leaves_the_column_untouched(self, pool):
        sql, params = self._stmt(pool, 7, "applied")
        assert "applied_at = NOW()" in sql
        assert "COALESCE(%(version)s, applied_version)" in sql
        assert params["version"] is None

    def test_reopen_clears_the_review_stamp(self, pool):
        sql, params = self._stmt(pool, 7, "pending")
        assert "reviewed_at = NULL" in sql
        assert "NOW()" not in sql
        assert (params["status"], params["id"]) == ("pending", 7)

    @pytest.mark.parametrize("status", ["rolled_back", "blocked", "failed", "conflict"])
    def test_other_statuses_stamp_nothing(self, pool, status):
        # A rollback, or an Apply that did not land. This branch writes the
        # status and nothing else.
        sql, params = self._stmt(pool, 7, status)
        assert "reviewed_at" not in sql
        assert "applied_at" not in sql
        assert (params["status"], params["id"]) == (status, 7)

    def test_applied_version_is_ignored_outside_the_applied_branch(self, pool):
        sql, _ = self._stmt(pool, 7, "approved", applied_version="v9")
        assert "applied_version" not in sql


# ============================================================================ #
# The module-update allowlist
# ============================================================================ #


class TestModuleUpdateAllowlist:
    """A caller must never be able to update an arbitrary column."""

    @pytest.mark.parametrize(
        "field", ["name", "engine_adapter", "runnable_ref", "agent_state", "archived_at"]
    )
    def test_columns_outside_the_allowlist_are_rejected(self, pool, field):
        fields: dict[str, Any] = {field: "x"}
        with pytest.raises(ValueError, match="non-updatable"):
            mdb.update_module(1, **fields)
        assert pool.made == [], "a rejected update must not reach the database"

    def test_no_fields_is_rejected(self, pool):
        with pytest.raises(ValueError, match="no fields"):
            mdb.update_module(1)
        assert pool.made == []

    @pytest.mark.parametrize("field", ["composer_name", "compute_config", "apply_zone"])
    def test_not_null_columns_reject_an_explicit_null(self, pool, field):
        fields: dict[str, Any] = {field: None}
        with pytest.raises(ValueError, match="cannot be null"):
            mdb.update_module(1, **fields)
        assert pool.made == []

    def test_allowlisted_columns_are_set(self, pool):
        mdb.update_module(1, apply_zone="red", secret_handle="s")
        sql, params = _sql(pool.made[0]), _params(pool.made[0])[0]
        assert "apply_zone = %s" in sql and "secret_handle = %s" in sql
        assert list(params) == ["red", "s", 1]

    def test_jsonb_columns_are_adapted(self, pool):
        mdb.update_module(1, compute_config={"tier": "local"})
        params = _params(pool.made[0])[0]
        assert isinstance(params[0], psycopg2.extras.Json)

    def test_nullable_columns_may_be_cleared(self, pool):
        mdb.update_module(1, secret_handle=None, engine_workspace=None)
        assert list(_params(pool.made[0])[0]) == [None, None, 1]


# ============================================================================ #
# The event listing's telemetry filter
# ============================================================================ #


class TestEventTelemetryFilter:
    """LLM-cost rows are spend bookkeeping, not operator-timeline material."""

    def test_telemetry_is_excluded_by_default(self, pool):
        mdb.list_events(1)
        assert "llm_call" in _sql(pool.made[0])

    def test_telemetry_is_excluded_with_a_kind_filter_too(self, pool):
        mdb.list_events(1, "diagnosis")
        assert "llm_call" in _sql(pool.made[0])

    def test_include_telemetry_drops_the_filter(self, pool):
        mdb.list_events(1, include_telemetry=True)
        assert "llm_call" not in _sql(pool.made[0])


# ============================================================================ #
# Live-DB integration — what actually lands in the columns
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
class TestProposalStatusIntegration:
    """The four branches against the real table, where NOW() and NULL mean
    something. Rows are created and removed by this test alone — the dev
    database is shared."""

    def setup_method(self):
        self.name = f"__test_u133_{uuid.uuid4().hex[:8]}"
        self.module = mdb.create_module(
            name=self.name,
            engine_adapter="fake",
            runnable_ref="u/test/u133",
            composer_name="Bach",
        )

    def teardown_method(self):
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM maestro.proposals WHERE module_id = %s", (self.module["id"],)
            )
            cur.execute("DELETE FROM maestro.events WHERE module_id = %s", (self.module["id"],))
            cur.execute("DELETE FROM maestro.modules WHERE id = %s", (self.module["id"],))
            conn.commit()
        finally:
            conn.close()

    def _proposal(self) -> int:
        return mdb.insert_proposal(
            module_id=self.module["id"], diff="d", rationale="r", confidence=0.5
        )["id"]

    def _row(self, proposal_id: int) -> dict:
        row = mdb.get_proposal(proposal_id)
        assert row is not None
        return row

    def test_approve_then_reopen_then_reject(self):
        pid = self._proposal()

        mdb.update_proposal_status(pid, "approved")
        row = self._row(pid)
        assert row["status"] == "approved" and row["reviewed_at"] is not None

        mdb.update_proposal_status(pid, "pending")
        row = self._row(pid)
        assert row["status"] == "pending"
        assert row["reviewed_at"] is None, "a reopened proposal must not claim a review"

        mdb.update_proposal_status(pid, "rejected")
        row = self._row(pid)
        assert row["status"] == "rejected" and row["reviewed_at"] is not None

    def test_applied_stamps_the_version_in_the_same_update(self):
        pid = self._proposal()

        mdb.update_proposal_status(pid, "applied", applied_version="v42")

        row = self._row(pid)
        assert row["status"] == "applied"
        assert row["applied_at"] is not None
        assert row["applied_version"] == "v42"

    def test_applied_without_a_version_leaves_it_null(self):
        pid = self._proposal()

        mdb.update_proposal_status(pid, "applied")

        row = self._row(pid)
        assert row["applied_at"] is not None and row["applied_version"] is None

    def test_a_status_with_no_stamp_touches_no_timestamp(self):
        pid = self._proposal()

        mdb.update_proposal_status(pid, "rolled_back")

        row = self._row(pid)
        assert row["status"] == "rolled_back"
        assert row["reviewed_at"] is None and row["applied_at"] is None

    def test_the_batch_composes_into_one_unit_of_work(self):
        """The point of the migration: a proposal, its status and its event
        commit together or not at all."""
        with pytest.raises(RuntimeError):
            with dbsession.transaction() as s:
                p = mdb.insert_proposal(
                    module_id=self.module["id"],
                    diff="d",
                    rationale="r",
                    confidence=0.5,
                    session=s,
                )
                mdb.update_proposal_status(p["id"], "approved", session=s)
                mdb.append_event(
                    module_id=self.module["id"], kind="apply", summary="doomed", session=s
                )
                raise RuntimeError("engine write blew up")

        assert mdb.list_proposals(self.module["id"]) == []
        assert mdb.list_events(self.module["id"]) == []


# ============================================================================ #
# The impact verdict tag (#166, migration 013)
# ============================================================================ #

_MIGRATION_013 = (
    pathlib.Path(__file__).resolve().parents[2]
    / "infra" / "postgres" / "migrations" / "013_proposal_impact_verdict.sql"
)


def _shipped_backfill_sql() -> str:
    """Migration 013's backfill UPDATE, exactly as it ships.

    Lifted from the file rather than restated here so the test cannot drift
    away from what a real database was actually migrated with.
    """
    sql = _MIGRATION_013.read_text(encoding="utf-8")
    assert sql.count("UPDATE maestro.proposals") == 1, (
        "the extraction below assumes one UPDATE — 013 now has more, so this "
        "test is no longer running the whole backfill"
    )
    start = sql.index("UPDATE maestro.proposals")
    return sql[start:sql.index(";", start) + 1]


@pytest.mark.integration
@pytest.mark.skipif(_PG_SKIP, reason=_PG_SKIP_REASON)
class TestImpactVerdictColumn:
    """`proposals.impact_verdict` is what the read surface calls a red
    proposal "unassessable" on. Two things must hold against the real table:
    the column round-trips what the classifier decided, and it refuses
    anything that is not one of the two verdicts."""

    def setup_method(self):
        self.name = f"__test_u166_{uuid.uuid4().hex[:8]}"
        self.module = mdb.create_module(
            name=self.name,
            engine_adapter="fake",
            runnable_ref="u/test/u166",
            composer_name="Bach",
        )

    def teardown_method(self):
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM maestro.proposals WHERE module_id = %s", (self.module["id"],)
            )
            cur.execute("DELETE FROM maestro.modules WHERE id = %s", (self.module["id"],))
            conn.commit()
        finally:
            conn.close()

    def _insert(self, **kw) -> dict:
        return mdb.insert_proposal(
            module_id=self.module["id"], diff="d", rationale="r", confidence=0.5, **kw
        )

    def test_the_verdict_round_trips(self):
        row = self._insert(
            impact="red",
            impact_reasons=["empty or unparseable diff — change cannot be assessed"],
            impact_verdict="unassessable",
        )
        assert row["impact_verdict"] == "unassessable"
        assert mdb.get_proposal(row["id"])["impact_verdict"] == "unassessable"

    def test_an_omitted_verdict_is_null(self):
        """A caller that does not classify records no tag rather than a
        guessed one — `is_unassessable` reads NULL as "not unassessable"."""
        assert self._insert()["impact_verdict"] is None

    def test_the_column_refuses_an_unknown_verdict(self):
        """The tag is a closed vocabulary; a typo must fail loudly here rather
        than silently un-flag a row at read time."""
        with pytest.raises(psycopg2.errors.CheckViolation):
            self._insert(impact="red", impact_verdict="unassessible")


@pytest.mark.integration
@pytest.mark.skipif(_PG_SKIP, reason=_PG_SKIP_REASON)
class TestImpactVerdictBackfill:
    """Migration 013 had to carry history across, not just start tagging new
    rows: the whole point of #166 is that no proposal quietly changes what it
    means."""

    # Frozen copies of the #144 wording, as the backfill saw it. Deliberately
    # NOT imported from impact.py: this test must still describe the rows that
    # exist if that copy is ever reworded.
    _PROSE = [
        "no source to diff against — change cannot be assessed",
        "empty or unparseable diff — change cannot be assessed",
    ]

    # Every assertion over live rows is scoped to rows that predate the
    # migration — the ones the backfill was responsible for. A row written
    # AFTER it is some other process's business (on this shared dev database,
    # a session still running pre-013 code writes a NULL tag quite legitimately),
    # and folding those in would make this test a race rather than an invariant.
    _BACKFILLED = (
        "created_at < (SELECT applied_at FROM maestro.schema_migrations "
        "WHERE version = '013')"
    )

    def _count(self, where: str, params: tuple = ()) -> int:
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute(
                f"SELECT count(*) FROM maestro.proposals "
                f"WHERE {self._BACKFILLED} AND ({where})",
                params,
            )
            return cur.fetchone()[0]
        finally:
            conn.close()

    def test_every_historically_unassessable_row_carries_the_tag(self):
        """Any row the old string-matching reader would have flagged must be
        tagged, or the migration silently reclassified history as risky."""
        assert self._count(
            "impact_reasons ?| %s AND impact_verdict IS DISTINCT FROM 'unassessable'",
            (self._PROSE,),
        ) == 0

    def test_every_classified_row_got_a_verdict(self):
        """A row with an impact was assessed by definition — leaving its tag
        NULL would make the two kinds of red indistinguishable again."""
        assert self._count("impact IS NOT NULL AND impact_verdict IS NULL") == 0

    def test_the_shipped_backfill_tags_a_pre_013_row(self):
        """The invariants above only prove this database is consistent; on a
        fresh one they are vacuously true. So run the migration's OWN backfill
        statement over rows shaped the way pre-013 rows were, and check what it
        decides. Everything happens inside a transaction that is rolled back —
        the dev database is shared, and this writes nothing that outlives it.
        """
        backfill = _shipped_backfill_sql()
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO maestro.modules
                  (name, engine_adapter, runnable_ref, composer_name)
                VALUES (%s, 'fake', 'u/test/u166-backfill', 'Bach') RETURNING id
                """,
                (f"__test_u166_backfill_{uuid.uuid4().hex[:8]}",),
            )
            module_id = cur.fetchone()[0]
            wanted = {}
            for reasons, expected in (
                ([self._PROSE[0]], "unassessable"),
                ([self._PROSE[1]], "unassessable"),
                (["touches secrets/credentials/permissions/infra"], "assessed"),
                (None, "assessed"),          # classified, but no reasons recorded
                # Not an array. #144's reader normalised these to [] and
                # returned False, so the backfill must too — `?|` alone would
                # match the bare string and the object's key.
                (self._PROSE[0], "assessed"),
                ({self._PROSE[1]: 1}, "assessed"),
            ):
                cur.execute(
                    """
                    INSERT INTO maestro.proposals
                      (module_id, diff, rationale, confidence, impact, impact_reasons)
                    VALUES (%s, 'd', 'r', 0.5, 'red', %s) RETURNING id
                    """,
                    (module_id, psycopg2.extras.Json(reasons) if reasons else None),
                )
                wanted[cur.fetchone()[0]] = expected
            # A pre-007 row: never classified at all, so it gets no verdict.
            cur.execute(
                """
                INSERT INTO maestro.proposals (module_id, diff, rationale, confidence)
                VALUES (%s, 'd', 'r', 0.5) RETURNING id
                """,
                (module_id,),
            )
            wanted[cur.fetchone()[0]] = None

            cur.execute(backfill)

            cur.execute(
                "SELECT id, impact_verdict FROM maestro.proposals WHERE id = ANY(%s)",
                (list(wanted),),
            )
            assert dict(cur.fetchall()) == wanted
        finally:
            conn.rollback()
            conn.close()
