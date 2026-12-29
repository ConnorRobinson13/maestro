"""Tests for orchestrator/host/registry.py (AgentRegistry + loader).

Covers:
- load() / reload() builds agents from rows
- Three routing lookups: get_by_module_id, get_by_runnable, get_by_name
- skip-on-bad-engine (UnknownEngine during load -> warning, not crash)
- Atomic swap on reload
- per-Module memory isolation (agents have distinct module_ids)
"""

from __future__ import annotations

import asyncio
import logging

from adapters.base import (
    ApplyResult,
    Capability,
    EngineAdapter,
    FailureEvent,
    Source,
)
from orchestrator.agents.compute import ComputeProvider, ComputeResult, Tier
from orchestrator.host.adapters import UnknownEngine
from orchestrator.host.intake import FailureIntake
from orchestrator.host.registry import AgentRegistry

# ============================================================================ #
# Fakes
# ============================================================================ #

class FakeAdapter(EngineAdapter):
    engine_name = "fake"

    def capabilities(self):
        return {Capability.READ_SOURCE, Capability.HISTORY, Capability.WRITE_SOURCE}

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        return []

    async def get_source(self, runnable):
        return Source(runnable_ref=runnable.ref, content="# stub", version="v1")

    async def write_source(self, proposal):
        return ApplyResult(runnable_ref=proposal.runnable_ref, new_version="v2")


class FakeCompute(ComputeProvider):
    def complete(self, *, system, user, tier=Tier.CHEAP, max_tokens=800, json_mode=False):
        import json
        return ComputeResult(text=json.dumps({"root_cause": "r", "fix": "f",
                                              "summary": "s", "confidence": 0.5}),
                             model="fake")


class FakeAdapterFactory:
    """Returns the same FakeAdapter for any module row, raises UnknownEngine for blacklisted engines."""

    def __init__(self, bad_engines: set[str] | None = None):
        self._bad = bad_engines or set()
        self._adapter = FakeAdapter()

    def for_module(self, module: dict):
        engine = (module.get("engine_adapter") or "").lower()
        if engine in self._bad:
            raise UnknownEngine(f"no factory for {engine!r}")
        return self._adapter


class FakeDb:
    def __init__(self, rows: list[dict] | None = None):
        self._rows = rows or []

    def list_modules(self):
        return self._rows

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


def _fake_embed(text, mode="document"):
    return [0.0] * 768


def _provider_factory(compute_config):
    return FakeCompute()


def _row(module_id: int, name: str, composer: str = "Bach",
         engine: str = "windmill", ref: str | None = None) -> dict:
    return {
        "id": module_id,
        "name": name,
        "composer_name": composer,
        "engine_adapter": engine,
        "runnable_ref": ref or f"u/test/{name}",
        "apply_zone": "yellow",
        "compute_config": None,
        "secret_handle": None,
        "agent_state": {},
    }


def _make_registry(rows=None, bad_engines=None):
    db = FakeDb(rows=rows or [])
    factory = FakeAdapterFactory(bad_engines=bad_engines)
    registry = AgentRegistry(
        db=db,
        adapter_factory=factory,
        provider_factory=_provider_factory,
        embed=_fake_embed,
    )
    return registry, db


# ============================================================================ #
# load() basics
# ============================================================================ #

class TestRegistryLoad:

    def test_load_empty_rows_returns_zero(self):
        registry, _ = _make_registry(rows=[])
        count = registry.load([])
        assert count == 0
        assert len(registry) == 0

    def test_load_single_row(self):
        registry, _ = _make_registry()
        count = registry.load([_row(1, "alpha")])
        assert count == 1
        assert len(registry) == 1

    def test_load_multiple_rows(self):
        registry, _ = _make_registry()
        rows = [_row(1, "mod-a"), _row(2, "mod-b"), _row(3, "mod-c")]
        count = registry.load(rows)
        assert count == 3

    def test_load_uses_db_when_rows_not_passed(self):
        rows = [_row(1, "db-mod")]
        registry, _ = _make_registry(rows=rows)
        count = registry.load()
        assert count == 1

    def test_all_returns_agent_list(self):
        registry, _ = _make_registry()
        registry.load([_row(1, "m1"), _row(2, "m2")])
        agents = registry.all()
        assert len(agents) == 2


