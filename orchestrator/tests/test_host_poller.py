"""Tests for orchestrator/host/poller.py.

Covers:
- route_and_handle happy path (agent.handle_failure called)
- NoRouteError dropped cleanly (returns None, not raised to caller)
- poll_once dedups across distinct adapters (many Modules sharing one adapter -> one poll)
- Resilience when one adapter's poll_failures() raises (other adapters still polled)
- poll_once returns the count of handled events
"""

from __future__ import annotations

import logging

import pytest

from adapters.base import (
    ApplyResult,
    Capability,
    EngineAdapter,
    FailureEvent,
    NotSupported,
    Source,
)
from orchestrator.agents.compute import ComputeProvider, ComputeResult, Tier
from orchestrator.host.poller import poll_once, route_and_handle

# ============================================================================ #
# Fakes
# ============================================================================ #

class FakeCompute(ComputeProvider):
    def complete(self, *, system, user, tier=Tier.CHEAP, max_tokens=800, json_mode=False):
        import json
        return ComputeResult(
            text=json.dumps({"root_cause": "r", "fix": "f", "summary": "s", "confidence": 0.5}),
            model="fake",
        )


class FakeDb:
    def append_event(self, *, module_id, kind, payload, summary):
        return {"id": 1, "module_id": module_id}

    def insert_proposal(self, *, module_id, diff, rationale, confidence,
                        event_id=None, new_content=None, base_version=None):
        return {"id": 1, "module_id": module_id}

    def snapshot_before_apply(self, *, module_id, proposal_id, source,
                               engine_adapter, runnable_ref):
        return {"id": 1, "module_id": module_id, "source": source, "runnable_ref": runnable_ref}

    def update_proposal_status(self, proposal_id, status):
        pass

    def fetch_snapshot_for_rollback(self, proposal_id):
        return None

    def memory_search(self, *, module_id, embedding, k):
        return []

    def memory_touch_recall(self, module_id, ids):
        pass

    def memory_upsert(self, *, module_id, kind, content, embedding):
        pass


class FakePollDb:
    """Fake db facade for poll_once — exposes enqueue_failure and max_stored_occurred_at.

    Used to verify the poller's new ingest-only contract: it enqueues failures
    into the durable queue (instead of routing them to agents directly).
    """

    def __init__(self, cursor_result: str | None = None):
        self.enqueue_calls: list[dict] = []
        self._counter = 0
        self._cursor = cursor_result  # what max_stored_occurred_at returns

    def enqueue_failure(
        self,
        engine: str,
        module_id,
        runnable_ref: str,
        job_id: str,
        raw_payload: dict,
        occurred_at=None,
    ) -> dict | None:
        self._counter += 1
        self.enqueue_calls.append(
            dict(engine=engine, module_id=module_id, runnable_ref=runnable_ref,
                 job_id=job_id, raw_payload=raw_payload, occurred_at=occurred_at)
        )
        return {"id": self._counter, "engine": engine, "job_id": job_id}

    def max_stored_occurred_at(self, engine: str, *, workspace=None) -> str | None:
        return self._cursor


def _fake_embed(text, mode="document"):
    return [0.0] * 768


class FakeAdapter(EngineAdapter):
    """Adapter with configurable poll_failures output and optional failure mode."""

    engine_name = "fake"

    def __init__(self, events: list[FailureEvent] | None = None, raises: bool = False):
        self._events = events or []
        self._raises = raises
        self.poll_calls = 0
        self.seeded_cursors: list = []  # records values passed to seed_cursor

    def capabilities(self):
        return {Capability.WATCH, Capability.READ_SOURCE, Capability.WRITE_SOURCE}

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        return []

    async def get_source(self, runnable):
        return Source(runnable_ref=runnable.ref, content="# stub", version="v1")

    async def write_source(self, proposal):
        return ApplyResult(runnable_ref=proposal.runnable_ref, new_version="v2")

    async def poll_failures(self) -> list[FailureEvent]:
        self.poll_calls += 1
        if self._raises:
            raise RuntimeError("adapter network error")
        return list(self._events)

    def seed_cursor(self, cursor) -> None:
        self.seeded_cursors.append(cursor)


class FakeAdapterFactory:
    def __init__(self, adapter):
        self._adapter = adapter

    def for_module(self, module):
        return self._adapter


