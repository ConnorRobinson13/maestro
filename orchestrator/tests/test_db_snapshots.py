"""The snapshot / apply-recovery helpers on the unit of work (U-135).

The last migrate batch, and with it the contract half of the expand–contract
sequence: `snapshot_before_apply`, `get_apply_event` and
`fetch_snapshot_for_rollback` were the final three helpers still opening,
committing and closing a connection of their own. They now run inside a
transaction scope like every other helper, and the connect-per-call plumbing
that carried them is deleted.

What is asserted, in order of importance:

  * **The form is gone.** No helper can open its own connection, because the
    handle that let it is no longer there to import.
  * **Enrolment.** Handed a session, a helper writes on the caller's connection
    and never commits or closes it; handed nothing it gets a scope of its own
    and commits exactly once.
  * **The invariants that ride along.** Two are load-bearing:

    `fetch_snapshot_for_rollback` orders ASC. A forced rollback inserts a
    SECOND snapshot under the same proposal_id — of the drifted live state, for
    its own reversibility — so DESC would restore the drift instead of the
    pre-Apply source.

    `get_apply_event` is the U-04 recovery read: the newest kind='apply' event
    for a proposal that actually carries a `new_version`. Dropping either
    predicate would hand the rollback path a version that was never applied.

The fakes record statements rather than executing them (see conftest.py), so
branch coverage is deterministic and needs no database.
"""

from __future__ import annotations

import uuid

import psycopg2.extras
import pytest

from maestro import db as mdb
from maestro.db import session as dbsession

from .conftest import params_of as _params
from .conftest import pg_skip_reason
from .conftest import sql_of as _sql

#: Wide enough for every helper here: the snapshot insert reads an id back, the
#: event read wants its payload columns.
_ROW = {"id": 1, "module_id": 1, "proposal_id": 1, "source": "print(1)", "payload": {}}


@pytest.fixture()
def pool(recording_pool):
    return recording_pool(_ROW)


# ============================================================================ #
# The batch under migration
# ============================================================================ #
# helper -> (args, kwargs) for one representative call, kept as data so
# enrolment is asserted for every helper in the batch rather than a sample.

_MIGRATED: dict[str, tuple[tuple, dict]] = {
    "snapshot_before_apply": (
        (),
        dict(
            module_id=1,
            proposal_id=2,
            source="print('before')",
            engine_adapter="windmill",
            runnable_ref="u/x/y",
        ),
    ),
    "get_apply_event": ((1, 2), {}),
    "fetch_snapshot_for_rollback": ((2,), {}),
}


# ============================================================================ #
# 1. The connect-per-call form is gone
# ============================================================================ #


class TestTheFormIsDeleted:
    """The contract half: there is one way to reach Postgres."""

    def test_the_compatibility_handle_no_longer_exists(self):
        assert not hasattr(mdb, "_conn"), (
            "maestro.db._conn is the connect-per-call handle — deleting the form "
            "means deleting the way to ask for one"
        )
        assert not hasattr(dbsession, "connection")
        assert [n for n in vars(dbsession) if n.endswith("Handle")] == []

    def test_the_whole_batch_shares_one_connection(self, pool):
        """Three helpers, one scope, one connection — the point of the seam."""
        with dbsession.transaction() as s:
            for name, (args, kwargs) in _MIGRATED.items():
                getattr(mdb, name)(*args, session=s, **kwargs)

        assert len(pool.made) == 1
        assert pool.made[0].calls == ["commit", "rollback"], (
            "one commit for the unit, then the pool's reset on release"
        )


# ============================================================================ #
# 2. Enrolment
# ============================================================================ #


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
# 3. The invariants that ride along
# ============================================================================ #


class TestRollbackTargetSelection:
    """Which snapshot a rollback restores is the whole of its correctness."""

    def test_the_earliest_snapshot_is_the_restore_target(self, pool):
        mdb.fetch_snapshot_for_rollback(7)
        sql = _sql(pool.made[0])
        assert "ORDER BY created_at ASC, id ASC" in sql, (
            "a forced rollback writes a second, NEWER snapshot of the drifted "
            "state — DESC would restore that instead of the pre-Apply source"
        )
        assert "LIMIT 1" in sql
        assert _params(pool.made[0])[0] == (7,)


class TestApplyEventRecovery:
    """The U-04 read that recovers an applied version from the timeline."""

    def test_only_apply_events_carrying_a_version_qualify(self, pool):
        mdb.get_apply_event(3, 9)
        sql = _sql(pool.made[0])
        assert "kind = 'apply'" in sql
        assert "payload ? 'new_version'" in sql, (
            "an apply event without a produced version cannot answer the question"
        )
        assert "ORDER BY created_at DESC" in sql and "LIMIT 1" in sql
        assert _params(pool.made[0])[0] == (3, 9)