# ============================================================================ #
# Routing lookups
# ============================================================================ #

class TestRegistryLookups:

    def setup_method(self):
        self.registry, _ = _make_registry()
        rows = [
            _row(10, "alpha", composer="Bach", engine="windmill", ref="u/test/alpha"),
            _row(20, "beta", composer="Mozart", engine="windmill", ref="u/test/beta"),
        ]
        self.registry.load(rows)

    def test_get_by_module_id_found(self):
        agent = self.registry.get_by_module_id(10)
        assert agent is not None
        assert agent.module_id == 10

    def test_get_by_module_id_not_found(self):
        assert self.registry.get_by_module_id(999) is None

    def test_get_by_runnable_found(self):
        agent = self.registry.get_by_runnable("windmill", "u/test/alpha")
        assert agent is not None
        assert agent.runnable_ref == "u/test/alpha"

    def test_get_by_runnable_wrong_engine_not_found(self):
        """Exact (engine, ref) match — wrong engine returns None."""
        agent = self.registry.get_by_runnable("n8n", "u/test/alpha")
        assert agent is None

    def test_get_by_runnable_wrong_ref_not_found(self):
        agent = self.registry.get_by_runnable("windmill", "u/test/nonexistent")
        assert agent is None

    def test_get_by_name_found(self):
        agent = self.registry.get_by_name("Bach")
        assert agent is not None
        assert agent.name == "Bach"

    def test_get_by_name_not_found(self):
        assert self.registry.get_by_name("Chopin") is None

    def test_get_by_name_correct_agent(self):
        agent = self.registry.get_by_name("Mozart")
        assert agent.module_id == 20


class WorkspaceAdapter(FakeAdapter):
    def __init__(self, workspace: str):
        self._workspace = workspace

    @property
    def workspace(self):
        return self._workspace


class TestTheSameRefInTwoWorkspaces:
    """#4: the last Module loaded used to win, so ws-a's failures were handed to
    ws-b's agent."""

    REF = "f/shared/sync"

    def _registry(self, *workspaces: str) -> AgentRegistry:
        class PerWorkspaceFactory:
            def for_module(self, module):
                return WorkspaceAdapter(module["engine_workspace"])

        registry = AgentRegistry(
            db=FakeDb(), adapter_factory=PerWorkspaceFactory(),
            provider_factory=_provider_factory, embed=_fake_embed,
        )
        registry.load([
            {**_row(i, f"m{i}", ref=self.REF), "engine_workspace": ws}
            for i, ws in enumerate(workspaces, start=1)
        ])
        return registry

    def _resolve(self, registry, workspace):
        """The Module a failure polled from `workspace` is stored under."""
        stored = []

        class Queue:
            def enqueue_failure(self, **row):
                stored.append(row["module_id"])
                return {"id": 1}

        event = FailureEvent(
            runnable_ref=self.REF, job_id="j", error="e", workspace=workspace
        )
        asyncio.run(FailureIntake(registry, Queue()).receive_polled(event, "windmill"))
        return stored[0]

    def test_each_failure_goes_to_its_own_workspaces_agent(self):
        registry = self._registry("ws-a", "ws-b")

        assert self._resolve(registry, "ws-a") == 1
        assert self._resolve(registry, "ws-b") == 2

    def test_without_a_workspace_two_owners_means_unrouted(self):
        assert self._resolve(self._registry("ws-a", "ws-b"), None) is None

    def test_without_a_workspace_a_single_owner_still_gets_it(self):
        assert self._resolve(self._registry("ws-a"), None) == 1

    def test_another_workspaces_failure_is_not_the_single_owners(self):
        assert self._resolve(self._registry("ws-a"), "ws-z") is None

    def test_an_engine_without_workspaces_matches_whatever_the_event_says(self):
        registry, _ = _make_registry()
        registry.load([_row(1, "m1", ref=self.REF)])

        assert self._resolve(registry, "ws-a") == 1


# ============================================================================ #
# Skip-on-bad-engine
# ============================================================================ #