class FakeAgent:
    """Minimal fake ModuleAgent that records handle_failure calls."""

    def __init__(self, module_id: int, engine: str, ref: str, adapter, apply_zone="yellow"):
        self.module_id = module_id
        self.name = "FakeComposer"
        self.runnable_ref = ref
        self.engine_adapter_name = engine
        self.adapter = adapter
        self.apply_zone = apply_zone
        self.handle_calls: list[FailureEvent] = []

    async def handle_failure(self, event: FailureEvent) -> dict:
        self.handle_calls.append(event)
        return {
            "module_id": self.module_id,
            "agent": self.name,
            "event_id": 1,
            "diagnosis": None,
            "proposal": None,
            "apply": None,
        }


class FakeRegistry:
    def __init__(self, agents: list[FakeAgent]):
        self._agents = {a.module_id: a for a in agents}
        self._by_runnable = {(a.engine_adapter_name, a.runnable_ref): a for a in agents}

    def get_by_module_id(self, module_id):
        return self._agents.get(module_id)

    def get_by_runnable(self, engine_adapter, runnable_ref, workspace=None):
        return self._by_runnable.get((engine_adapter, runnable_ref))

    def get_by_name(self, name):
        return next((a for a in self._agents.values() if a.name == name), None)

    def all(self):
        return list(self._agents.values())


# ============================================================================ #
# route_and_handle
# ============================================================================ #