class TestSnapshotColumns:
    def test_the_schema_column_is_json_adapted(self, pool):
        mdb.snapshot_before_apply(
            module_id=1, proposal_id=2, source="s", engine_adapter="windmill",
            runnable_ref="u/x/y", schema={"properties": {}},
        )
        assert isinstance(_params(pool.made[0])[0][6], psycopg2.extras.Json)

    def test_an_absent_schema_stays_sql_null(self, pool):
        mdb.snapshot_before_apply(
            module_id=1, proposal_id=2, source="s", engine_adapter="windmill",
            runnable_ref="u/x/y",
        )
        assert _params(pool.made[0])[0][6] is None


# ============================================================================ #
# Live-DB integration — the Apply record lands, or none of it does
# ============================================================================ #


_PG_SKIP_REASON = pg_skip_reason()


@pytest.mark.integration
@pytest.mark.skipif(bool(_PG_SKIP_REASON), reason=_PG_SKIP_REASON)
class TestSnapshotIntegration:
    """Against the real tables. Rows are created and removed by this test alone
    — the dev database is shared."""

    def setup_method(self):
        self.name = f"__test_u135_{uuid.uuid4().hex[:8]}"
        self.module = mdb.create_module(
            name=self.name,
            engine_adapter="fake",
            runnable_ref="u/test/u135",
            composer_name="Bach",
        )

    def teardown_method(self):
        with dbsession.transaction() as s:
            mid = self.module["id"]
            s.execute("DELETE FROM maestro.snapshots WHERE module_id = %s", (mid,))
            s.execute("DELETE FROM maestro.events WHERE module_id = %s", (mid,))
            s.execute("DELETE FROM maestro.proposals WHERE module_id = %s", (mid,))
            s.execute("DELETE FROM maestro.modules WHERE id = %s", (mid,))

    def _proposal(self) -> int:
        return mdb.insert_proposal(
            module_id=self.module["id"], diff="d", rationale="r", confidence=0.5
        )["id"]

    def test_rollback_restores_the_pre_apply_snapshot_not_the_drifted_one(self):
        pid = self._proposal()
        mdb.snapshot_before_apply(
            module_id=self.module["id"], proposal_id=pid, source="the original",
            engine_adapter="fake", runnable_ref="u/test/u135", version="v1",
        )
        # A forced rollback captures the drifted live state under the same id.
        mdb.snapshot_before_apply(
            module_id=self.module["id"], proposal_id=pid, source="the drift",
            engine_adapter="fake", runnable_ref="u/test/u135", version="v9",
        )

        row = mdb.fetch_snapshot_for_rollback(pid)
        assert row is not None and row["source"] == "the original"

    def test_get_apply_event_recovers_the_produced_version(self):
        pid = self._proposal()
        mdb.append_event(
            module_id=self.module["id"], kind="apply", summary="no version",
            payload={"proposal_id": pid},
        )
        mdb.append_event(
            module_id=self.module["id"], kind="apply", summary="landed",
            payload={"proposal_id": pid, "new_version": "v42"},
        )

        row = mdb.get_apply_event(self.module["id"], pid)
        assert row is not None and row["payload"]["new_version"] == "v42"

    def test_no_such_event_is_none_rather_than_an_error(self):
        assert mdb.get_apply_event(self.module["id"], self._proposal()) is None

    def test_the_apply_record_commits_as_one_unit(self):
        """A snapshot, a status stamp and the event that records them either all
        land or none do — the reason the seam exists."""
        pid = self._proposal()
        with pytest.raises(RuntimeError):
            with dbsession.transaction() as s:
                mdb.snapshot_before_apply(
                    module_id=self.module["id"], proposal_id=pid, source="doomed",
                    engine_adapter="fake", runnable_ref="u/test/u135", session=s,
                )
                mdb.update_proposal_status(pid, "applied", applied_version="v7", session=s)
                mdb.append_event(
                    module_id=self.module["id"], kind="apply", summary="doomed",
                    payload={"proposal_id": pid, "new_version": "v7"}, session=s,
                )
                raise RuntimeError("engine write blew up")

        assert mdb.fetch_snapshot_for_rollback(pid) is None
        assert mdb.get_apply_event(self.module["id"], pid) is None
        proposal = mdb.get_proposal(pid)
        assert proposal is not None and proposal["status"] == "pending"
