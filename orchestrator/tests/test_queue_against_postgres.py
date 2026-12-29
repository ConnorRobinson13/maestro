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
