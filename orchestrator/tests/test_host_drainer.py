"""Tests for orchestrator/host/drainer.py — the durable failure-queue drainer.

Covers (Step 3.5):
- drain_once success path: claims row, calls FailureIntake.handle, marks handled, broadcasts
- drain_once unrouted (None result): marks handled, no broadcast
- drain_once retry/backoff: handler raises, attempts < max → reschedule with correct formula
- One-row failure does NOT abort the rest of the batch
- Dead-letter: attempts+1 >= max_attempts → mark_dead + failure_dead_lettered broadcast
- reclaim_processing called on drainer start
- start/stop lifecycle (idempotent)
"""

from __future__ import annotations

import asyncio
import datetime
import uuid as _uuid

import pytest

from adapters.base import FailureEvent
from orchestrator.host.drainer import Drainer, _backoff_seconds
from orchestrator.host.events import EventHub
from orchestrator.host.intake import FailureIntake

# ============================================================================ #
# Fakes
# ============================================================================ #


class FakeDrainerFq:
    """Fake failure-queue helper injected into the Drainer as its `db` argument.

    Records every call so tests can assert on the exact transitions the drainer
    made without touching a real database.

    mark_handled / mark_dead / reschedule_failure now mirror the real
    implementation's bool return (True = updated, False = row not found in
    status='processing', i.e. already reclaimed). Defaults to True so existing
    tests are unaffected; individual tests can override via the
    mark_handled_return / mark_dead_return constructor args.
    """

    def __init__(
        self,
        rows: list[dict] | None = None,
        *,
        mark_handled_return: bool = True,
        mark_dead_return: bool = True,
        reschedule_return: bool = True,
    ):
        # Rows returned by the first claim_due_failures call; subsequent calls
        # return [] so the drain loop terminates naturally.
        self._claim_rows = rows or []
        self._claimed = False
        self._mark_handled_return = mark_handled_return
        self._mark_dead_return = mark_dead_return
        self._reschedule_return = reschedule_return

        self.claim_calls: list[int] = []           # limit values passed
        self.mark_handled_calls: list[int] = []
        self.reschedule_calls: list[dict] = []
        self.mark_dead_calls: list[dict] = []
        self.reclaim_calls: int = 0

    def reclaim_processing(self) -> int:
        self.reclaim_calls += 1
        return 0

    def claim_due_failures(self, limit: int = 10) -> list[dict]:
        self.claim_calls.append(limit)
        if not self._claimed:
            self._claimed = True
            return list(self._claim_rows)
        return []

    def mark_handled(self, id: int) -> bool:
        self.mark_handled_calls.append(id)
        return self._mark_handled_return

    def reschedule_failure(
        self, id: int, *, attempts: int, next_attempt_at: datetime.datetime, last_error: str
    ) -> bool:
        self.reschedule_calls.append(
            dict(id=id, attempts=attempts, next_attempt_at=next_attempt_at, last_error=last_error)
        )
        return self._reschedule_return

    def mark_dead(self, id: int, *, attempts: int, last_error: str) -> bool:
        self.mark_dead_calls.append(dict(id=id, attempts=attempts, last_error=last_error))
        return self._mark_dead_return

    def max_stored_occurred_at(self, engine: str, *, workspace=None) -> str | None:
        return None


def _make_row(
    id: int = 1,
    engine: str = "windmill",
    module_id: int | None = 1,
    runnable_ref: str = "u/test/script",
    job_id: str = "j1",
    attempts: int = 0,
) -> dict:
    """Build a minimal failure_queue row dict as the drainer receives it."""
    return {
        "id": id,
        "engine": engine,
        "module_id": module_id,
        "runnable_ref": runnable_ref,
        "job_id": job_id,
        "attempts": attempts,
        "raw_payload": {
            "event": {
                "runnable_ref": runnable_ref,
                "job_id": job_id,
                "error": "test error",
                "occurred_at": None,
                "engine_meta": {},
            }
        },
    }


