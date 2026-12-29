"""The failure queue against a real Postgres: what a fake queue cannot disagree
with. Rows are created and removed by these tests alone — the database may be a
shared one."""

from __future__ import annotations

import uuid

import pytest

from maestro.db import failure_queue as fq
from maestro.db import transaction

from .conftest import pg_skip_reason

_PG_SKIP_REASON = pg_skip_reason()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_PG_SKIP_REASON), reason=_PG_SKIP_REASON),
]


@pytest.fixture()
def engine():
    """A made-up engine name, so every row this test writes is its own."""
    name = f"test-{uuid.uuid4().hex[:12]}"
    yield name
    with transaction() as s:
        s.execute("DELETE FROM maestro.failure_queue WHERE engine = %s", (name,))


def _enqueue(engine: str, job_id: str = "j1", *, event: dict | None = None, at=None):
    return fq.enqueue_failure(
        engine=engine, module_id=None, runnable_ref="u/test/s", job_id=job_id,
        raw_payload={"event": event or {}}, occurred_at=at,
    )


class TestDeduplication:
    def test_the_same_job_is_stored_once(self, engine):
        assert _enqueue(engine, "j1") is not None
        assert _enqueue(engine, "j1") is None

    @pytest.mark.parametrize("missing", ["", None])
    def test_failures_without_a_job_id_are_all_stored(self, engine, missing):
        """#5: the second one used to be dropped as a duplicate of the first."""
        first, second = _enqueue(engine, missing), _enqueue(engine, missing)

        assert first is not None and second is not None
        assert first["id"] != second["id"]
        assert second["job_id"] is None


def _claim(row_id: int) -> None:
    """Put our own row in flight. `claim_due_failures` would take other rows with
    it, and on a shared database those are somebody's."""
    with transaction() as s:
        s.execute(
            "UPDATE maestro.failure_queue SET status = 'processing' WHERE id = %s", (row_id,)
        )


def _stored(row_id: int) -> dict:
    with transaction() as s:
        return dict(s.execute(
            "SELECT * FROM maestro.failure_queue WHERE id = %s", (row_id,)
        ).fetchone())


class TestAFailedAttempt:
    def _fail(self, row_id: int, *, max_attempts: int = 3) -> dict | None:
        _claim(row_id)
        return fq.record_failed_attempt(row_id, error="boom", max_attempts=max_attempts)

    def _delay(self, row: dict) -> float:
        return (row["next_attempt_at"] - row["updated_at"]).total_seconds()

    def test_it_is_counted_and_due_again_after_a_doubling_delay(self, engine):
        row_id = _enqueue(engine)["id"]

        first, second = self._fail(row_id), self._fail(row_id)

        assert (first["status"], first["attempts"]) == ("failed", 1)
        assert (second["status"], second["attempts"]) == ("failed", 2)
        assert self._delay(first) == pytest.approx(60, abs=1)
        assert self._delay(second) == pytest.approx(120, abs=1)

    def test_the_last_attempt_kills_the_row_and_is_counted(self, engine):
        """#6: the stored count used to stay one behind what operators were told."""
        row_id = _enqueue(engine)["id"]
        self._fail(row_id)
        self._fail(row_id)

        dead = self._fail(row_id)

        assert (dead["status"], dead["attempts"], dead["last_error"]) == ("dead", 3, "boom")
        assert dead == _stored(row_id), "what is reported is what is stored"

    def test_a_row_taken_back_meanwhile_is_left_alone(self, engine):
        row_id = _enqueue(engine)["id"]  # pending: nobody holds it

        assert fq.record_failed_attempt(row_id, error="boom", max_attempts=1) is None

        assert _stored(row_id)["attempts"] == 0


class TestReplay:
    def test_only_a_stuck_row_can_be_replayed(self, engine):
        row_id = _enqueue(engine)["id"]
        with pytest.raises(fq.NotReplayable):
            fq.replay_failure(row_id)  # pending

        _claim(row_id)
        with pytest.raises(fq.NotReplayable):
            fq.replay_failure(row_id)  # processing

        fq.mark_handled(row_id)
        with pytest.raises(fq.NotReplayable):
            fq.replay_failure(row_id)
        assert _stored(row_id)["status"] == "handled"

    def test_a_dead_row_replays_from_zero(self, engine):
        row_id = _enqueue(engine)["id"]
        _claim(row_id)
        fq.record_failed_attempt(row_id, error="boom", max_attempts=1)

        row = fq.replay_failure(row_id)

        assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 0, None)

    def test_replaying_an_unknown_id_is_none(self):
        assert fq.replay_failure(-1) is None


class TestTheCursorIsPerWorkspace:
    def test_one_workspace_never_moves_anothers_cursor(self, engine):
        _enqueue(engine, "a", event={"workspace": "ws-a"}, at="2026-01-01T00:00:00+00:00")
        _enqueue(engine, "b", event={"workspace": "ws-b"}, at="2026-01-09T00:00:00+00:00")

        assert fq.max_stored_occurred_at(engine, workspace="ws-a").startswith("2026-01-01")
        assert fq.max_stored_occurred_at(engine, workspace="ws-b").startswith("2026-01-09")
        assert fq.max_stored_occurred_at(engine, workspace="ws-c") is None

    def test_a_row_stored_before_workspace_was_a_field_still_counts(self, engine):
        _enqueue(
            engine, event={"engine_meta": {"workspace_id": "ws-a"}},
            at="2026-01-01T00:00:00+00:00",
        )

        assert fq.max_stored_occurred_at(engine, workspace="ws-a").startswith("2026-01-01")

    def test_no_workspace_means_the_whole_engine(self, engine):
        _enqueue(engine, "a", event={"workspace": "ws-a"}, at="2026-01-01T00:00:00+00:00")
        _enqueue(engine, "b", event={}, at="2026-01-05T00:00:00+00:00")

        assert fq.max_stored_occurred_at(engine).startswith("2026-01-05")