class TestRegistrySkipBadEngine:

    def test_unknown_engine_skipped_with_warning(self, caplog):
        """A Module whose engine has no factory is skipped (warning), doesn't crash load."""
        registry, _ = _make_registry(bad_engines={"badengine"})
        rows = [
            _row(1, "good-mod", engine="windmill"),
            _row(2, "bad-mod", engine="badengine"),
        ]
        with caplog.at_level(logging.WARNING, logger="orchestrator.host.registry"):
            count = registry.load(rows)

        assert count == 1  # only the good module
        assert registry.get_by_module_id(1) is not None
        assert registry.get_by_module_id(2) is None

        # Warning was emitted for the bad module
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("bad-mod" in m or "badengine" in m for m in warning_msgs), (
            f"Expected a warning about bad-mod/badengine, got: {warning_msgs}"
        )

    def test_all_bad_engines_loads_zero(self, caplog):
        """All bad engines -> count=0 but no exception."""
        registry, _ = _make_registry(bad_engines={"badengine"})
        rows = [_row(1, "bad-a", engine="badengine"), _row(2, "bad-b", engine="badengine")]
        with caplog.at_level(logging.WARNING):
            count = registry.load(rows)
        assert count == 0

    def test_exception_in_build_agent_skipped(self):
        """Any exception during adapter build is caught, module skipped, host doesn't crash."""

        class ExplodingFactory:
            def for_module(self, module):
                raise RuntimeError("factory exploded")

        db = FakeDb(rows=[_row(1, "explody")])
        registry = AgentRegistry(
            db=db,
            adapter_factory=ExplodingFactory(),
            provider_factory=_provider_factory,
            embed=_fake_embed,
        )
        count = registry.load([_row(1, "explody")])
        assert count == 0


# ============================================================================ #
# Atomic swap on reload
# ============================================================================ #

class TestRegistryAtomicReload:

    def test_reload_replaces_agents(self):
        """reload() (= load()) swaps the live set atomically."""
        registry, _ = _make_registry()
        registry.load([_row(1, "old-mod")])
        assert registry.get_by_module_id(1) is not None

        registry.load([_row(2, "new-mod")])
        # Old module is gone, new one is present
        assert registry.get_by_module_id(1) is None
        assert registry.get_by_module_id(2) is not None

    def test_reload_clears_stale_name_index(self):
        registry, _ = _make_registry()
        registry.load([_row(1, "mod-old", composer="OldComposer")])
        assert registry.get_by_name("OldComposer") is not None

        registry.load([_row(2, "mod-new", composer="NewComposer")])
        assert registry.get_by_name("OldComposer") is None
        assert registry.get_by_name("NewComposer") is not None

    def test_reload_count_updates(self):
        registry, _ = _make_registry()
        registry.load([_row(1, "a"), _row(2, "b")])
        assert len(registry) == 2

        registry.load([_row(3, "c")])
        assert len(registry) == 1

    def test_reload_is_alias_for_load(self):
        """reload and load are the same underlying function (class-level alias).

        Python bound methods are new objects on each access, so `registry.reload is
        registry.load` is False even when `reload = load` was used.  The correct check
        is that their underlying __func__ is identical.
        """
        registry, _ = _make_registry()
        assert registry.reload.__func__ is registry.load.__func__


# ============================================================================ #
# Per-module memory isolation at registry level
# ============================================================================ #

class TestRegistryMemoryIsolation:

    def test_agents_have_distinct_module_ids(self):
        registry, _ = _make_registry()
        rows = [_row(10, "mod-x"), _row(20, "mod-y")]
        registry.load(rows)

        agent_x = registry.get_by_module_id(10)
        agent_y = registry.get_by_module_id(20)

        assert agent_x is not agent_y
        assert agent_x.module_id == 10
        assert agent_y.module_id == 20

    def test_two_agents_on_same_adapter_share_adapter_instance(self):
        """Two Modules on the same engine target share one adapter (the caching contract)."""
        registry, _ = _make_registry()
        # Same engine, same handle -> same adapter cached by factory
        rows = [
            _row(1, "mod-a", engine="windmill", ref="u/test/a"),
            _row(2, "mod-b", engine="windmill", ref="u/test/b"),
        ]
        registry.load(rows)
        a = registry.get_by_module_id(1)
        b = registry.get_by_module_id(2)
        # Both agents exist and have distinct module_ids
        assert a.module_id != b.module_id
        # But share the same adapter instance (caching)
        assert a.adapter is b.adapter