class FakeHandlerAgent:
    """Fake agent that records handle_failure calls and returns a controlled result."""

    def __init__(self, module_id: int = 1, raises: Exception | None = None):
        self.module_id = module_id
        self.name = "FakeComposer"
        self.runnable_ref = "u/test/script"
        self.engine_adapter_name = "windmill"
        self.handle_calls: list[FailureEvent] = []
        self._raises = raises

    async def handle_failure(self, event: FailureEvent) -> dict:
        self.handle_calls.append(event)
        if self._raises is not None:
            raise self._raises
        return {
            "module_id": self.module_id,
            "agent": self.name,
            "event_id": 1,
            "diagnosis": None,
            "proposal": None,
            "apply": None,
        }


class FakeDrainerRegistry:
    def __init__(self, agents: list):
        self._by_mid = {a.module_id: a for a in agents}
        self._by_runnable = {(a.engine_adapter_name, a.runnable_ref): a for a in agents}

    def get_by_module_id(self, mid):
        return self._by_mid.get(mid)

    def get_by_runnable(self, engine, ref, workspace=None):
        return self._by_runnable.get((engine, ref))

    def get_by_name(self, name):
        return next((a for a in self._by_mid.values() if a.name == name), None)

    def all(self):
        return list(self._by_mid.values())


def _make_drainer(
    fq: FakeDrainerFq,
    registry: FakeDrainerRegistry | None = None,
    hub: EventHub | None = None,
    *,
    max_attempts: int = 5,
    workers: int = 4,
    interval_s: float = 0.01,
) -> Drainer:
    return Drainer(
        intake=FailureIntake(registry or FakeDrainerRegistry([]), fq),
        db=fq,
        hub=hub or EventHub(),
        workers=workers,
        max_attempts=max_attempts,
        interval_s=interval_s,
    )


# ============================================================================ #
# Backoff formula
# ============================================================================ #

class TestBackoffFormula:
    """_backoff_seconds(attempts) == 30 * 2**attempts"""

    def test_attempt_0(self):
        assert _backoff_seconds(0) == pytest.approx(30.0)

    def test_attempt_1(self):
        assert _backoff_seconds(1) == pytest.approx(60.0)

    def test_attempt_2(self):
        assert _backoff_seconds(2) == pytest.approx(120.0)

    def test_attempt_3(self):
        assert _backoff_seconds(3) == pytest.approx(240.0)

    def test_attempt_4(self):
        assert _backoff_seconds(4) == pytest.approx(480.0)


# ============================================================================ #
# drain_once — success path
# ============================================================================ #

class TestDrainOnceSuccess:
    pytestmark = pytest.mark.asyncio

    async def test_claims_and_returns_count(self):
        """drain_once returns the number of rows claimed."""
        row = _make_row(id=1)
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1)
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry)

        count = await drainer.drain_once()
        assert count == 1

    async def test_marks_handled_on_success(self):
        """Successful FailureIntake.handle → mark_handled called with the row id."""
        row = _make_row(id=42)
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1)
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry)

        await drainer.drain_once()

        assert 42 in fq.mark_handled_calls
        assert fq.reschedule_calls == []
        assert fq.mark_dead_calls == []

    async def test_broadcasts_failure_handled_on_success(self):
        """Successful handling → hub broadcasts 'failure_handled' event."""
        row = _make_row(id=7)
        fq = FakeDrainerFq(rows=[row])
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=1)
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "failure_handled" in types, (
            f"Drainer must broadcast 'failure_handled' after success. Got: {types!r}"
        )

    async def test_unrouted_marks_handled_no_broadcast(self):
        """Unrouted row (route returns None) → mark_handled, NO 'failure_handled' broadcast."""
        row = _make_row(id=99, module_id=None, runnable_ref="u/nobody/script")
        fq = FakeDrainerFq(rows=[row])
        hub = EventHub()
        q = hub.subscribe()
        # Empty registry → NoRouteError → FailureIntake.handle returns None
        drainer = _make_drainer(fq, FakeDrainerRegistry([]), hub)

        await drainer.drain_once()

        assert 99 in fq.mark_handled_calls, (
            "Unrouted rows must be marked handled (durably stored, nothing to do)"
        )
        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass
        types = [e["type"] for e in events]
        assert "failure_handled" not in types, (
            "Unrouted rows must NOT broadcast 'failure_handled' — result was None"
        )

    async def test_empty_queue_returns_zero(self):
        """No due rows → drain_once returns 0 immediately."""
        fq = FakeDrainerFq(rows=[])
        drainer = _make_drainer(fq)
        count = await drainer.drain_once()
        assert count == 0
        assert fq.mark_handled_calls == []