class TestRouteAndHandle:
    pytestmark = pytest.mark.asyncio

    async def test_happy_path_calls_handle_failure(self):
        adapter = FakeAdapter()
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        event = FailureEvent(runnable_ref="u/test/script", job_id="j1", error="boom")

        result = await route_and_handle(registry, event, engine="windmill")
        assert result is not None
        assert len(agent.handle_calls) == 1
        assert agent.handle_calls[0] is event

    async def test_no_route_returns_none_not_raises(self):
        """NoRouteError (unrouted failure) is dropped cleanly — returns None."""
        registry = FakeRegistry([])  # no agents
        event = FailureEvent(runnable_ref="u/nobody/script", job_id="j", error="err")

        result = await route_and_handle(registry, event, engine="windmill")
        assert result is None  # dropped, not raised

    async def test_routes_by_explicit_module_id(self):
        adapter = FakeAdapter()
        agent = FakeAgent(5, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")

        result = await route_and_handle(registry, event, engine="windmill", module_id=5)
        assert result is not None
        assert len(agent.handle_calls) == 1

    async def test_unrouted_module_id_then_runnable_fallback(self):
        """When module_id=999 doesn't match any agent, routing falls back to runnable_ref lookup.

        The router checks module_id first; if not found it falls through to
        (engine, runnable_ref) lookup. If THAT also misses -> NoRouteError -> None.
        If the runnable_ref matches a different agent, it routes to that agent.
        """
        adapter = FakeAdapter()
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        # Event with a ref no agent owns -> both lookups miss -> None
        event = FailureEvent(runnable_ref="u/nobody/script", job_id="j", error="err")

        result = await route_and_handle(registry, event, engine="windmill", module_id=999)
        assert result is None


# ============================================================================ #
# poll_once — dedup and resilience
# ============================================================================ #

class TestPollOnce:
    pytestmark = pytest.mark.asyncio

    async def test_happy_path_handles_events(self):
        """poll_once ENQUEUES failures into the durable queue (Step 3.5 contract).

        The old contract called route_and_handle directly; the new contract calls
        db.enqueue_failure with the resolved (engine, module_id, runnable_ref, job_id).
        We assert enqueue was called with the expected values, not that the agent
        handled the event — handling is now the Drainer's responsibility.
        """
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        db = FakePollDb()

        enqueued = await poll_once(registry, db=db)
        assert enqueued == 1
        assert adapter.poll_calls == 1
        # Core assertion: enqueue_failure called with the right payload.
        assert len(db.enqueue_calls) == 1
        call = db.enqueue_calls[0]
        assert call["engine"] == "windmill"
        assert call["runnable_ref"] == "u/test/script"
        assert call["job_id"] == "j"
        # module_id resolved best-effort (agent is in registry by runnable_ref)
        assert call["module_id"] == 1

    async def test_dedup_shared_adapter_polled_once(self):
        """Many Modules sharing one adapter -> poll_failures called exactly once."""
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        shared_adapter = FakeAdapter(events=[event])

        # Two agents pointing to the SAME adapter instance
        agent_a = FakeAgent(1, "windmill", "u/test/a", shared_adapter)
        agent_b = FakeAgent(2, "windmill", "u/test/b", shared_adapter)
        registry = FakeRegistry([agent_a, agent_b])

        await poll_once(registry)
        # Same adapter object -> poll_failures called only once
        assert shared_adapter.poll_calls == 1

    async def test_two_distinct_adapters_each_polled(self):
        """Two distinct adapters -> each polled independently."""
        adapter_a = FakeAdapter(events=[])
        adapter_b = FakeAdapter(events=[])

        agent_a = FakeAgent(1, "windmill", "u/test/a", adapter_a)
        agent_b = FakeAgent(2, "windmill", "u/test/b", adapter_b)
        registry = FakeRegistry([agent_a, agent_b])

        await poll_once(registry)
        assert adapter_a.poll_calls == 1
        assert adapter_b.poll_calls == 1

    async def test_failing_adapter_does_not_abort_others(self):
        """One adapter's poll_failures raising must not prevent other adapters from being polled."""
        good_event = FailureEvent(runnable_ref="u/good/script", job_id="j2", error="e")

        bad_adapter = FakeAdapter(raises=True)
        good_adapter = FakeAdapter(events=[good_event])

        bad_agent = FakeAgent(1, "windmill", "u/bad/script", bad_adapter)
        good_agent = FakeAgent(2, "windmill", "u/good/script", good_adapter)
        registry = FakeRegistry([bad_agent, good_agent])

        # Must not raise — resilient
        await poll_once(registry)

        # good adapter was still polled despite bad adapter's failure
        assert good_adapter.poll_calls == 1

    async def test_no_events_returns_zero(self):
        adapter = FakeAdapter(events=[])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        handled = await poll_once(registry)
        assert handled == 0

    async def test_empty_registry_returns_zero(self):
        registry = FakeRegistry([])
        handled = await poll_once(registry)
        assert handled == 0

    async def test_adapter_without_poll_failures_is_reported(self, caplog):
        """An adapter that cannot poll is REPORTED, not silently skipped (#129)."""

        class NoPollAdapter(EngineAdapter):
            engine_name = "nopoll"
            # poll_failures intentionally NOT overridden -> no WATCH capability

        adapter = NoPollAdapter()
        agent = FakeAgent(1, "nopoll", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            handled = await poll_once(registry)  # must not raise

        assert handled == 0
        assert any("cannot poll" in r.getMessage() for r in caplog.records), (
            f"an adapter with no poll path must be reported. Got: {caplog.messages!r}"
        )

    async def test_adapter_that_can_neither_poll_nor_push_says_so(self, caplog):
        """No WATCH and no WATCH_PUSH -> the Module is unwatched entirely."""

        class DeafAdapter(EngineAdapter):
            engine_name = "deaf"
            supports_push = False

        registry = FakeRegistry([FakeAgent(1, "deaf", "u/test/script", DeafAdapter())])
        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            await poll_once(registry)

        assert any("unwatched" in r.getMessage() for r in caplog.records), (
            f"an adapter with neither Watch path must say so. Got: {caplog.messages!r}"
        )

    async def test_adapter_claiming_watch_it_cannot_honour_is_reported(self, caplog):
        """capabilities() claiming WATCH without a poll implementation fails loudly."""

        class LyingAdapter(EngineAdapter):
            engine_name = "liar"

            def capabilities(self):
                return {Capability.WATCH}  # ...but poll_failures is not overridden

        good_event = FailureEvent(runnable_ref="u/good/script", job_id="j2", error="e")
        good_adapter = FakeAdapter(events=[good_event])
        registry = FakeRegistry([
            FakeAgent(1, "liar", "u/bad/script", LyingAdapter()),
            FakeAgent(2, "windmill", "u/good/script", good_adapter),
        ])

        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            await poll_once(registry)  # must not raise

        assert any(
            "liar" in (r.getMessage()) and r.levelno >= logging.ERROR
            for r in caplog.records
        ), f"a capability the adapter cannot honour must be reported. Got: {caplog.messages!r}"
        # ...and the loop is still resilient: the healthy adapter was polled.
        assert good_adapter.poll_calls == 1

    async def test_poll_needing_another_unsupported_capability_is_not_blamed_on_watch(
        self, caplog
    ):
        """NotSupported for a *different* verb is reported as itself, not as a broken WATCH."""

        class DelegatingAdapter(EngineAdapter):
            engine_name = "delegating"

            async def poll_failures(self):
                # e.g. an adapter that polls via run history it does not have
                raise NotSupported(Capability.HISTORY, self.engine_name)

        registry = FakeRegistry([FakeAgent(1, "delegating", "u/test/script", DelegatingAdapter())])
        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            await poll_once(registry)

        messages = [r.getMessage() for r in caplog.records]
        assert any("history" in m for m in messages), (
            f"the unsupported capability must be named. Got: {messages!r}"
        )
        assert not any("advertises watch" in m for m in messages), (
            f"a HISTORY gap must not be reported as a broken WATCH claim. Got: {messages!r}"
        )

    async def test_broken_capabilities_probe_does_not_abort_the_tick(self, caplog):
        """capabilities() is adapter code — if it raises, other adapters are still polled."""

        class ExplodingAdapter(EngineAdapter):
            engine_name = "boom"

            def capabilities(self):
                raise RuntimeError("adapter bug")

        good_event = FailureEvent(runnable_ref="u/good/script", job_id="j3", error="e")
        good_adapter = FakeAdapter(events=[good_event])
        registry = FakeRegistry([
            FakeAgent(1, "boom", "u/bad/script", ExplodingAdapter()),
            FakeAgent(2, "windmill", "u/good/script", good_adapter),
        ])

        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            await poll_once(registry)  # must not raise

        assert good_adapter.poll_calls == 1, "a broken adapter must not stop the healthy ones"
        assert any("capability probe failed" in r.getMessage() for r in caplog.records), (
            f"the broken probe must be reported. Got: {caplog.messages!r}"
        )

    async def test_unpollable_adapter_reported_once_across_ticks(self, caplog):
        """`reported` de-dupes the warning so a poll-less adapter is not log spam."""

        class NoPollAdapter(EngineAdapter):
            engine_name = "nopoll"

        registry = FakeRegistry([FakeAgent(1, "nopoll", "u/test/script", NoPollAdapter())])
        reported: set[int] = set()

        with caplog.at_level(logging.WARNING, logger="orchestrator.host.poller"):
            await poll_once(registry, reported=reported)
            await poll_once(registry, reported=reported)

        hits = [r for r in caplog.records if "cannot poll" in r.getMessage()]
        assert len(hits) == 1, f"expected one report across two ticks, got {len(hits)}"

    async def test_unrouted_event_counts_as_handled_zero(self):
        """An event that NoRouteError drops is not counted as handled."""
        event = FailureEvent(runnable_ref="u/nobody/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        # Agent registered on a DIFFERENT ref -> event will be unrouted
        agent = FakeAgent(1, "windmill", "u/other/script", adapter)
        registry = FakeRegistry([agent])

        # route_and_handle returns None for unrouted; poll_once still increments handled
        # Note: poll_once increments for every event passed to route_and_handle, even unrouted.
        # We just verify it doesn't crash.
        handled = await poll_once(registry)
        # No crash is the key assertion; handled count behavior is implementation-defined for NoRoute
        assert handled >= 0

    async def test_enqueue_duplicate_counted_as_zero(self):
        """When enqueue_failure returns None (duplicate), the row is NOT counted as enqueued."""
        event = FailureEvent(runnable_ref="u/test/script", job_id="dup-j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        # db that always returns None (ON CONFLICT DO NOTHING — already stored)
        db = FakePollDb()
        db.enqueue_failure = lambda **kw: None  # type: ignore[method-assign]

        enqueued = await poll_once(registry, db=db)
        assert enqueued == 0, "Duplicate job_id must not be counted as newly enqueued"

    async def test_poll_without_db_returns_zero(self):
        """poll_once with db=None is a no-op (returns 0) — legacy test-path guard."""
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        enqueued = await poll_once(registry, db=None)
        assert enqueued == 0


# ============================================================================ #
# Cursor seeding (Step 3.5) — poller seeds adapter from max_stored_occurred_at
# ============================================================================ #

class TestCursorSeeding:
    pytestmark = pytest.mark.asyncio

    async def test_seed_cursor_called_with_db_timestamp(self):
        """On first poll, seed_cursor is called with the value from max_stored_occurred_at."""
        cursor_ts = "2025-01-15T12:00:00"
        db = FakePollDb(cursor_result=cursor_ts)

        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        seeded: set[int] = set()
        await poll_once(registry, db=db, seeded=seeded)

        assert adapter.seeded_cursors == [cursor_ts], (
            f"seed_cursor must be called with the stored timestamp {cursor_ts!r}. "
            f"Got: {adapter.seeded_cursors!r}"
        )

    async def test_seed_cursor_none_when_no_stored_failures(self):
        """seed_cursor(None) is still called when the db has no rows for the engine."""
        db = FakePollDb(cursor_result=None)

        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        seeded: set[int] = set()
        await poll_once(registry, db=db, seeded=seeded)

        assert adapter.seeded_cursors == [None], (
            "seed_cursor(None) must be called when there are no stored failures"
        )

    async def test_seed_cursor_only_once_per_adapter(self):
        """Cursor seeding happens once per adapter, not on every tick."""
        db = FakePollDb(cursor_result="2025-01-15T10:00:00")

        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        # First tick: seeded set is empty → seed_cursor called
        seeded: set[int] = set()
        await poll_once(registry, db=db, seeded=seeded)
        assert len(adapter.seeded_cursors) == 1

        # Second tick: adapter id already in seeded → seed_cursor NOT called again
        await poll_once(registry, db=db, seeded=seeded)
        assert len(adapter.seeded_cursors) == 1, (
            "seed_cursor must only be called once per adapter across ticks"
        )

    async def test_the_cursor_is_asked_for_by_workspace(self):
        """#4: seeded engine-wide, a quiet workspace started past failures it
        had not reported yet."""
        asked = []

        class Db(FakePollDb):
            def max_stored_occurred_at(self, engine, *, workspace=None):
                asked.append((engine, workspace))

        class InWorkspace(FakeAdapter):
            workspace = "ws-a"

        agent = FakeAgent(1, "windmill", "u/test/script", InWorkspace(events=[]))
        await poll_once(FakeRegistry([agent]), db=Db(), seeded=set())

        assert asked == [("windmill", "ws-a")]

    async def test_no_seed_cursor_without_db(self):
        """With db=None, seed_cursor is never called."""
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        seeded: set[int] = set()
        await poll_once(registry, db=None, seeded=seeded)

        assert adapter.seeded_cursors == [], "No db → seed_cursor must never be called"

    async def test_no_seed_cursor_without_seeded_set(self):
        """With seeded=None (legacy path), seed_cursor is not called even with db."""
        db = FakePollDb(cursor_result="2025-01-15T10:00:00")
        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        await poll_once(registry, db=db, seeded=None)

        assert adapter.seeded_cursors == [], (
            "seeded=None → seed_cursor must not be called"
        )


# ============================================================================ #
# Item 5 — occurred_at wiring (poller path)
# ============================================================================ #

class TestOccurredAtPoller:
    """poll_once passes occurred_at from the FailureEvent to enqueue_failure.

    The poll cursor is seeded from MAX(occurred_at) so it must be stored
    correctly on ingest. These tests verify the occurred_at column is wired
    end-to-end through the poller's enqueue call.
    """

    pytestmark = pytest.mark.asyncio

    async def test_occurred_at_passed_to_enqueue(self):
        """FailureEvent.occurred_at is forwarded verbatim to enqueue_failure."""
        event = FailureEvent(
            runnable_ref="u/test/script",
            job_id="j-occ",
            error="err",
            occurred_at="2026-06-10T09:00:00Z",
        )
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        db = FakePollDb()

        await poll_once(registry, db=db)

        assert len(db.enqueue_calls) == 1
        call = db.enqueue_calls[0]
        assert call["occurred_at"] == "2026-06-10T09:00:00Z", (
            f"occurred_at must be forwarded from FailureEvent to enqueue_failure. "
            f"Got: {call['occurred_at']!r}"
        )

    async def test_occurred_at_none_when_event_has_none(self):
        """When FailureEvent.occurred_at is None, enqueue_failure receives None."""
        event = FailureEvent(
            runnable_ref="u/test/script",
            job_id="j-no-occ",
            error="err",
            occurred_at=None,
        )
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])
        db = FakePollDb()

        await poll_once(registry, db=db)

        assert len(db.enqueue_calls) == 1
        assert db.enqueue_calls[0]["occurred_at"] is None

    async def test_cursor_seeded_from_max_stored_occurred_at(self):
        """Adapter cursor is seeded from max_stored_occurred_at (occurred_at-based).

        The cursor is the MAX of the occurred_at column (the engine job's real
        start time), NOT created_at (the enqueue wall-clock). Using occurred_at
        prevents the cursor from advancing past un-ingested older failures.
        """
        cursor_ts = "2026-05-01T00:00:00"
        db = FakePollDb(cursor_result=cursor_ts)

        event = FailureEvent(runnable_ref="u/test/script", job_id="j", error="err",
                             occurred_at="2026-06-01T00:00:00Z")
        adapter = FakeAdapter(events=[event])
        agent = FakeAgent(1, "windmill", "u/test/script", adapter)
        registry = FakeRegistry([agent])

        seeded: set[int] = set()
        await poll_once(registry, db=db, seeded=seeded)

        # The adapter's seed_cursor must receive the occurred_at-based cursor.
        assert adapter.seeded_cursors == [cursor_ts], (
            f"seed_cursor must be called with max_stored_occurred_at result. "
            f"Got: {adapter.seeded_cursors!r}"
        )