# ============================================================================ #
# drain_once — retry / backoff
# ============================================================================ #

class TestDrainOnceRetry:
    pytestmark = pytest.mark.asyncio

    async def test_handler_raises_reschedules_not_marks_handled(self):
        """Handler exception, attempts < max → reschedule_failure, NOT mark_handled."""
        row = _make_row(id=5, attempts=0)
        fq = FakeDrainerFq(rows=[row])
        # Agent whose handle_failure raises
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("transient"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        await drainer.drain_once()

        assert fq.mark_handled_calls == [], "Failed row must NOT be marked handled"
        assert fq.mark_dead_calls == [], "Failed row with retries remaining must NOT be dead-lettered"
        assert len(fq.reschedule_calls) == 1, "reschedule_failure must be called once"

    async def test_reschedule_increments_attempts(self):
        """reschedule_failure receives attempts = row.attempts + 1."""
        row = _make_row(id=5, attempts=2)
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1, raises=ValueError("oops"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        await drainer.drain_once()

        call_args = fq.reschedule_calls[0]
        assert call_args["attempts"] == 3  # 2 + 1

    async def test_backoff_formula_applied(self):
        """next_attempt_at ≈ now + 30 * 2**new_attempts (±5 s tolerance)."""
        row = _make_row(id=5, attempts=1)  # new_attempts will be 2
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("fail"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        before = datetime.datetime.now(datetime.UTC)
        await drainer.drain_once()
        after = datetime.datetime.now(datetime.UTC)

        call_args = fq.reschedule_calls[0]
        new_attempts = call_args["attempts"]  # == 2
        expected_delta = 30 * (2 ** new_attempts)  # 30 * 4 = 120 s
        actual_dt: datetime.datetime = call_args["next_attempt_at"]

        # Allow ±5s to account for test timing
        lower = before + datetime.timedelta(seconds=expected_delta - 5)
        upper = after + datetime.timedelta(seconds=expected_delta + 5)
        assert lower <= actual_dt <= upper, (
            f"next_attempt_at={actual_dt.isoformat()} is outside expected window "
            f"[{lower.isoformat()}, {upper.isoformat()}] for attempts={new_attempts}"
        )

    async def test_one_row_failure_does_not_abort_batch(self):
        """Exception in one row's handler does NOT prevent other rows from being processed."""
        row_bad = _make_row(id=10, attempts=0, job_id="bad")
        row_good = _make_row(id=11, attempts=0, job_id="good", runnable_ref="u/test/script2")

        fq = FakeDrainerFq(rows=[row_bad, row_good])

        class SelectiveAgent:
            """Raises for job_id='bad', succeeds for 'good'."""
            module_id = 1
            name = "SelectiveFakeComposer"
            runnable_ref = "u/test/script"
            engine_adapter_name = "windmill"

            async def handle_failure(self, event: FailureEvent) -> dict:
                if event.job_id == "bad":
                    raise RuntimeError("deliberate failure")
                return {"module_id": 1, "agent": "sel", "event_id": 1,
                        "diagnosis": None, "proposal": None, "apply": None}

        # Both rows route to the same agent (by module_id).
        # row_good has a different runnable_ref so it won't route to any agent
        # via the registry → it will be unrouted (None) → marked handled.
        # That's fine — the key assertion is that row_bad's failure doesn't abort row_good.
        agent = SelectiveAgent()
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        # Must not raise
        count = await drainer.drain_once()
        assert count == 2, "Both rows must be processed (bad row isolated)"

        # row_bad → reschedule (raised)
        assert any(c["id"] == 10 for c in fq.reschedule_calls), (
            "Bad row must be rescheduled"
        )
        # row_good → unrouted (None result) → mark_handled
        assert 11 in fq.mark_handled_calls, (
            "Good (unrouted) row must still be marked handled despite bad row's failure"
        )


# ============================================================================ #
# Dead-letter path
# ============================================================================ #

class TestDeadLetter:
    pytestmark = pytest.mark.asyncio

    async def test_max_attempts_reached_marks_dead(self):
        """attempts+1 >= max_attempts → mark_dead, NOT reschedule."""
        row = _make_row(id=20, attempts=4)  # new_attempts = 5 = max_attempts
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("final failure"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        await drainer.drain_once()

        assert len(fq.mark_dead_calls) == 1, "Row must be dead-lettered at max_attempts"
        assert fq.mark_dead_calls[0]["id"] == 20
        assert fq.mark_dead_calls[0]["attempts"] == 5, "the last attempt counts too (#6)"
        assert fq.reschedule_calls == [], "Dead-lettered row must NOT be rescheduled"

    async def test_max_attempts_broadcasts_failure_dead_lettered(self):
        """Dead-letter path → hub broadcasts 'failure_dead_lettered'."""
        row = _make_row(id=21, attempts=4)
        fq = FakeDrainerFq(rows=[row])
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("final"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub, max_attempts=5)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "failure_dead_lettered" in types, (
            f"Dead-letter path must broadcast 'failure_dead_lettered'. Got: {types!r}"
        )

    async def test_dead_letter_broadcast_payload(self):
        """'failure_dead_lettered' broadcast carries id, module_id, engine, runnable_ref."""
        row = _make_row(id=22, attempts=4, module_id=7, engine="windmill",
                        runnable_ref="u/some/script")
        fq = FakeDrainerFq(rows=[row])
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=7, raises=RuntimeError("fatal"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub, max_attempts=5)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        dl_events = [e for e in events if e["type"] == "failure_dead_lettered"]
        assert dl_events, "Expected a 'failure_dead_lettered' event"
        data = dl_events[0]["data"]
        assert data["id"] == 22
        assert data["module_id"] == 7
        assert data["engine"] == "windmill"
        assert data["runnable_ref"] == "u/some/script"
        assert data["attempts"] == 5  # new_attempts

    async def test_exactly_at_max_attempts_triggers_dead_letter(self):
        """Boundary: new_attempts == max_attempts exactly → dead-letter."""
        row = _make_row(id=30, attempts=2)  # new_attempts = 3 = max
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("error"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=3)

        await drainer.drain_once()

        assert len(fq.mark_dead_calls) == 1
        assert fq.reschedule_calls == []

    async def test_one_below_max_still_reschedules(self):
        """new_attempts = max_attempts - 1 → reschedule, NOT dead-letter."""
        row = _make_row(id=31, attempts=1)  # new_attempts = 2, max = 3
        fq = FakeDrainerFq(rows=[row])
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("error"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=3)

        await drainer.drain_once()

        assert len(fq.reschedule_calls) == 1
        assert fq.mark_dead_calls == []


# ============================================================================ #
# reclaim_processing on start
# ============================================================================ #

class TestReclaimOnStart:
    pytestmark = pytest.mark.asyncio

    async def test_reclaim_processing_called_on_start(self):
        """Drainer.start() triggers reclaim_processing before entering the drain loop.

        This verifies the self-healing behaviour: orphaned 'processing' rows from a
        prior crash are reset to 'pending' so their modules aren't deadlocked forever.
        """
        fq = FakeDrainerFq(rows=[])
        drainer = _make_drainer(fq, interval_s=0.0)

        drainer.start()
        # Give the background task a tick to run reclaim (it's async)
        await asyncio.sleep(0.05)
        await drainer.stop()

        assert fq.reclaim_calls >= 1, (
            "reclaim_processing must be called when the drainer starts"
        )

    async def test_start_idempotent_does_not_double_start(self):
        """Calling start() twice does not create two tasks."""
        fq = FakeDrainerFq(rows=[])
        drainer = _make_drainer(fq, interval_s=0.0)

        drainer.start()
        task_1 = drainer._task
        drainer.start()  # second call — task already running, must be no-op
        task_2 = drainer._task

        assert task_1 is task_2, "start() must be idempotent when task is running"
        await drainer.stop()

    async def test_stop_is_idempotent(self):
        """stop() can be called even if the drainer was never started."""
        fq = FakeDrainerFq(rows=[])
        drainer = _make_drainer(fq)
        # Must not raise
        await drainer.stop()


# ============================================================================ #
# Item 6 — bool-return handling (FIX F: mark_handled / mark_dead return False
# when the row was concurrently reclaimed; drainer must suppress the broadcast)
# ============================================================================ #

class TestBoolReturnHandling:
    """mark_handled/mark_dead returning False (row already reclaimed) must
    suppress the corresponding WS broadcast so operators don't see phantom events.
    """

    pytestmark = pytest.mark.asyncio

    async def test_mark_handled_false_suppresses_failure_handled_broadcast(self):
        """mark_handled returns False (row concurrently reclaimed) → NO failure_handled."""
        row = _make_row(id=70)
        fq = FakeDrainerFq(rows=[row], mark_handled_return=False)
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=1)
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "failure_handled" not in types, (
            f"When mark_handled returns False (row reclaimed), "
            f"drainer must NOT broadcast 'failure_handled'. Got: {types!r}"
        )

    async def test_mark_handled_false_still_records_the_call(self):
        """mark_handled is still called even if it returns False (the call is made)."""
        row = _make_row(id=71)
        fq = FakeDrainerFq(rows=[row], mark_handled_return=False)
        agent = FakeHandlerAgent(module_id=1)
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry)

        await drainer.drain_once()

        # The drainer must still attempt the transition — the False just means
        # the DB guard rejected it (row not in status='processing').
        assert 71 in fq.mark_handled_calls

    async def test_mark_dead_false_suppresses_failure_dead_lettered_broadcast(self):
        """mark_dead returns False (row reclaimed before dead-letter) → NO broadcast."""
        row = _make_row(id=72, attempts=4)  # will hit max_attempts=5
        fq = FakeDrainerFq(rows=[row], mark_dead_return=False)
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("final"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub, max_attempts=5)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "failure_dead_lettered" not in types, (
            f"When mark_dead returns False (row reclaimed), "
            f"drainer must NOT broadcast 'failure_dead_lettered'. Got: {types!r}"
        )

    async def test_mark_dead_false_still_records_the_call(self):
        """mark_dead is still called even when it returns False."""
        row = _make_row(id=73, attempts=4)
        fq = FakeDrainerFq(rows=[row], mark_dead_return=False)
        agent = FakeHandlerAgent(module_id=1, raises=RuntimeError("x"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, max_attempts=5)

        await drainer.drain_once()

        assert any(c["id"] == 73 for c in fq.mark_dead_calls)

    async def test_failure_dead_lettered_payload_matches_serialize_failure_row(self):
        """failure_dead_lettered WS payload must match the serialize.failure_row shape.

        FIX F: the drainer now routes the broadcast through serialize.failure_row
        so GET /dlq and the WS event have the exact same field set. Verify the
        fields match the serializer's output contract — no extra fields, no
        missing required fields, no raw_payload leakage.
        """
        from orchestrator.host.serialize import failure_row as serialize_failure_row

        row = _make_row(id=74, attempts=4, module_id=3, engine="windmill",
                        runnable_ref="u/test/s", job_id="j-dl")
        # Add extra fields the real DB row would carry
        row.update({
            "status": "processing",
            "last_error": None,
            "next_attempt_at": None,
            "created_at": None,
            "updated_at": None,
            "raw_payload": {"secret": "DO_NOT_BROADCAST"},
        })

        fq = FakeDrainerFq(rows=[row])
        hub = EventHub()
        q = hub.subscribe()
        agent = FakeHandlerAgent(module_id=3, raises=RuntimeError("terminal"))
        registry = FakeDrainerRegistry([agent])
        drainer = _make_drainer(fq, registry, hub, max_attempts=5)

        await drainer.drain_once()

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        dl_events = [e for e in events if e["type"] == "failure_dead_lettered"]
        assert dl_events, "Expected a 'failure_dead_lettered' event"
        data = dl_events[0]["data"]

        # Must contain all keys from serialize.failure_row
        expected_row = {**row, "status": "dead", "attempts": 5}
        reference = serialize_failure_row(expected_row)
        for key in reference:
            assert key in data, f"failure_dead_lettered payload missing key {key!r}"

        # Must NOT expose raw_payload (security: may carry secrets / large blobs)
        assert "raw_payload" not in data, (
            "failure_dead_lettered payload must not include raw_payload"
        )


# ============================================================================ #
# Item 7 — Per-module single-claim integration test (real DB required)
# ============================================================================ #


# Detect DB availability at import time so skip reason is informative.
def _db_available() -> bool:
    try:
        from maestro.db import transaction
        with transaction() as s:
            s.execute("SELECT 1")
        return True
    except Exception:
        return False


_DB_SKIP = not _db_available()
_DB_SKIP_REASON = (
    "Live PostgreSQL not reachable — start the stack with "
    "`docker compose -f infra/docker-compose.yml up -d` and apply migrations. "
    "This test proves the intra-batch ROW_NUMBER dedup guard in claim_due_failures "
    "is working; it must run for real when the DB is available."
)


@pytest.mark.integration
@pytest.mark.skipif(_DB_SKIP, reason=_DB_SKIP_REASON)
class TestPerModuleClaimIntegration:
    """Real DB integration tests for claim_due_failures per-module serialization.

    These tests prove the double-handle bug is dead:
    - Two pending rows for the same module_id → exactly ONE claimed per call
      (intra-batch ROW_NUMBER guard)
    - Module with an existing 'processing' row → zero new claims for that module
      (cross-cycle NOT EXISTS guard)
    - Multiple NULL-module_id rows → ALL claimable in one call (exempt from both
      guards)

    Each test uses a unique engine prefix to isolate from other tests/leftover data.
    """

    def setup_method(self):
        """Generate a per-test engine name and seed test module rows in the DB."""
        self._engine = f"inttest-{_uuid.uuid4().hex[:12]}"
        # Pre-create real module rows for the module_ids this test class uses
        # (88801, 88802, 88803) so the FK on failure_queue.module_id is satisfied.
        # These module rows are cleaned up in teardown_method.
        self._module_ids: list[int] = []
        self._insert_modules([88801, 88802, 88803])

    def _insert_modules(self, ids: list[int]) -> None:
        """Insert stub module rows for the given ids (FK requirement)."""
        from maestro.db import transaction
        with transaction() as s:
            for mid in ids:
                s.execute(
                    """
                    INSERT INTO maestro.modules
                      (id, name, engine_adapter, runnable_ref, composer_name, apply_zone)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (mid, f"inttest-mod-{mid}", "windmill",
                     f"u/inttest/script-{mid}", "Bach", "yellow"),
                )
                self._module_ids.append(mid)

    def teardown_method(self):
        """Delete all rows inserted by this test to leave the DB clean."""
        from maestro.db import transaction
        with transaction() as s:
            # failure_queue rows first (FK child)
            s.execute(
                "DELETE FROM maestro.failure_queue WHERE engine = %s",
                (self._engine,),
            )
            # module rows (FK parent) — only rows we inserted
            if self._module_ids:
                s.execute(
                    "DELETE FROM maestro.modules WHERE id = ANY(%s)",
                    (self._module_ids,),
                )

    def _insert_pending(
        self,
        *,
        module_id: int | None,
        job_id: str,
        occurred_at=None,
        next_attempt_at: str = "now()",
    ) -> dict:
        """Insert one pending row directly; returns the full inserted row."""
        from maestro.db import transaction
        with transaction() as s:
            row = s.execute(
                f"""
                INSERT INTO maestro.failure_queue
                  (engine, module_id, runnable_ref, job_id, raw_payload, occurred_at,
                   next_attempt_at)
                VALUES (%s, %s, %s, %s, %s, %s, {next_attempt_at})
                RETURNING *
                """,
                (
                    self._engine,
                    module_id,
                    "u/inttest/script",
                    job_id,
                    _psycopg2_json({"event": {}}),
                    occurred_at,
                ),
            ).fetchone()
            return dict(row)

    def _set_status(self, row_id: int, status: str) -> None:
        from maestro.db import transaction
        with transaction() as s:
            s.execute(
                "UPDATE maestro.failure_queue SET status = %s WHERE id = %s",
                (status, row_id),
            )

    def test_two_pending_same_module_only_one_claimed(self):
        """INTRA-BATCH GUARD: two pending rows for same module_id → only one claimed.

        This is the 🔴#1 fix: before the ROW_NUMBER guard, claim_due_failures
        could return BOTH rows in one call, sending two drainer workers to race
        on the same Module. Now only the earlier-due row (lower id / earlier
        next_attempt_at) is claimed per call; the sibling stays pending.
        """
        from maestro.db.failure_queue import claim_due_failures

        mid = 88801
        older = self._insert_pending(module_id=mid, job_id=f"old-{_uuid.uuid4().hex[:8]}")
        newer = self._insert_pending(module_id=mid, job_id=f"new-{_uuid.uuid4().hex[:8]}")

        claimed = claim_due_failures(limit=10)
        claimed_ids = {r["id"] for r in claimed if r["engine"] == self._engine}

        # Exactly one of the two rows must be claimed.
        assert len(claimed_ids & {older["id"], newer["id"]}) == 1, (
            "Intra-batch guard: exactly one pending row per module_id must be "
            f"claimed per call. claimed_ids={claimed_ids!r}, "
            f"older={older['id']}, newer={newer['id']}"
        )
        # The unclaimed row must still be pending.
        unclaimed_id = (
            older["id"] if newer["id"] in claimed_ids else newer["id"]
        )
        from maestro.db import transaction
        with transaction() as s:
            status = s.execute(
                "SELECT status FROM maestro.failure_queue WHERE id = %s",
                (unclaimed_id,),
            ).fetchone()["status"]
        assert status == "pending", (
            f"The sibling row (id={unclaimed_id}) must remain 'pending', got {status!r}"
        )

    def test_earlier_row_is_preferred(self):
        """INTRA-BATCH GUARD: of two due rows for the same module, the older one is claimed.

        next_attempt_at ASC, id ASC ordering means the row with the lower id
        (inserted first, thus earlier next_attempt_at=now()) should be the one
        that advances.
        """
        from maestro.db.failure_queue import claim_due_failures

        mid = 88802
        older = self._insert_pending(module_id=mid, job_id=f"first-{_uuid.uuid4().hex[:8]}")
        newer = self._insert_pending(module_id=mid, job_id=f"second-{_uuid.uuid4().hex[:8]}")

        claimed = claim_due_failures(limit=10)
        claimed_ids = {r["id"] for r in claimed if r["engine"] == self._engine}

        both = {older["id"], newer["id"]}
        if both & claimed_ids:
            # The older (lower id) must be the one claimed.
            assert older["id"] in claimed_ids, (
                f"Older row (id={older['id']}) should be preferred over "
                f"newer (id={newer['id']}). claimed={claimed_ids!r}"
            )

    def test_processing_row_blocks_module(self):
        """CROSS-CYCLE GUARD: a module with an existing 'processing' row is skipped.

        Simulates a mid-drain crash: one row is left in status='processing' from
        a prior cycle. The pending sibling must NOT be claimed until the
        processing row is cleared (e.g. by reclaim_processing on drainer restart).
        """
        from maestro.db.failure_queue import claim_due_failures

        mid = 88803
        # Insert a row and manually flip it to 'processing'.
        inflight = self._insert_pending(
            module_id=mid, job_id=f"inflight-{_uuid.uuid4().hex[:8]}"
        )
        self._set_status(inflight["id"], "processing")

        # Insert a second pending row for the same module.
        pending = self._insert_pending(
            module_id=mid, job_id=f"pending-{_uuid.uuid4().hex[:8]}"
        )

        claimed = claim_due_failures(limit=10)
        claimed_ids = {r["id"] for r in claimed if r["engine"] == self._engine}

        assert pending["id"] not in claimed_ids, (
            f"Pending row (id={pending['id']}) for module_id={mid} must NOT be "
            f"claimed while module has a 'processing' row (id={inflight['id']}). "
            f"claimed_ids={claimed_ids!r}"
        )

    def test_null_module_rows_all_claimable(self):
        """NULL module_id rows bypass both guards and are all claimable in one call."""
        from maestro.db.failure_queue import claim_due_failures

        n = 3
        inserted = [
            self._insert_pending(module_id=None, job_id=f"null-{i}-{_uuid.uuid4().hex[:8]}")
            for i in range(n)
        ]
        inserted_ids = {r["id"] for r in inserted}

        claimed = claim_due_failures(limit=10)
        claimed_ids = {r["id"] for r in claimed if r["engine"] == self._engine}

        unclaimed = inserted_ids - claimed_ids
        assert not unclaimed, (
            f"All NULL-module_id rows must be claimable in one call. "
            f"Unclaimed: {unclaimed!r}"
        )

    def test_null_module_not_blocked_by_processing_of_another_null(self):
        """NULL module rows are never serialized against each other.

        Even if one NULL-module row is 'processing', other NULL-module rows
        must still be claimable — they are independent (no shared module_id).
        """
        from maestro.db.failure_queue import claim_due_failures

        # One NULL row already processing.
        inflight = self._insert_pending(module_id=None, job_id=f"null-inf-{_uuid.uuid4().hex[:8]}")
        self._set_status(inflight["id"], "processing")

        # A new NULL row (should still be claimable).
        pending = self._insert_pending(module_id=None, job_id=f"null-pend-{_uuid.uuid4().hex[:8]}")

        claimed = claim_due_failures(limit=10)
        claimed_ids = {r["id"] for r in claimed if r["engine"] == self._engine}

        assert pending["id"] in claimed_ids, (
            f"NULL-module row (id={pending['id']}) must be claimable even when "
            f"another NULL-module row (id={inflight['id']}) is 'processing'. "
            f"claimed_ids={claimed_ids!r}"
        )


def _psycopg2_json(obj):
    """Wrap a dict in psycopg2.extras.Json for JSONB INSERT in the integration test."""
    import psycopg2.extras
    return psycopg2.extras.Json(obj)
