"""Tests for orchestrator/host/app.py — FastAPI routes and THE GATE.

All dependencies injected via HostDeps with fakes — no live DB, Windmill, Ollama.

Gate assertions (DESIGN.md §5, §6):
1. Yellow webhook -> status=queued, write_source NEVER called, agent.apply never called with approved=True
2. POST /proposals/{id}/approve -> agent.apply(artifact, approved=True) called exactly once
3. POST /proposals/{id}/reject -> proposal marked rejected, NO engine write
4. POST /proposals/{id}/rollback -> agent.rollback(proposal_id) called
5. Cold approval reconstruction: approve from persisted row uses propose-time base_version anchor
6. Unrouted webhook -> clean 200/404/204 (not 500)
7. Malformed webhook -> 4xx (not 500)
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from fastapi.testclient import TestClient

from adapters.base import (
    ApplyResult,
    Capability,
    EngineAdapter,
    FailureEvent,
    Proposal,
    Runnable,
    Source,
)
from maestro import schema_guard
from maestro.db import PROPOSAL_STATUSES
from maestro.db.failure_queue import NotReplayable
from orchestrator.agents.compute import ComputeProvider, ComputeResult, Tier
from orchestrator.agents.impact import (
    UNASSESSABLE_EMPTY_DIFF,
    UNASSESSABLE_NO_SOURCE,
    ImpactVerdict,
)
from orchestrator.agents.module_agent import (
    ApplyOutcome,
    ModuleAgent,
    ProposalArtifact,
)
from orchestrator.host import app as app_mod
from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EventHub

# ============================================================================ #
# Fakes & helpers
# ============================================================================ #

class FakeAdapter(EngineAdapter):
    engine_name = "fake"

    def __init__(self, caps=None):
        self._caps = caps if caps is not None else {
            Capability.READ_SOURCE, Capability.HISTORY, Capability.WRITE_SOURCE,
            Capability.WATCH,
        }
        self.write_calls: list[Proposal] = []

    def capabilities(self):
        return self._caps

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        return []

    async def get_source(self, runnable):
        return Source(runnable_ref=runnable.ref, content="print('original')", version="v-propose")

    async def write_source(self, proposal):
        self.write_calls.append(proposal)
        return ApplyResult(runnable_ref=proposal.runnable_ref, new_version="v2")

    async def list_runnables(self):
        return [
            Runnable(ref="u/test/script", kind="script", name="u/test/script", summary="a script"),
            Runnable(ref="f/test/flow", kind="flow", name="f/test/flow", summary="a flow"),
        ]


class ProposeOnlyAdapter(EngineAdapter):
    engine_name = "propose-only"

    def capabilities(self):
        return {Capability.READ_SOURCE, Capability.HISTORY, Capability.WATCH}

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        return []

    async def get_source(self, runnable):
        return Source(runnable_ref=runnable.ref, content="# stub", version="v0")


class FakeCompute(ComputeProvider):
    def complete(self, *, system, user, tier=Tier.CHEAP, max_tokens=800, json_mode=False):
        return ComputeResult(
            text=json.dumps({"root_cause": "r", "fix": "f", "summary": "s", "confidence": 0.7}),
            model="fake",
        )


class RecordingAgent:
    """A ModuleAgent wrapper that records apply/rollback calls for gate assertions."""

    def __init__(self, real_agent: ModuleAgent):
        self._agent = real_agent
        self.apply_calls: list[dict] = []  # {"artifact": ..., "approved": ...}
        self.rollback_calls: list[int] = []
        self.handle_calls: list[FailureEvent] = []

    @property
    def module_id(self): return self._agent.module_id
    @property
    def name(self): return self._agent.name
    @property
    def runnable_ref(self): return self._agent.runnable_ref
    @property
    def engine_adapter_name(self): return self._agent.engine_adapter_name
    @property
    def adapter(self): return self._agent.adapter

    async def handle_failure(self, event: FailureEvent) -> dict:
        self.handle_calls.append(event)
        result = await self._agent.handle_failure(event)
        return result

    async def apply(self, artifact: ProposalArtifact, *, approved: bool = False) -> ApplyOutcome:
        self.apply_calls.append({"artifact": artifact, "approved": approved})
        return await self._agent.apply(artifact, approved=approved)

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirmed: bool = False
    ) -> ApplyOutcome:
        self.rollback_calls.append(proposal_id)
        return await self._agent.rollback(proposal_id, force=force, confirmed=confirmed)

    async def converse(self, message: str, *, allow_invoke: bool = False) -> dict:
        return await self._agent.converse(message, allow_invoke=allow_invoke)


def _fake_embed(text, mode="document"):
    return [0.0] * 768


def _make_module_row(
    module_id=1, apply_zone="yellow", engine="windmill", ref="u/test/script",
    name="test-module", composer="Bach", engine_workspace=None,
):
    return {
        "id": module_id,
        "name": name,
        "composer_name": composer,
        "engine_adapter": engine,
        "runnable_ref": ref,
        "engine_workspace": engine_workspace,
        "apply_zone": apply_zone,
        "agent_state": {},
        "compute_config": None,
        "secret_handle": None,
        "created_at": None,
        "updated_at": None,
    }


class FakeAdapterFactory:
    """Fake for HostDeps.adapter_factory (U-13a control plane).

    Records every for_module() call so tests can assert WHICH workspace the
    discovery adapter was built for. `adapter` may be swapped for an erroring
    variant; unknown engines raise the real UnknownEngine.
    """

    def __init__(self, adapter=None):
        self.adapter = adapter if adapter is not None else FakeAdapter()
        self.for_module_calls: list[dict] = []
        self.cache_flags: list[bool] = []

    def for_module(self, module: dict, *, cache: bool = True):
        from orchestrator.host.adapters import UnknownEngine
        self.for_module_calls.append(dict(module))
        self.cache_flags.append(cache)
        if (module.get("engine_adapter") or "").lower() != "windmill":
            raise UnknownEngine(f"no adapter factory for {module.get('engine_adapter')!r}")
        return self.adapter

    async def aclose(self):
        pass


class _StubAgent:
    """Minimal agent stand-in a reloading FakeRegistry builds from a db row."""

    def __init__(self, row: dict):
        self.module_id = row["id"]
        self.name = row.get("composer_name")
        self.runnable_ref = row.get("runnable_ref")
        self.engine_adapter_name = row.get("engine_adapter")


_AUTO: dict | None = object()  # type: ignore[assignment]  # sentinel: "generate a synthetic row"


class FakeFq:
    """Fake for the maestro.db.failure_queue helpers module.

    Injected as HostDeps.fq so tests never touch a real DB. Records calls so
    tests can assert on enqueue behaviour.
    """

    def __init__(self, enqueue_result: dict | None = _AUTO):
        # _AUTO sentinel: generate a synthetic row on each call (unique id).
        self._auto = enqueue_result is _AUTO
        self._enqueue_result: dict | None = None if self._auto else enqueue_result
        self._counter = 0
        self.enqueue_calls: list[dict] = []
        self.list_dead_result: list[dict] = []
        self.replay_result: dict | Exception | None = None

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
                 job_id=job_id, occurred_at=occurred_at)
        )
        if self._auto:
            return {"id": self._counter, "engine": engine, "module_id": module_id,
                    "runnable_ref": runnable_ref, "job_id": job_id, "status": "pending",
                    "attempts": 0, "last_error": None, "next_attempt_at": None,
                    "created_at": None, "updated_at": None}
        return self._enqueue_result  # None → duplicate

    def list_dead(self, limit: int = 100) -> list[dict]:
        return self.list_dead_result[:limit]

    def replay_failure(self, id: int) -> dict | None:
        if isinstance(self.replay_result, Exception):
            raise self.replay_result
        return self.replay_result

    def max_stored_occurred_at(self, engine: str, *, workspace=None) -> str | None:
        return None

    def claim_due_failures(self, limit: int = 10) -> list[dict]:
        return []

    def mark_handled(self, id: int) -> bool:
        return True

    def record_failed_attempt(self, id, *, error, max_attempts) -> dict | None:
        return None

    def reclaim_processing(self) -> int:
        return 0


class FakeDb:
    """Controllable fake db module. All methods are synchronous (to_thread wraps them).

    Mirrors the unit-of-work seam too (U-133): `transaction()` hands out a
    session, and the read helpers a route may enrol record the one they were
    given. That is what lets a test assert the fleet listing runs on ONE unit
    of work instead of a connection per Module.

    What it must DO is not written down here. The invariants a route depends on
    — create is idempotent on name, re-archiving keeps the original timestamp,
    reopening a proposal clears the review stamp — live in
    test_db_contract.py, which runs every one of them against this class AND
    against the real `maestro.db` on a live database. Comments claiming to
    mirror the real helper are what let the two drift apart (#135); if you
    change behaviour here, change it there.
    """

    def __init__(self, module_rows=None, proposal_rows=None, event_rows=None):
        # Unit-of-work bookkeeping: every scope opened, and (helper, session)
        # for every enrolled call.
        self.sessions: list[str] = []
        self.session_calls: list[tuple[str, object]] = []
        self._modules = {r["id"]: r for r in (module_rows or [])}
        self._proposals: dict[int, dict] = {}
        self._events: list[dict] = []
        self._proposal_counter = 10
        self._event_counter = 100
        self._snapshot_counter = 1000
        self.update_proposal_calls: list[dict] = []

        # memory read-surface fixtures + call recorders (U-14)
        self.memory_recent_rows: list[dict] = []
        self.memory_search_rows: list[dict] = []
        self.memory_fts_rows: list[dict] = []
        self.memory_recent_calls: list[dict] = []
        self.memory_search_calls: list[dict] = []
        self.memory_fts_calls: list[dict] = []
        self.memory_touch_calls: list[tuple] = []

        # global operator context (U-20b)
        self.global_context = ""

        # pre-seed proposals
        for p in (proposal_rows or []):
            self._proposals[p["id"]] = p

    @contextlib.contextmanager
    def transaction(self):
        """One scope, one session handed to every helper enrolled in it.

        Stand-in for `maestro.db.transaction`: the writes below join it via
        `session=`, and recording each scope is what lets the fleet-listing
        tests assert the whole board shares one unit of work. No isolation is
        modelled — the atomicity of the Apply group is asserted in
        test_module_agent.py, against a real database.
        """
        session = f"session-{len(self.sessions) + 1}"
        self.sessions.append(session)
        yield session

    def get_global_context(self, *, session=None):
        return self.global_context

    def set_global_context(self, content, *, session=None):
        self.global_context = content
        return content

    def list_modules(self, include_archived=False, *, session=None):
        self.session_calls.append(("list_modules", session))
        rows = list(self._modules.values())
        if include_archived:
            return rows
        return [r for r in rows if r.get("archived_at") is None]

    def list_archived_modules(self, *, session=None):
        self.session_calls.append(("list_archived_modules", session))
        return [r for r in self._modules.values() if r.get("archived_at") is not None]

    def set_module_archived(self, module_id, archived, *, session=None):
        row = self._modules.get(module_id)
        if row is None:
            return None
        if archived:
            if row.get("archived_at") is None:
                row["archived_at"] = "2026-07-19T00:00:00+00:00"
        else:
            row["archived_at"] = None
        return row

    def get_module(self, module_id, *, session=None):
        return self._modules.get(module_id)

    def get_module_by_name(self, name, *, session=None):
        for row in self._modules.values():
            if row.get("name") == name:
                return row
        return None

    def create_module(self, *, name, engine_adapter, runnable_ref, composer_name,
                      compute_config=None, channels=None, apply_zone="yellow",
                      secret_handle=None, engine_workspace=None, session=None):
        existing = self.get_module_by_name(name)
        if existing is not None:
            return existing
        self._module_counter = getattr(self, "_module_counter", 500) + 1
        row = {
            "id": self._module_counter,
            "name": name,
            "engine_adapter": engine_adapter,
            "runnable_ref": runnable_ref,
            "composer_name": composer_name,
            "compute_config": compute_config or {},
            "channels": channels or {},
            "apply_zone": apply_zone,
            "secret_handle": secret_handle,
            "engine_workspace": engine_workspace,
            "agent_state": {},
            "created_at": None,
            "updated_at": None,
        }
        self._modules[row["id"]] = row
        self.create_module_calls = getattr(self, "create_module_calls", [])
        self.create_module_calls.append(dict(row))
        return row

    def update_module(self, module_id, *, session=None, **fields):
        self.update_module_calls = getattr(self, "update_module_calls", [])
        self.update_module_calls.append({"module_id": module_id, **fields})
        row = self._modules.get(module_id)
        if row is None:
            return None
        row.update(fields)
        return row

    def list_events(self, module_id, kind=None, limit=50, include_telemetry=False,
                    *, session=None):
        rows = [e for e in self._events if e["module_id"] == module_id]
        if kind:
            rows = [e for e in rows if e["kind"] == kind]
        if not include_telemetry:
            rows = [e for e in rows if not (e.get("payload") or {}).get("llm_call")]
        return rows[:limit]

    def list_proposals(self, module_id, status=None, limit=20, *, session=None):
        self.session_calls.append(("list_proposals", session))
        rows = [p for p in self._proposals.values() if p["module_id"] == module_id]
        if status:
            rows = [p for p in rows if p.get("status") == status]
        return rows[:limit]

    def get_proposal(self, proposal_id, *, session=None):
        return self._proposals.get(proposal_id)

    #: What the real UPDATE stamps, per status. NOW() is a fixed string here —
    #: the contract asserts a stamp is present or cleared, never its value.
    _STAMPED_AT = "2026-07-19T00:00:00+00:00"

    def update_proposal_status(self, proposal_id, status, *, expected=None,
                               applied_version=None, session=None):
        if status not in PROPOSAL_STATUSES:
            raise ValueError(f"unknown proposal status {status!r}")
        self.update_proposal_calls.append({"proposal_id": proposal_id, "status": status,
                                           "applied_version": applied_version})
        row = self._proposals.get(proposal_id)
        if row is None or (expected is not None and row["status"] not in expected):
            return False
        row["status"] = status
        if status in ("approved", "rejected"):
            row["reviewed_at"] = self._STAMPED_AT
        elif status == "applied":
            row["applied_at"] = self._STAMPED_AT
            if applied_version is not None:
                row["applied_version"] = applied_version
        elif status == "pending":
            row["reviewed_at"] = None
        return True

    def append_event(self, *, module_id, kind, payload=None, summary=None, session=None):
        self._event_counter += 1
        row = {"id": self._event_counter, "module_id": module_id, "kind": kind, "summary": summary,
               "payload": payload, "created_at": None}
        self._events.append(row)
        return row

    def insert_proposal(self, *, module_id, diff, rationale, confidence,
                        event_id=None, new_content=None, base_version=None,
                        impact=None, impact_reasons=None, impact_verdict=None,
                        session=None):
        self._proposal_counter += 1
        row = {
            "id": self._proposal_counter,
            "module_id": module_id,
            "diff": diff,
            "rationale": rationale,
            "confidence": confidence,
            "status": "pending",
            "event_id": event_id,
            "new_content": new_content,
            "base_version": base_version,
            "impact": impact,
            "impact_reasons": impact_reasons,
            "impact_verdict": impact_verdict,
            "applied_version": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        self._proposals[row["id"]] = row
        return row

    def snapshot_before_apply(self, *, module_id, proposal_id, source,
                               engine_adapter, runnable_ref,
                               language=None, schema=None, version=None,
                               session=None):
        self._snapshot_counter += 1
        return {"id": self._snapshot_counter, "module_id": module_id,
                "source": source, "runnable_ref": runnable_ref,
                "language": language, "schema": schema, "version": version}

    def fetch_snapshot_for_rollback(self, proposal_id, *, session=None):
        return {"id": 1, "source": "print('original')", "runnable_ref": "u/test/script",
                "language": "python3", "schema": None, "version": "v0"}

    def memory_search(self, *, module_id, embedding, k=10, session=None):
        self.memory_search_calls.append({"module_id": module_id, "embedding": embedding, "k": k})
        return list(self.memory_search_rows)

    def memory_fts(self, *, module_id, query, k=10, session=None):
        self.memory_fts_calls.append({"module_id": module_id, "query": query, "k": k})
        return list(self.memory_fts_rows)

    def memory_recent(self, *, module_id, limit=20, session=None):
        self.memory_recent_calls.append({"module_id": module_id, "limit": limit})
        return list(self.memory_recent_rows)

    def memory_touch_recall(self, module_id, ids, *, session=None):
        self.memory_touch_calls.append((module_id, ids))

    def memory_upsert(self, *, module_id, kind, content, embedding, session=None):
        pass


class FakeRegistry:
    """Minimal registry that holds pre-built agents.

    Set `.db = <FakeDb>` (see `_build_app(reload_from_db=True)`) to make
    `reload()` behave like the real loader: rebuild the agent set from the db's
    module rows (stub agents), so tests can prove a POSTed Module's agent
    becomes loadable without a restart.
    """

    def __init__(self, agents: list):
        self._by_id = {a.module_id: a for a in agents}
        self._by_runnable = {(a.engine_adapter_name, a.runnable_ref): a for a in agents}
        self._by_name = {a.name: a for a in agents}
        self.db = None
        self.reload_calls = 0

    def get_by_module_id(self, mid):
        return self._by_id.get(mid)

    def get_by_runnable(self, engine, ref, workspace=None):
        return self._by_runnable.get((engine, ref))

    def get_by_name(self, name):
        return self._by_name.get(name)

    def all(self):
        return list(self._by_id.values())

    def load(self):
        return len(self._by_id)

    def reload(self):
        self.reload_calls += 1
        if self.db is not None:
            # Real-loader behavior: rebuild from module rows (keep any real
            # pre-built agent, stub the rest) so a just-created Module's agent
            # resolves immediately.
            for row in self.db.list_modules():
                if row["id"] not in self._by_id:
                    agent = _StubAgent(row)
                    self._by_id[agent.module_id] = agent
                    self._by_name[agent.name] = agent
                    self._by_runnable[(agent.engine_adapter_name, agent.runnable_ref)] = agent
        return len(self._by_id)

    def __len__(self):
        return len(self._by_id)


async def _direct_run_db(fn, *args, **kwargs):
    """Run sync db calls directly (no to_thread) for deterministic tests."""
    return fn(*args, **kwargs)


def _make_agent_and_recording(apply_zone="yellow", module_id=1, adapter=None, db=None):
    """Build a real ModuleAgent wrapped in RecordingAgent.

    `db` lets the caller hand the agent the SAME FakeDb the host will read
    from — needed whenever a test asserts on what the agent persisted.
    """
    _adapter = adapter or FakeAdapter()
    module = _make_module_row(module_id=module_id, apply_zone=apply_zone)
    db = db if db is not None else FakeDb(module_rows=[module])
    real_agent = ModuleAgent(
        module=module,
        adapter=_adapter,
        compute=FakeCompute(),
        db=db,
        embed=_fake_embed,
    )
    recording = RecordingAgent(real_agent)
    return recording, _adapter, db


def _build_app(agents, module_rows=None, proposal_rows=None, hub=None, fq=None,
               adapter_factory=None, reload_from_db=False, memory_embed=None,
               db=None):
    """Build a TestClient-ready app with the given pre-built agents.

    `adapter_factory` defaults to a FakeAdapterFactory (control-plane routes
    work out of the box); `reload_from_db=True` makes the fake registry's
    reload() rebuild from the fake db like the real loader. `memory_embed`
    defaults to a fake embedder so the memory endpoint never needs Ollama.

    `db` shares ONE FakeDb between the host and a real agent behind it (in
    production both hold the same `maestro.db`), so a write the agent makes is
    visible to the host's reads. Tests that only exercise the host's own
    queries can leave it to the default.
    """
    hub = hub or EventHub()
    if db is None:
        db = FakeDb(module_rows=module_rows or [], proposal_rows=proposal_rows or [])

    registry = FakeRegistry(agents)
    if reload_from_db:
        registry.db = db
    deps = HostDeps(
        db=db,
        registry=registry,
        hub=hub,
        poller=None,
        fq=fq if fq is not None else FakeFq(),
        run_db=_direct_run_db,
        adapter_factory=adapter_factory if adapter_factory is not None else FakeAdapterFactory(),
        memory_embed=memory_embed if memory_embed is not None else _fake_embed,
    )
    app = create_app(deps)
    return TestClient(app, raise_server_exceptions=False), db, hub


# ============================================================================ #
# Health
# ============================================================================ #

class TestHealth:

    def test_health_returns_ok(self):
        client, _, _ = _build_app(agents=[])
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_health_reports_schema_unchecked_when_no_guard_is_wired(self):
        # No schema_check injected: /health says so rather than claiming a
        # version it never read.
        client, _, _ = _build_app(agents=[])
        schema = client.get("/health").json()["schema"]
        assert schema["status"] == "unchecked"
        assert schema["applied"] is None


class TestHealthSchemaBlock:
    """#145 — the applied schema version rides on /health, and a mismatch is
    not allowed to sit behind a green `ok`."""

    def _client(self, state, schema_status=None):
        registry = FakeRegistry([])
        deps = HostDeps(
            db=FakeDb(),
            registry=registry,
            hub=EventHub(),
            poller=None,
            fq=FakeFq(),
            run_db=_direct_run_db,
            schema_check=lambda: state,
            schema_status=schema_status,
        )
        return TestClient(create_app(deps), raise_server_exceptions=False)

    def test_startup_check_result_is_surfaced_on_health(self):
        state = schema_guard.SchemaState(
            status="ok", applied="012", expected="012", detail="schema up to date",
        )
        with self._client(state) as client:
            body = client.get("/health").json()
        assert body["ok"] is True
        assert body["schema"]["applied"] == "012"
        assert body["schema"]["expected"] == "012"

    def test_mismatch_makes_health_not_ok(self):
        state = schema_guard.SchemaState(
            status="ahead", applied="013", expected="012", ahead=("013",),
            detail="database is AHEAD of the code",
        )
        with self._client(state) as client:
            body = client.get("/health").json()
        assert body["ok"] is False, "a green /health must not coexist with schema drift"
        assert body["schema"]["status"] == "ahead"
        assert body["schema"]["ahead"] == ["013"]

    def test_health_re_reads_the_schema_state_after_the_ttl(self, monkeypatch):
        # The drift this guards against appears WHILE the host runs — another
        # stack migrates the database under a long-lived process. A boot-time
        # snapshot would never report it.
        booted = schema_guard.SchemaState(status="ok", applied="012", expected="012")
        moved = schema_guard.SchemaState(
            status="ahead", applied="013", expected="012", ahead=("013",),
        )
        reads = []

        def _status():
            reads.append(1)
            return moved

        with self._client(booted, schema_status=_status) as client:
            # Inside the TTL the startup read stands — no extra DB round trip.
            assert client.get("/health").json()["schema"]["applied"] == "012"
            assert reads == []

            monkeypatch.setattr(app_mod, "_SCHEMA_REFRESH_S", 0.0)  # TTL expired
            body = client.get("/health").json()

        assert reads == [1]
        assert body["schema"]["status"] == "ahead"
        assert body["ok"] is False

    def test_health_keeps_the_last_state_when_the_refresh_fails(self, monkeypatch):
        booted = schema_guard.SchemaState(status="ok", applied="012", expected="012")

        def _status():
            raise RuntimeError("database went away")

        with self._client(booted, schema_status=_status) as client:
            monkeypatch.setattr(app_mod, "_SCHEMA_REFRESH_S", 0.0)  # TTL expired
            r = client.get("/health")

        assert r.status_code == 200, "a failed refresh must not 500 /health"
        assert r.json()["schema"]["applied"] == "012"


class TestStartupSchemaGuard:
    """The guard runs at startup, before anything else touches the schema."""

    def _deps(self, schema_check, registry=None):
        return HostDeps(
            db=FakeDb(),
            registry=registry if registry is not None else FakeRegistry([]),
            hub=EventHub(),
            poller=None,
            fq=FakeFq(),
            run_db=_direct_run_db,
            schema_check=schema_check,
        )

    def test_check_runs_once_on_startup(self):
        calls = []
        state = schema_guard.SchemaState(status="ok", applied="012", expected="012")
        app = create_app(self._deps(lambda: (calls.append(1), state)[1]))

        assert calls == [], "the guard must not run at app-build time"
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/health")
        assert calls == [1]

    def test_mismatch_aborts_startup(self):
        def _refuse():
            raise schema_guard.SchemaMismatch("database is BEHIND the code")

        app = create_app(self._deps(_refuse))
        with pytest.raises(schema_guard.SchemaMismatch):
            with TestClient(app, raise_server_exceptions=False):
                pass  # pragma: no cover — startup never completes

    def test_refusal_happens_before_agents_are_loaded(self):
        # Loading agents queries the very tables that may be missing; a
        # confusing psycopg2 error there is exactly what the guard replaces.
        class _RecordingRegistry(FakeRegistry):
            loaded = False

            def load(self):
                type(self).loaded = True
                return 0

        def _refuse():
            raise schema_guard.SchemaMismatch("database is BEHIND the code")

        app = create_app(self._deps(_refuse, registry=_RecordingRegistry([])))
        with pytest.raises(schema_guard.SchemaMismatch):
            with TestClient(app, raise_server_exceptions=False):
                pass  # pragma: no cover
        assert _RecordingRegistry.loaded is False


# ============================================================================ #
# THE GATE — §5 §6
# ============================================================================ #

class TestGateYellowWebhook:
    """Gate test 1: Yellow Module webhook -> queued, NO write."""

    def test_yellow_webhook_returns_queued_status(self):
        recording, adapter, db = _make_agent_and_recording(apply_zone="yellow")
        fq = FakeFq()
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            fq=fq,
        )
        payload = {
            "path": "u/test/script",
            "job_id": "j1",
            "error": "NullPointerException",
        }
        r = client.post("/module/failure", json=payload)
        # New contract: webhook ENQUEUES durably and returns 202 immediately.
        assert r.status_code == 202
        data = r.json()
        assert data["queued"] is True, (
            f"Yellow Module webhook must enqueue and return queued=True, got: {data!r}"
        )
        # THE CORE GATE ASSERTION: webhook never inline-handled, never wrote to engine.
        assert len(adapter.write_calls) == 0, (
            "write_source must NEVER be called at webhook ingest time — gate preserved"
        )
        assert len(fq.enqueue_calls) == 1, "failure must be durably enqueued"

    def test_yellow_webhook_write_source_never_called(self):
        """write_source must NEVER be called for a yellow Module webhook."""
        recording, adapter, db = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
        )
        payload = {"path": "u/test/script", "job_id": "j1", "error": "err"}
        client.post("/module/failure", json=payload)

        assert len(adapter.write_calls) == 0, (
            f"write_source was called {len(adapter.write_calls)} times on a yellow webhook — "
            f"gate must prevent ALL writes before explicit approval"
        )

    def test_yellow_webhook_apply_never_called_with_approved_true(self):
        """agent.apply must NEVER be called with approved=True on a yellow webhook."""
        recording, adapter, db = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
        )
        payload = {"path": "u/test/script", "job_id": "j1", "error": "err"}
        client.post("/module/failure", json=payload)

        approved_calls = [c for c in recording.apply_calls if c["approved"] is True]
        assert len(approved_calls) == 0, (
            f"agent.apply was called with approved=True {len(approved_calls)} times on a "
            f"yellow webhook — the gate must never auto-approve"
        )

    def test_yellow_webhook_apply_outcome_is_queued_not_applied(self):
        """The webhook ENQUEUES durably — it never inline-applies, never calls agent.apply.

        Under the new durable-queue contract (Step 3.5) the webhook path is ingest-only:
        it ENQUEUES and returns 202 immediately. apply() is called only by the Drainer,
        after the row is claimed. The gate invariant is preserved: no write ever happens
        as a side-effect of the webhook.
        """
        recording, adapter, db = _make_agent_and_recording(apply_zone="yellow")
        fq = FakeFq()
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            fq=fq,
        )
        payload = {"path": "u/test/script", "job_id": "j1", "error": "err"}
        r = client.post("/module/failure", json=payload)

        # Webhook must acknowledge receipt durably — 202 queued.
        assert r.status_code == 202
        assert r.json()["queued"] is True
        # GATE INVARIANT: the webhook NEVER calls agent.apply and NEVER calls write_source.
        assert len(recording.apply_calls) == 0, (
            "Webhook must not call agent.apply — handling is the Drainer's job"
        )
        assert len(adapter.write_calls) == 0, (
            "Webhook must not call write_source — no engine write at ingest time"
        )
        # Durability: event is stored.
        assert len(fq.enqueue_calls) == 1


class TestGateApprove:
    """Gate test 2: POST /proposals/{id}/approve -> apply(approved=True) called once."""

    def test_approve_calls_agent_apply_with_approved_true(self):
        recording, adapter, db_agent = _make_agent_and_recording(apply_zone="yellow")

        # Pre-seed a pending proposal in the db
        proposal_row = {
            "id": 5,
            "module_id": 1,
            "diff": "--- a\n+++ b\n",
            "rationale": "fix the bug",
            "confidence": 0.85,
            "status": "pending",
            "base_version": "v-propose",
            "new_content": "print('fixed')",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, db, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/5/approve")
        assert r.status_code == 200

        # THE CORE GATE ASSERTION: apply called with approved=True exactly once
        approved_calls = [c for c in recording.apply_calls if c["approved"] is True]
        assert len(approved_calls) == 1, (
            f"Expected agent.apply(approved=True) called exactly once, got {len(approved_calls)}"
        )

    def test_approve_triggers_write(self):
        """Approving a proposal must cause write_source to be called."""
        recording, adapter, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 7,
            "module_id": 1,
            "diff": "--- a\n+++ b\n",
            "rationale": "fix",
            "confidence": 0.9,
            "status": "pending",
            "base_version": "v-propose",
            "new_content": "print('fixed')",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, db, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        client.post("/proposals/7/approve")
        assert len(adapter.write_calls) == 1, (
            "write_source must be called exactly once when a proposal is approved"
        )

    def test_approve_missing_proposal_returns_404(self):
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
        )
        r = client.post("/proposals/9999/approve")
        assert r.status_code == 404

    def test_approve_rejected_proposal_returns_409(self):
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 8,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "rejected",  # already rejected
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/8/approve")
        assert r.status_code == 409


class TestGateReject:
    """Gate test 3: POST /proposals/{id}/reject -> marked rejected, NO write."""

    def test_reject_marks_proposal_rejected(self):
        recording, adapter, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 10,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "pending",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, db, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/10/reject")
        assert r.status_code == 200
        assert r.json()["status"] == "rejected"

        # Verify db.update_proposal_status was called with "rejected"
        rejected_calls = [c for c in db.update_proposal_calls if c["status"] == "rejected"]
        assert len(rejected_calls) >= 1

    def test_reject_write_source_never_called(self):
        """Rejecting a proposal must NEVER call write_source."""
        recording, adapter, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 11,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "pending",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        client.post("/proposals/11/reject")
        assert len(adapter.write_calls) == 0, (
            "write_source must NOT be called when a proposal is rejected"
        )

    def test_reject_apply_never_called(self):
        """Rejecting must not call agent.apply at all."""
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 12,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "pending",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        client.post("/proposals/12/reject")
        assert len(recording.apply_calls) == 0

    def test_reject_missing_proposal_returns_404(self):
        recording, _, _ = _make_agent_and_recording()
        client, _, _ = _build_app(agents=[recording])
        r = client.post("/proposals/9999/reject")
        assert r.status_code == 404


class TestGateRollback:
    """Gate test 4: POST /proposals/{id}/rollback -> agent.rollback called, restores snapshot."""

    def test_rollback_calls_agent_rollback(self):
        recording, adapter, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal_row = {
            "id": 20,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "applied",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/20/rollback")
        assert r.status_code == 200

        assert len(recording.rollback_calls) == 1
        assert recording.rollback_calls[0] == 20

    def test_rollback_restores_write(self):
        """Rollback causes write_source to be called when live content differs from snapshot."""
        # Adapter returns MODIFIED content so live != snapshot → idempotency guard does not fire.
        class ModifiedAdapter(FakeAdapter):
            async def get_source(self, runnable):
                return Source(runnable_ref=runnable.ref, content="print('modified')", version="v1")

        adapter = ModifiedAdapter()
        module = _make_module_row(apply_zone="yellow")
        proposal_row = {
            "id": 21,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "applied",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
            "applied_version": None,
        }
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module,
            adapter=adapter,
            compute=FakeCompute(),
            db=db,
            embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[module],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/21/rollback")
        assert r.status_code == 200
        # write_source must have been called to restore the snapshot
        assert len(adapter.write_calls) >= 1

    def test_rollback_idempotent_when_live_matches_snapshot(self):
        """Rollback is a no-op (no write) when live content already equals the snapshot."""
        # FakeAdapter.get_source returns "print('original')" which matches fetch_snapshot_for_rollback
        module = _make_module_row(apply_zone="yellow")
        proposal_row = {
            "id": 22,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "applied",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
            "applied_version": None,
        }
        adapter = FakeAdapter()
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module,
            adapter=adapter,
            compute=FakeCompute(),
            db=db,
            embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[module],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/22/rollback")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "no_op"
        # No write should have occurred
        assert len(adapter.write_calls) == 0

    def test_rollback_conflict_when_live_version_drifted(self):
        """Rollback returns conflict when live.version != applied_version (no force)."""
        class DriftedAdapter(FakeAdapter):
            async def get_source(self, runnable):
                # version "v-newer" != applied_version "v1" in proposal row
                return Source(runnable_ref=runnable.ref, content="print('drifted')", version="v-newer")

        module = _make_module_row(apply_zone="yellow")
        proposal_row = {
            "id": 23,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "applied",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
            "applied_version": "v1",  # recorded when apply succeeded
        }
        adapter = DriftedAdapter()
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module,
            adapter=adapter,
            compute=FakeCompute(),
            db=db,
            embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[module],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/23/rollback")
        assert r.status_code == 409
        data = r.json()
        assert data["status"] == "conflict"
        assert len(adapter.write_calls) == 0

    def test_rollback_force_proceeds_despite_drift(self):
        """force=true causes rollback to proceed even when live.version != applied_version."""
        class DriftedAdapter(FakeAdapter):
            async def get_source(self, runnable):
                return Source(runnable_ref=runnable.ref, content="print('drifted')", version="v-newer")

        module = _make_module_row(apply_zone="yellow")
        proposal_row = {
            "id": 24,
            "module_id": 1,
            "diff": "",
            "rationale": "r",
            "confidence": 0.5,
            "status": "applied",
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
            "applied_version": "v1",
        }
        adapter = DriftedAdapter()
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module,
            adapter=adapter,
            compute=FakeCompute(),
            db=db,
            embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[module],
            proposal_rows=[proposal_row],
        )
        r = client.post("/proposals/24/rollback?force=true&confirm=24")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "applied"
        # Force-rollback must snapshot live state first, then restore snapshot
        assert len(adapter.write_calls) >= 1

    def test_rollback_missing_proposal_returns_404(self):
        recording, _, _ = _make_agent_and_recording()
        client, _, _ = _build_app(agents=[recording])
        r = client.post("/proposals/9999/rollback")
        assert r.status_code == 404


class TestGateColdApproval:
    """Gate test 5: Cold approval reconstruction preserves propose-time base_version anchor."""

    def test_cold_approval_uses_propose_time_base_version(self):
        """Approving in a fresh request reconstructs the artifact from the proposals row.

        The base_version in the row (propose-time anchor) must be passed to write_source,
        NOT a freshly re-read live version. This guards the R1 lost-update fix.
        """
        propose_time_version = "v-propose-time-anchor"
        live_version = "v-live-newer"  # adapter returns this from get_source

        adapter = FakeAdapter()
        # Override get_source to return a DIFFERENT (newer) version than the stored anchor
        # so we can assert the stored anchor (not the live version) is used
        async def _get_source_newer(runnable):
            return Source(runnable_ref=runnable.ref, content="print('live')", version=live_version)

        adapter.get_source = _get_source_newer

        recording, _, _ = _make_agent_and_recording(apply_zone="yellow", adapter=adapter)

        # The proposal row carries the propose-time anchor as base_version
        proposal_row = {
            "id": 30,
            "module_id": 1,
            "diff": "--- a\n+++ b\n",
            "rationale": "fix it",
            "confidence": 0.9,
            "status": "pending",
            "base_version": propose_time_version,  # THE PROPOSE-TIME ANCHOR
            "new_content": "print('fixed')",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        client, db, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal_row],
        )

        r = client.post("/proposals/30/approve")
        assert r.status_code == 200

        # THE CORE ASSERTION: write_source received the propose-time anchor, NOT the live version
        assert len(adapter.write_calls) == 1, "write_source must be called once on approve"
        received = adapter.write_calls[0]
        assert received.base_version == propose_time_version, (
            f"write_source received base_version={received.base_version!r} — "
            f"expected propose-time anchor {propose_time_version!r}, "
            f"live version was {live_version!r}. "
            f"Using the live version would cause a lost-update bug."
        )
        assert received.base_version != live_version, (
            "write_source used the live re-read version as the concurrency anchor — "
            "this is the lost-update bug: the propose-time anchor must be preserved"
        )

    def test_cold_approval_artifact_reconstructed_correctly(self):
        """The cold path rebuilds every field the Apply needs from the row."""
        from orchestrator.agents.module_agent import ProposalArtifact

        row = {
            "id": 50,
            "module_id": 1,
            "diff": "--- a\n+++ b\n@@ line",
            "rationale": "the rationale text",
            "confidence": 0.75,
            "status": "pending",
            "base_version": "v-anchor-123",
            "new_content": "print('new source')",
            "event_id": 7,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }
        artifact = ProposalArtifact.from_row(row)

        assert isinstance(artifact, ProposalArtifact)
        assert artifact.proposal_id == 50
        assert artifact.diff == row["diff"]
        assert artifact.rationale == row["rationale"]
        assert artifact.confidence == 0.75
        assert artifact.base_version == "v-anchor-123"
        assert artifact.new_content == "print('new source')"

    def test_cold_approval_none_confidence_defaults_zero(self):
        row = {
            "id": 51, "module_id": 1,
            "diff": "", "rationale": "", "confidence": None,
            "status": "pending", "base_version": None, "new_content": "",
        }
        artifact = ProposalArtifact.from_row(row)
        assert artifact.confidence == 0.0


# ============================================================================ #
# Unrouted webhook -> clean response (not 500)
# ============================================================================ #

class TestUnroutedWebhook:

    def test_unrouted_webhook_returns_200_not_500(self):
        """Unrouted webhook (no owning Module) is durably stored and returns 202, never 500.

        Step 3.5 hardening: even failures with module_id=None are queued so no
        failure is ever lost — the whole point of the durable queue.
        """
        fq = FakeFq()
        # Empty registry — no agents, so module_id resolves to None
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {
            "path": "u/nobody/script",
            "job_id": "j",
            "error": "crash",
        }
        r = client.post("/module/failure", json=payload)
        # Must not be 500
        assert r.status_code != 500, (
            f"Unrouted webhook must not return 500, got {r.status_code}"
        )
        # New contract: even unrouted failures are durably enqueued → 202
        assert r.status_code == 202, (
            f"Unrouted webhook must return 202 (durably queued), got {r.status_code}"
        )
        # DURABILITY: unrouted failures (module_id=None) must still be stored.
        assert len(fq.enqueue_calls) == 1, (
            "Unrouted failure must be enqueued with module_id=None — never dropped"
        )
        assert fq.enqueue_calls[0]["module_id"] is None

    def test_unrouted_webhook_response_has_queued_true(self):
        """Unrouted webhooks return {queued: true} — enqueued with module_id=None."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {"path": "u/nobody/script", "job_id": "j", "error": "crash"}
        r = client.post("/module/failure", json=payload)
        assert r.status_code == 202
        assert r.json()["queued"] is True


# ============================================================================ #
# Malformed webhook -> 4xx (not 500)
# ============================================================================ #

class TestMalformedWebhook:

    def test_empty_payload_returns_422(self):
        client, _, _ = _build_app(agents=[])
        r = client.post("/module/failure", json={})
        assert r.status_code == 422, (
            f"Empty webhook payload (no path, no module_id) must return 422, got {r.status_code}"
        )

    def test_no_path_no_module_id_returns_4xx(self):
        client, _, _ = _build_app(agents=[])
        payload = {"job_id": "j", "error": "crash"}  # missing path AND module_id
        r = client.post("/module/failure", json=payload)
        assert 400 <= r.status_code < 500, (
            f"Malformed webhook must return 4xx, got {r.status_code}"
        )

    def test_malformed_payload_not_500(self):
        client, _, _ = _build_app(agents=[])
        # Send totally wrong payload — no identifiable fields
        payload = {"unrelated": "junk", "random_key": 123}
        r = client.post("/module/failure", json=payload)
        assert r.status_code != 500


# ============================================================================ #
# Read surface (§7)
# ============================================================================ #

class TestFleetListingUnitOfWork:
    """GET /modules opened one connection for the listing and one MORE per
    Module to ask whether it had a pending proposal (U-133). The board is now
    one unit of work: same connection, same snapshot, same derived statuses."""

    def _fleet(self, rows, agents, proposal_rows=None):
        client, db, _ = _build_app(
            agents=agents, module_rows=rows, proposal_rows=proposal_rows or []
        )
        r = client.get("/modules")
        assert r.status_code == 200
        return r.json(), db

    def test_listing_and_every_status_probe_share_one_unit_of_work(self):
        rows = [_make_module_row(module_id=i, name=f"m{i}") for i in (1, 2, 3)]
        _, db = self._fleet(rows, [_StubAgent(r) for r in rows])

        assert db.sessions == ["session-1"], "one scope for the whole board"
        assert [c[0] for c in db.session_calls] == [
            "list_modules", "list_proposals", "list_proposals", "list_proposals",
        ]
        assert {c[1] for c in db.session_calls} == {"session-1"}, "one connection, not four"

    def test_statuses_still_derive_from_the_pending_probe(self):
        rows = [_make_module_row(module_id=1, name="m1"), _make_module_row(module_id=2, name="m2")]
        body, _ = self._fleet(
            rows,
            [_StubAgent(r) for r in rows],
            proposal_rows=[_ledger_proposal_row(pid=1, status="pending", module_id=1)],
        )

        assert {m["id"]: m["status"] for m in body} == {1: "yellow", 2: "green"}

    def test_the_board_says_what_is_pending_whatever_the_status(self):
        red = _make_module_row(module_id=1, name="red", apply_zone="red")
        idle = _make_module_row(module_id=2, name="idle")
        body, _ = self._fleet(
            [red, idle],
            [_StubAgent(red), _StubAgent(idle)],
            proposal_rows=[
                _ledger_proposal_row(pid=8, status="pending", module_id=1),
                _ledger_proposal_row(pid=7, status="applied", module_id=2),
            ],
        )

        assert [
            (m["status"], m["pending_proposals"], m["pending_proposal_id"]) for m in body
        ] == [("red", 1, 8), ("green", 0, None)]

    def test_the_archived_listing_runs_in_the_same_one_scope(self):
        row = _make_module_row(module_id=1, name="gone")
        row["archived_at"] = "2026-07-19T00:00:00+00:00"
        client, db, _ = _build_app(agents=[], module_rows=[row])

        body = client.get("/modules?archived=true").json()

        assert [m["status"] for m in body] == ["offline"]
        assert db.sessions == ["session-1"]
        assert [c[0] for c in db.session_calls] == ["list_archived_modules", "list_proposals"]


class TestReadSurface:

    def test_list_modules_returns_array(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert len(data) == 1

    def test_list_modules_shape(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules")
        item = r.json()[0]
        for key in ("id", "name", "engine_adapter", "runnable_ref", "apply_zone", "status"):
            assert key in item, f"Missing key {key!r} in module summary"

    def test_get_module_returns_200(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1")
        assert r.status_code == 200

    def test_get_module_missing_returns_404(self):
        client, _, _ = _build_app(agents=[], module_rows=[])
        r = client.get("/modules/9999")
        assert r.status_code == 404

    def test_get_module_includes_recent_events_and_proposals(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1")
        data = r.json()
        assert "recent_events" in data
        assert "recent_proposals" in data

    def test_list_module_events_returns_array(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1/events")
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_list_module_proposals_returns_array(self):
        module = _make_module_row(module_id=1)
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1/proposals")
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_get_proposal_returns_200(self):
        module = _make_module_row(module_id=1)
        proposal = {
            "id": 1, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.5, "status": "pending", "base_version": "v1",
            "new_content": "src", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(agents=[], module_rows=[module], proposal_rows=[proposal])
        r = client.get("/proposals/1")
        assert r.status_code == 200

    def test_get_proposal_includes_new_content(self):
        """GET /proposals/{id} includes new_content for cold-approval reconstruction."""
        module = _make_module_row(module_id=1)
        proposal = {
            "id": 2, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.5, "status": "pending", "base_version": "v-anchor",
            "new_content": "print('proposed source')", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(agents=[], module_rows=[module], proposal_rows=[proposal])
        r = client.get("/proposals/2")
        assert r.json()["new_content"] == "print('proposed source')"

    def test_get_proposal_missing_returns_404(self):
        client, _, _ = _build_app(agents=[])
        r = client.get("/proposals/9999")
        assert r.status_code == 404

    def test_proposal_row_shape(self):
        module = _make_module_row(module_id=1)
        proposal = {
            "id": 3, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.8, "status": "pending", "base_version": None,
            "new_content": "", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(agents=[], module_rows=[module], proposal_rows=[proposal])
        r = client.get("/proposals/3")
        data = r.json()
        for key in ("id", "module_id", "diff", "rationale", "confidence", "status"):
            assert key in data


# ============================================================================ #
# Proposal reopen (U-15 undo-reject) — POST /proposals/{id}/reopen
# ============================================================================ #

def _ledger_proposal_row(pid=40, status="rejected", impact="yellow", module_id=1,
                         base_version=None, impact_reasons=None,
                         impact_verdict=None):
    return {
        "id": pid, "module_id": module_id, "diff": "--- a\n+++ b\n",
        "rationale": "r", "confidence": 0.8, "status": status,
        "base_version": base_version, "new_content": "print('fixed')",
        "event_id": None, "impact": impact,
        "impact_reasons": [] if impact_reasons is None else impact_reasons,
        "impact_verdict": impact_verdict,
        "created_at": None,
        # A rejection stamps reviewed_at — carried here so reopen tests can
        # prove the stamp is CLEARED on the way back to pending.
        "reviewed_at": "2026-07-12T09:00:00Z" if status == "rejected" else None,
        "applied_at": None,
    }


class TestProposalReopen:
    """U-15: nothing an agent proposes is ever destroyed — a rejected proposal
    is a durable ledger entry that can be walked back to pending."""

    def test_reopen_rejected_proposal_returns_pending(self):
        hub = EventHub()
        q = hub.subscribe()
        client, db, _ = _build_app(
            agents=[], module_rows=[_make_module_row()],
            proposal_rows=[_ledger_proposal_row(status="rejected")], hub=hub,
        )
        r = client.post("/proposals/40/reopen")
        assert r.status_code == 200
        assert r.json() == {"proposal_id": 40, "status": "pending"}
        assert db._proposals[40]["status"] == "pending"
        # Review-fix: back-to-pending clears the review stamp — the ledger
        # must never show a pending row that claims to have been reviewed.
        assert db._proposals[40]["reviewed_at"] is None
        # The ledger transition is broadcast so other consoles converge.
        event = q.get_nowait()
        assert event == {"type": "proposal_reopened", "data": {"proposal_id": 40}}

    def test_reopen_non_rejected_proposal_is_409(self):
        for status in ("pending", "approved", "applied", "rolled_back", "conflict"):
            client, db, _ = _build_app(
                agents=[], module_rows=[_make_module_row()],
                proposal_rows=[_ledger_proposal_row(status=status)],
            )
            r = client.post("/proposals/40/reopen")
            assert r.status_code == 409, status
            assert db.update_proposal_calls == []

    def test_reopen_missing_proposal_is_404(self):
        client, _, _ = _build_app(agents=[], module_rows=[_make_module_row()])
        assert client.post("/proposals/999/reopen").status_code == 404

    def test_reopen_writes_nothing_to_engine(self):
        recording, adapter, _ = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording], module_rows=[_make_module_row()],
            proposal_rows=[_ledger_proposal_row(status="rejected")],
        )
        assert client.post("/proposals/40/reopen").status_code == 200
        assert adapter.write_calls == []

    def test_rejected_proposals_listable_for_the_ledger_view(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row()],
            proposal_rows=[
                _ledger_proposal_row(pid=40, status="rejected"),
                _ledger_proposal_row(pid=41, status="pending"),
            ],
        )
        rows = client.get("/modules/1/proposals?status=rejected").json()
        assert [p["id"] for p in rows] == [40]

    def test_reopened_stale_proposal_conflicts_at_apply_gate(self):
        """Acceptance: reviving a drifted proposal can never smuggle a stale
        write — the engine refuses the gate's base_version anchor and the
        outcome is a clean conflict, not an overwrite."""
        from adapters.base import EngineConflict

        class _DriftAdapter(FakeAdapter):
            async def write_source(self, proposal):
                raise EngineConflict(
                    proposal.runnable_ref,
                    base_version=proposal.base_version,
                    engine="fake-engine",
                )

        # One db behind both, as in production: the agent records the conflict
        # and the host reads that same row back.
        db = FakeDb(
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[_ledger_proposal_row(status="rejected", base_version="v-stale")],
        )
        recording, adapter, _ = _make_agent_and_recording(
            apply_zone="yellow", adapter=_DriftAdapter(), db=db,
        )
        client, db, _ = _build_app(agents=[recording], db=db)
        assert client.post("/proposals/40/reopen").status_code == 200
        r = client.post("/proposals/40/approve")
        assert r.status_code == 200
        assert r.json()["status"] == "conflict"
        assert db._proposals[40]["status"] == "conflict"


# ============================================================================ #
# Server-computed effective_zone on proposal payloads (U-15)
# ============================================================================ #

class TestProposalEffectiveZoneWire:
    """The wire reports the zone the gate will ENFORCE — stricter of Module
    ceiling and per-change impact — so the console never recomputes it."""

    def test_list_proposals_impact_pulls_a_green_ceiling_down(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[
                _ledger_proposal_row(pid=50, impact="yellow"),
                _ledger_proposal_row(pid=51, impact="green"),
            ],
        )
        rows = {p["id"]: p for p in client.get("/modules/1/proposals").json()}
        assert rows[50]["effective_zone"] == "yellow"
        assert rows[51]["effective_zone"] == "green"

    def test_get_proposal_ceiling_caps_a_green_impact(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="red")],
            proposal_rows=[_ledger_proposal_row(pid=52, impact="green")],
        )
        assert client.get("/proposals/52").json()["effective_zone"] == "red"

    def test_module_detail_recent_proposals_carry_effective_zone(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[_ledger_proposal_row(pid=53, impact="green")],
        )
        detail = client.get("/modules/1").json()
        assert detail["recent_proposals"][0]["effective_zone"] == "yellow"

    def test_missing_module_falls_back_to_yellow_never_permissive(self):
        client, _, _ = _build_app(
            agents=[],
            proposal_rows=[_ledger_proposal_row(pid=54, impact="green", module_id=99)],
        )
        assert client.get("/proposals/54").json()["effective_zone"] == "yellow"


# ============================================================================ #
# Unassessable vs genuinely-red proposals on the wire (#144)
# ============================================================================ #

class TestProposalUnassessableWire:
    """"I could not assess this" and "I assessed this and it is risky" are
    different facts. Both block; the wire says which one it is so the console
    can stop rendering them identically."""

    def test_unassessable_proposal_is_flagged(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=60, impact="red", impact_reasons=[UNASSESSABLE_EMPTY_DIFF],
                impact_verdict=ImpactVerdict.UNASSESSABLE,
            )],
        )
        row = client.get("/proposals/60").json()
        assert row["unassessable"] is True
        # The zone math is UNTOUCHED — it still blocks.
        assert row["effective_zone"] == "red"

    def test_no_source_read_is_flagged(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=61, impact="red", impact_reasons=[UNASSESSABLE_NO_SOURCE],
                impact_verdict=ImpactVerdict.UNASSESSABLE,
            )],
        )
        assert client.get("/proposals/61").json()["unassessable"] is True

    def test_genuine_red_impact_is_not_flagged(self):
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=62, impact="red",
                impact_reasons=["touches secrets/credentials/permissions/infra"],
                impact_verdict=ImpactVerdict.ASSESSED,
            )],
        )
        row = client.get("/proposals/62").json()
        assert row["unassessable"] is False
        assert row["effective_zone"] == "red"

    def test_a_non_red_impact_is_never_flagged(self):
        """An incoherent row (unassessable reason, non-red impact) must not
        paint an "unassessable" verdict over an applyable proposal."""
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=64, impact="green", impact_reasons=[UNASSESSABLE_NO_SOURCE],
                impact_verdict=ImpactVerdict.UNASSESSABLE,
            )],
        )
        row = client.get("/proposals/64").json()
        assert row["unassessable"] is False
        assert row["effective_zone"] == "green"

    def test_the_reason_prose_alone_does_not_flag_a_row(self):
        """#166: the wire reads the `impact_verdict` tag, never the reason
        strings. A row carrying the #144 prose with no tag — a pre-013 row the
        backfill could not classify, or a hand-written one — is the plain red
        it claims to be."""
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=65, impact="red", impact_reasons=[UNASSESSABLE_EMPTY_DIFF],
                impact_verdict=None,
            )],
        )
        assert client.get("/proposals/65").json()["unassessable"] is False

    def test_the_tag_alone_flags_a_row_whatever_the_prose_says(self):
        """#166, the other half: reword the operator copy freely — the tag is
        what the cockpit's "could not be assessed" affordance hangs on."""
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="green")],
            proposal_rows=[_ledger_proposal_row(
                pid=66, impact="red",
                impact_reasons=["the source could not be read (reworded copy)"],
                impact_verdict=ImpactVerdict.UNASSESSABLE,
            )],
        )
        row = client.get("/proposals/66").json()
        assert row["unassessable"] is True
        assert row["effective_zone"] == "red"  # zone math untouched — it blocks

    def test_field_is_present_on_every_proposal_payload(self):
        """Never null on the wire — the console reads a boolean, not a maybe."""
        client, _, _ = _build_app(
            agents=[], module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[_ledger_proposal_row(pid=63, impact="green")],
        )
        assert client.get("/modules/1/proposals").json()[0]["unassessable"] is False
        assert client.get("/modules/1").json()["recent_proposals"][0]["unassessable"] is False


# ============================================================================ #
# Module memory read surface (U-14) — GET /modules/{id}/memory
# ============================================================================ #

class TestModuleMemory:

    def test_module_memory_endpoint_no_query_lists_recent(self):
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        db.memory_recent_rows = [
            {"id": 7, "kind": "gotcha", "content": "feed times out after 30s",
             "created_at": None, "recall_count": 2, "last_recalled_at": None},
        ]
        r = client.get("/modules/1/memory")
        assert r.status_code == 200
        rows = r.json()
        assert rows == [{
            "id": 7, "kind": "gotcha", "content": "feed times out after 30s",
            "score": None, "created_at": None, "recall_count": 2,
            "last_recalled_at": None,
        }]
        # Scoped to THIS module, no search helpers touched.
        assert db.memory_recent_calls == [{"module_id": 1, "limit": 20}]
        assert db.memory_search_calls == []
        assert db.memory_fts_calls == []

    def test_module_memory_endpoint_query_uses_semantic_search(self):
        module = _make_module_row(module_id=3)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        db.memory_search_rows = [{"id": 9, "kind": "fact", "content": "c", "sim": 0.91}]
        r = client.get("/modules/3/memory?query=timeout&limit=5")
        assert r.status_code == 200
        rows = r.json()
        assert rows[0]["id"] == 9
        assert rows[0]["score"] == pytest.approx(0.91)
        # The embedded query vector went to memory_search, scoped to module 3.
        assert len(db.memory_search_calls) == 1
        call = db.memory_search_calls[0]
        assert call["module_id"] == 3
        assert call["k"] == 5
        assert call["embedding"] == _fake_embed("timeout", "query")
        assert db.memory_recent_calls == []

    def test_module_memory_endpoint_falls_back_to_fts_when_embed_fails(self):
        def broken_embed(text, mode):
            raise RuntimeError("http://ollama.internal:11434 unreachable")

        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module], memory_embed=broken_embed)
        db.memory_fts_rows = [{"id": 4, "kind": "episode", "content": "c", "rank": 0.5}]
        r = client.get("/modules/1/memory?query=smtp")
        assert r.status_code == 200
        assert r.json()[0]["score"] == pytest.approx(0.5)
        assert db.memory_fts_calls == [{"module_id": 1, "query": "smtp", "k": 20}]
        assert db.memory_search_calls == []

    def test_module_memory_endpoint_never_bumps_recall_stats(self):
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        db.memory_search_rows = [{"id": 9, "kind": "fact", "content": "c", "sim": 0.9}]
        assert client.get("/modules/1/memory").status_code == 200
        assert client.get("/modules/1/memory?query=x").status_code == 200
        # Operator browsing must not distort the agent's recall signal.
        assert db.memory_touch_calls == []

    def test_module_memory_endpoint_blank_query_is_recent_listing(self):
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1/memory?query=%20%20")
        assert r.status_code == 200
        assert db.memory_recent_calls == [{"module_id": 1, "limit": 20}]
        assert db.memory_search_calls == []

    def test_module_memory_endpoint_clamps_limit(self):
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        assert client.get("/modules/1/memory?limit=5000").status_code == 200
        assert client.get("/modules/1/memory?limit=0").status_code == 200
        assert [c["limit"] for c in db.memory_recent_calls] == [100, 1]

    def test_module_memory_endpoint_search_db_fault_is_not_masked_as_fts(self):
        # Review fix: only an EMBED failure degrades to FTS. A memory_search
        # fault (bad vector dim, db error) must surface as a 500, not silently
        # downgrade semantic search under a log line blaming the embedder.
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        db.memory_search = lambda **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        r = client.get("/modules/1/memory?query=x")
        assert r.status_code == 500
        assert db.memory_fts_calls == []

    def test_module_memory_endpoint_rejects_oversized_query(self):
        module = _make_module_row(module_id=1)
        client, db, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1/memory", params={"query": "x" * 2001})
        assert r.status_code == 422
        assert db.memory_search_calls == []
        assert db.memory_fts_calls == []

    def test_module_memory_endpoint_unknown_module_returns_empty(self):
        # Same cheap semantics as /events and /proposals: no 404 round-trip,
        # an unknown module just has no memory rows.
        client, db, _ = _build_app(agents=[])
        r = client.get("/modules/999/memory")
        assert r.status_code == 200
        assert r.json() == []


# ============================================================================ #
# Module status derivation
# ============================================================================ #

class TestModuleStatusDerivation:

    def test_offline_when_agent_not_loaded(self):
        module = _make_module_row(module_id=1)
        # No agents in registry -> agent_loaded=False -> status=offline
        client, _, _ = _build_app(agents=[], module_rows=[module])
        r = client.get("/modules/1")
        assert r.json()["status"] == "offline"

    def test_green_when_agent_loaded_no_pending(self):
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
        )
        r = client.get("/modules/1")
        # No pending proposals -> green
        assert r.json()["status"] == "green"

    def test_yellow_when_pending_proposal_exists(self):
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal = {
            "id": 99, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.5, "status": "pending", "base_version": None,
            "new_content": "", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal],
        )
        r = client.get("/modules/1")
        assert r.json()["status"] == "yellow"

    def test_red_when_apply_zone_is_red(self):
        recording, _, _ = _make_agent_and_recording(apply_zone="red")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="red")],
        )
        r = client.get("/modules/1")
        assert r.json()["status"] == "red"


# ============================================================================ #
# Admin reload
# ============================================================================ #

class TestAdminReload:

    def test_reload_returns_agent_count(self):
        recording, _, _ = _make_agent_and_recording()
        # Use real AgentRegistry with a FakeDb to test reload actually calls registry

        class FakeAdapterFactory2:
            def for_module(self, m):
                return FakeAdapter()

        db = FakeDb(module_rows=[_make_module_row()])

        class TestableRegistry(FakeRegistry):
            def __init__(self, agents):
                super().__init__(agents)
                self.reload_count = 0

            def reload(self):
                self.reload_count += 1
                return len(self._by_id)

            def load(self):
                return len(self._by_id)

        registry = TestableRegistry([recording])
        hub = EventHub()
        deps = HostDeps(
            db=db,
            registry=registry,
            hub=hub,
            poller=None,
            run_db=_direct_run_db,
        )
        app = create_app(deps)
        client = TestClient(app, raise_server_exceptions=False)

        r = client.post("/admin/reload")
        assert r.status_code == 200
        data = r.json()
        assert "agents" in data
        assert data["agents"] == 1
        assert registry.reload_count == 1

    def test_reload_broadcasts_event(self):
        hub = EventHub()
        q = hub.subscribe()

        recording, _, _ = _make_agent_and_recording()

        class TestableRegistry(FakeRegistry):
            def reload(self):
                return len(self._by_id)
            def load(self):
                return len(self._by_id)

        registry = TestableRegistry([recording])
        db = FakeDb(module_rows=[_make_module_row()])
        deps = HostDeps(
            db=db, registry=registry, hub=hub, poller=None, run_db=_direct_run_db
        )
        app = create_app(deps)
        client = TestClient(app, raise_server_exceptions=False)

        client.post("/admin/reload")

        # Check broadcast was sent
        try:
            event = q.get_nowait()
            assert event["type"] == "registry_reloaded"
        except asyncio.QueueEmpty:
            pytest.fail("No broadcast event sent after reload")


# ============================================================================ #
# Propose-only engine (no write_source) -> Apply blocked, not crashed
# ============================================================================ #

class TestProposeOnlyModuleWebhook:

    def test_propose_only_module_webhook_blocked_not_500(self):
        """Webhook for a propose-only adapter enqueues durably (202), never crashes.

        The blocking-at-apply concern is now the Drainer's problem — the webhook
        path is ingest-only and must never fail because of adapter capabilities.
        """
        po_adapter = ProposeOnlyAdapter()
        module = _make_module_row(apply_zone="yellow")
        real_agent = ModuleAgent(
            module=module,
            adapter=po_adapter,
            compute=FakeCompute(),
            db=FakeDb(module_rows=[module]),
            embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        fq = FakeFq()

        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[module],
            fq=fq,
        )
        payload = {"path": "u/test/script", "job_id": "j1", "error": "crash"}
        r = client.post("/module/failure", json=payload)

        # Ingest must succeed (202) regardless of adapter capabilities.
        assert r.status_code == 202, (
            f"Webhook for propose-only module must return 202 (queued), got {r.status_code}"
        )
        assert r.json()["queued"] is True
        # Webhook never calls agent methods — no write, no apply.
        assert len(recording.apply_calls) == 0
        assert len(fq.enqueue_calls) == 1


# ============================================================================ #
# EventHub broadcast on webhook handled
# ============================================================================ #

class TestEventHubBroadcast:

    def test_webhook_does_not_broadcast_failure_handled(self):
        """Webhook must NOT broadcast 'failure_handled' — that is the Drainer's job.

        Step 3.5 contract: the webhook ENQUEUES only. The 'failure_handled'
        broadcast is emitted by the Drainer after it successfully processes the
        row. Asserting the webhook does NOT emit it protects the separation of
        concerns; the Drainer test covers the positive broadcast path.
        """
        hub = EventHub()
        q = hub.subscribe()

        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            hub=hub,
        )

        payload = {"path": "u/test/script", "job_id": "j1", "error": "err"}
        client.post("/module/failure", json=payload)

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "failure_handled" not in types, (
            "Webhook must NOT broadcast 'failure_handled' — that is the Drainer's job. "
            f"Got broadcasts: {types!r}"
        )

    def test_approve_broadcasts_proposal_applied(self):
        hub = EventHub()
        q = hub.subscribe()

        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal = {
            "id": 40, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.8, "status": "pending", "base_version": "v1",
            "new_content": "src", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal],
            hub=hub,
        )

        client.post("/proposals/40/approve")

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "proposal_applied" in types

    def test_reject_broadcasts_proposal_rejected(self):
        hub = EventHub()
        q = hub.subscribe()

        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        proposal = {
            "id": 41, "module_id": 1, "diff": "d", "rationale": "r",
            "confidence": 0.8, "status": "pending", "base_version": None,
            "new_content": "", "event_id": None,
            "created_at": None, "reviewed_at": None, "applied_at": None,
        }
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            proposal_rows=[proposal],
            hub=hub,
        )

        client.post("/proposals/41/reject")

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass

        types = [e["type"] for e in events]
        assert "proposal_rejected" in types


# ============================================================================ #
# Fix 1: lifespan shutdown closes adapters
# ============================================================================ #

class _ClosingFakeRegistry(FakeRegistry):
    """FakeRegistry that records aclose() calls and tracks closure state."""

    def __init__(self, agents):
        super().__init__(agents)
        self.aclose_calls = 0
        self._closed = False

    async def aclose(self):
        self.aclose_calls += 1
        self._closed = True


class _NoAcloseFakeRegistry(FakeRegistry):
    """FakeRegistry with NO aclose attribute — tests the getattr guard."""

    # Deliberately no aclose method.


def _build_app_with_registry(registry, module_rows=None, proposal_rows=None, hub=None):
    """Build a TestClient-ready app with an explicit pre-built registry."""
    hub = hub or EventHub()
    db = FakeDb(module_rows=module_rows or [], proposal_rows=proposal_rows or [])
    deps = HostDeps(
        db=db,
        registry=registry,
        hub=hub,
        poller=None,
        fq=FakeFq(),
        run_db=_direct_run_db,
    )
    app = create_app(deps)
    return app, db, hub


class TestLifespanShutdownClosesAdapters:
    """Fix 1: exiting the app lifespan calls registry.aclose() and clears the cache."""

    def test_registry_aclose_called_on_context_exit(self):
        """Exiting the TestClient context manager triggers lifespan shutdown,
        which must call registry.aclose() exactly once."""
        recording, _, _ = _make_agent_and_recording()
        registry = _ClosingFakeRegistry([recording])
        app, _, _ = _build_app_with_registry(registry)

        with TestClient(app, raise_server_exceptions=False):
            assert registry.aclose_calls == 0, "aclose must not fire during lifespan startup"

        # After the context exits the lifespan shutdown runs.
        assert registry.aclose_calls == 1, (
            f"registry.aclose() must be called exactly once on lifespan exit, "
            f"got {registry.aclose_calls}"
        )

    def test_registry_aclose_marks_closed(self):
        """aclose() on the registry flips its internal closed flag."""
        recording, _, _ = _make_agent_and_recording()
        registry = _ClosingFakeRegistry([recording])
        app, _, _ = _build_app_with_registry(registry)

        with TestClient(app, raise_server_exceptions=False):
            pass

        assert registry._closed is True

    def test_lifespan_exit_with_zero_adapters_does_not_raise(self):
        """Idempotent: zero agents in the registry — lifespan exit must not raise."""
        registry = _ClosingFakeRegistry([])
        app, _, _ = _build_app_with_registry(registry)

        # If this raises, the test fails.
        with TestClient(app, raise_server_exceptions=False):
            pass

        assert registry.aclose_calls == 1

    def test_registry_lacking_aclose_shuts_down_cleanly(self):
        """getattr guard: a registry without aclose must not crash the lifespan."""
        recording, _, _ = _make_agent_and_recording()
        registry = _NoAcloseFakeRegistry([recording])
        app, _, _ = _build_app_with_registry(registry)

        # Must not raise even though _NoAcloseFakeRegistry has no aclose.
        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.get("/health")
            assert r.status_code == 200

        # No error raised on context exit — test passes by reaching here.

    def test_registry_aclose_error_is_swallowed(self):
        """A registry whose aclose raises must NOT crash the host shutdown."""

        class _BrokenAcloseRegistry(FakeRegistry):
            async def aclose(self):
                raise RuntimeError("simulated aclose failure")

        recording, _, _ = _make_agent_and_recording()
        registry = _BrokenAcloseRegistry([recording])
        app, _, _ = _build_app_with_registry(registry)

        # The lifespan has a try/except that logs and swallows — must not re-raise.
        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.get("/health")
            assert r.status_code == 200

        # If we reach here the swallow worked correctly.


# ============================================================================ #
# Approve reports the REAL apply outcome — and writes no status of its own
# ============================================================================ #

class _StubApplyAgent:
    """Minimal fake agent whose apply() returns a fully controlled outcome.

    Unlike RecordingAgent (which wraps a real ModuleAgent and exercises the full
    apply path), this stub bypasses the real agent entirely so each outcome can
    be driven independently.

    It mirrors the real agent's contract since #136: EVERY non-queued outcome
    it returns has already been persisted when it returns, blocks included.
    That is what lets these tests assert the route adds nothing — no
    pre-stamp, no compensating write — and still see the right terminal status
    on the row.
    """

    #: Outcome statuses the agent persists before returning. `queued` is the
    #: one that does not: it leaves the proposal open for its approval.
    RECORDED = ("applied", "blocked", "conflict", "failed")

    def __init__(self, module_id: int, outcome: ApplyOutcome, db=None):
        self._outcome = outcome
        self._db = db
        self.module_id = module_id
        self.name = "StubComposer"
        self.runnable_ref = "u/stub/script"
        self.engine_adapter_name = "fake"
        self.apply_calls: list[dict] = []
        self.rollback_calls: list[int] = []

    async def apply(self, artifact: ProposalArtifact, *, approved: bool = False) -> ApplyOutcome:
        self.apply_calls.append({"artifact": artifact, "approved": approved})
        outcome = self._outcome
        if self._db is not None and outcome.status in self.RECORDED:
            self._db.update_proposal_status(artifact.proposal_id, outcome.status)
        return outcome

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirmed: bool = False
    ) -> ApplyOutcome:
        self.rollback_calls.append(proposal_id)
        return ApplyOutcome(status="applied", zone="yellow", proposal_id=proposal_id,
                            reason="rolled back")


def _pending_proposal(pid: int, module_id: int = 1) -> dict:
    return {
        "id": pid,
        "module_id": module_id,
        "diff": "--- a\n+++ b\n",
        "rationale": "fix",
        "confidence": 0.8,
        "status": "pending",
        "base_version": "v1",
        "new_content": "print('fixed')",
        "event_id": None,
        "created_at": None,
        "reviewed_at": None,
        "applied_at": None,
    }


def _build_app_with_stub_agent(
    outcome: ApplyOutcome,
    proposal_row: dict,
) -> tuple[TestClient, FakeDb]:
    """Build app+client where the agent's apply() returns `outcome`.

    The stub agent receives the db reference so it can persist the terminal
    status before returning, exactly as the real ModuleAgent does — so what
    these tests read back off the row is what the apply lifecycle wrote, never
    something the route patched up afterwards.
    """
    db = FakeDb(
        module_rows=[_make_module_row(module_id=proposal_row["module_id"])],
        proposal_rows=[proposal_row],
    )
    agent = _StubApplyAgent(module_id=proposal_row["module_id"], outcome=outcome, db=db)
    registry = FakeRegistry([agent])
    deps = HostDeps(
        db=db,
        registry=registry,
        hub=EventHub(),
        poller=None,
        fq=FakeFq(),
        run_db=_direct_run_db,
    )
    app = create_app(deps)
    client = TestClient(app, raise_server_exceptions=False)
    return client, db


class TestApproveReportsTheRealOutcome:
    """POST /proposals/{id}/approve ends with the apply's REAL outcome status,
    and never leaves the proposal stuck as 'approved'.

    Since #136 that is a property of the apply lifecycle rather than of the
    route: nothing here writes a status, so there is no optimistic stamp for a
    later write to have to undo.
    """

    # ---- applied outcome -------------------------------------------------- #

    def test_applied_outcome_persisted_applied(self):
        """apply() -> applied => persisted status is applied, HTTP 200."""
        pid = 101
        outcome = ApplyOutcome(status="applied", zone="yellow", proposal_id=pid,
                               snapshot_id=99, new_version="v2")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))

        r = client.post(f"/proposals/{pid}/approve")

        assert r.status_code == 200
        assert r.json()["status"] == "applied"
        # The LAST update_proposal call must be "applied" (or the only write to
        # "applied" comes from the agent, but host must not override it to something else).
        final_status = db._proposals[pid]["status"]
        assert final_status == "applied", (
            f"Persisted proposal status must be 'applied' after applied outcome, got {final_status!r}"
        )

    def test_applied_outcome_http_200(self):
        pid = 102
        outcome = ApplyOutcome(status="applied", zone="yellow", proposal_id=pid,
                               snapshot_id=1, new_version="v3")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        r = client.post(f"/proposals/{pid}/approve")
        assert r.status_code == 200

    # ---- blocked via red zone --------------------------------------------- #
    # Red-zone was one of the two blocks the route used to have to compensate
    # for. The lifecycle records it now, so the route only reports it.

    def test_red_zone_blocked_persisted_blocked_not_approved(self):
        """A red-zone block ends the proposal as 'blocked', not 'approved'."""
        pid = 103
        outcome = ApplyOutcome(
            status="blocked", zone="red", proposal_id=pid,
            reason="apply_zone=red — Apply is blocked entirely",
        )
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))

        r = client.post(f"/proposals/{pid}/approve")

        assert r.status_code == 200
        assert r.json()["status"] == "blocked", (
            f"HTTP body status must be 'blocked' for a red-zone block, got {r.json()['status']!r}"
        )
        final_status = db._proposals[pid]["status"]
        assert final_status == "blocked", (
            f"persisted proposal status must be 'blocked', got {final_status!r} — "
            f"the apply lifecycle records its own blocks"
        )
        # Explicit: must NOT be "approved"
        assert final_status != "approved", (
            "Proposal stuck as 'approved' after a red-zone block!"
        )

    def test_red_zone_blocked_http_200_body_status_blocked(self):
        """HTTP 200 with body status=blocked for red-zone block."""
        pid = 104
        outcome = ApplyOutcome(status="blocked", zone="red", proposal_id=pid,
                               reason="apply_zone=red — Apply is blocked entirely")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        r = client.post(f"/proposals/{pid}/approve")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "blocked"
        assert body["status"] != "approved"

    # ---- blocked via no-WRITE_SOURCE -------------------------------------- #
    # The other block that used to need compensating: a Propose-only engine.

    def test_no_write_source_blocked_persisted_blocked_not_approved(self):
        """A Propose-only engine ends the proposal as 'blocked', not 'approved'."""
        pid = 105
        outcome = ApplyOutcome(
            status="blocked", zone="yellow", proposal_id=pid,
            reason="fake is Propose-only (no WRITE_SOURCE)",
        )
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))

        r = client.post(f"/proposals/{pid}/approve")

        assert r.status_code == 200
        assert r.json()["status"] == "blocked", (
            f"HTTP body status must be 'blocked' for a no-WRITE_SOURCE block, "
            f"got {r.json()['status']!r}"
        )
        final_status = db._proposals[pid]["status"]
        assert final_status == "blocked", (
            f"persisted proposal status must be 'blocked', got {final_status!r} — "
            f"the apply lifecycle records its own blocks"
        )
        # Explicit: must NOT be "approved"
        assert final_status != "approved", (
            "Proposal stuck as 'approved' after a no-WRITE_SOURCE block!"
        )

    def test_no_write_source_blocked_http_200_body_status_blocked(self):
        """HTTP 200 with body status=blocked for no-WRITE_SOURCE block."""
        pid = 106
        outcome = ApplyOutcome(status="blocked", zone="yellow", proposal_id=pid,
                               reason="fake is Propose-only (no WRITE_SOURCE)")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        r = client.post(f"/proposals/{pid}/approve")
        assert r.status_code == 200
        assert r.json()["status"] == "blocked"
        assert r.json()["status"] != "approved"

    # ---- any non-applied outcome must never leave terminal as "approved" --- #

    def test_non_applied_outcome_never_leaves_status_approved(self):
        """Parameterised: every non-applied outcome => persisted != 'approved'."""
        non_applied_outcomes = [
            ApplyOutcome(status="blocked", zone="red", proposal_id=200,
                         reason="red zone"),
            ApplyOutcome(status="blocked", zone="yellow", proposal_id=201,
                         reason="no WRITE_SOURCE"),
            ApplyOutcome(status="conflict", zone="yellow", proposal_id=202,
                         reason="stale parent"),
            ApplyOutcome(status="failed", zone="yellow", proposal_id=203,
                         reason="HTTP 500"),
        ]
        for outcome in non_applied_outcomes:
            pid = outcome.proposal_id
            client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
            r = client.post(f"/proposals/{pid}/approve")
            assert r.status_code == 200
            final = db._proposals[pid]["status"]
            assert final != "approved", (
                f"outcome.status={outcome.status!r} zone={outcome.zone!r}: "
                f"persisted status is {final!r} — must NOT be 'approved'"
            )
            assert final == outcome.status, (
                f"outcome.status={outcome.status!r}: persisted status is {final!r}, "
                f"expected {outcome.status!r}"
            )

    # ---- conflict outcome -------------------------------------------------- #

    def test_conflict_outcome_persisted_conflict(self):
        pid = 110
        outcome = ApplyOutcome(status="conflict", zone="yellow", proposal_id=pid,
                               snapshot_id=50, reason="stale parent")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        r = client.post(f"/proposals/{pid}/approve")
        assert r.status_code == 200
        assert r.json()["status"] == "conflict"
        assert db._proposals[pid]["status"] == "conflict"

    def test_conflict_outcome_not_approved(self):
        pid = 111
        outcome = ApplyOutcome(status="conflict", zone="yellow", proposal_id=pid)
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        client.post(f"/proposals/{pid}/approve")
        assert db._proposals[pid]["status"] != "approved"

    # ---- failed outcome ---------------------------------------------------- #

    def test_failed_outcome_persisted_failed(self):
        pid = 120
        outcome = ApplyOutcome(status="failed", zone="yellow", proposal_id=pid,
                               snapshot_id=60, reason="HTTP 500")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        r = client.post(f"/proposals/{pid}/approve")
        assert r.status_code == 200
        assert r.json()["status"] == "failed"
        assert db._proposals[pid]["status"] == "failed"

    def test_failed_outcome_not_approved(self):
        pid = 121
        outcome = ApplyOutcome(status="failed", zone="yellow", proposal_id=pid)
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        client.post(f"/proposals/{pid}/approve")
        assert db._proposals[pid]["status"] != "approved"

    # ---- the route adds no write of its own (#136) ------------------------- #

    def test_the_decision_then_the_outcome_and_nothing_after(self):
        """Two writes, both the apply lifecycle's: the human decision it was
        handed, then the terminal status the Apply itself recorded.

        Nothing follows the Apply. The route used to add a third write here —
        re-stamping the status it had optimistically written before the gate
        ran — and that compensation is what made the proposal's state a
        question you had to read three files to answer.
        """
        pid = 130
        outcome = ApplyOutcome(status="blocked", zone="red", proposal_id=pid,
                               reason="red zone")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        client.post(f"/proposals/{pid}/approve")

        statuses_written = [c["status"] for c in db.update_proposal_calls
                            if c["proposal_id"] == pid]
        assert statuses_written == ["approved", "blocked"], (
            f"expected the decision then the outcome and no compensating write, "
            f"got {statuses_written!r}"
        )

    def test_an_applied_outcome_is_written_once(self):
        """Same on the happy path — the terminal status is written once."""
        pid = 131
        outcome = ApplyOutcome(status="applied", zone="green", proposal_id=pid,
                               snapshot_id=1, new_version="v9")
        client, db = _build_app_with_stub_agent(outcome, _pending_proposal(pid))
        client.post(f"/proposals/{pid}/approve")

        statuses_written = [c["status"] for c in db.update_proposal_calls
                            if c["proposal_id"] == pid]
        assert statuses_written == ["approved", "applied"]


# ============================================================================ #
# Fix 3: reject guard — 200 on pending/approved, 409 on terminal states
# ============================================================================ #

class TestRejectGuard:
    """Fix 3: reject transitions only from open states (pending/approved)."""

    def _proposal(self, pid: int, status: str) -> dict:
        return {
            "id": pid,
            "module_id": 1,
            "diff": "d",
            "rationale": "r",
            "confidence": 0.5,
            "status": status,
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }

    def test_reject_pending_returns_200_persists_rejected(self):
        """Reject on 'pending' -> 200 and persisted 'rejected'."""
        pid = 200
        client, db, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[self._proposal(pid, "pending")],
        )
        r = client.post(f"/proposals/{pid}/reject")
        assert r.status_code == 200
        assert r.json()["status"] == "rejected"
        assert db._proposals[pid]["status"] == "rejected", (
            f"Persisted status after reject of 'pending' must be 'rejected', "
            f"got {db._proposals[pid]['status']!r}"
        )

    def test_reject_approved_returns_200_persists_rejected(self):
        """Reject on 'approved' -> 200 and persisted 'rejected'."""
        pid = 201
        client, db, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[self._proposal(pid, "approved")],
        )
        r = client.post(f"/proposals/{pid}/reject")
        assert r.status_code == 200
        assert r.json()["status"] == "rejected"
        assert db._proposals[pid]["status"] == "rejected", (
            f"Persisted status after reject of 'approved' must be 'rejected', "
            f"got {db._proposals[pid]['status']!r}"
        )

    def test_reject_applied_returns_409_no_state_change(self):
        """REJECT GUARD: reject on 'applied' -> 409, status unchanged."""
        pid = 202
        client, db, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[self._proposal(pid, "applied")],
        )
        r = client.post(f"/proposals/{pid}/reject")
        assert r.status_code == 409, (
            f"Reject on 'applied' proposal must return 409, got {r.status_code}"
        )
        assert db._proposals[pid]["status"] == "applied", (
            f"Status must not change after rejected 409 guard — "
            f"got {db._proposals[pid]['status']!r}"
        )

    def test_reject_rejected_returns_409_no_state_change(self):
        """REJECT GUARD: reject on already-'rejected' -> 409, status unchanged."""
        pid = 203
        client, db, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[self._proposal(pid, "rejected")],
        )
        r = client.post(f"/proposals/{pid}/reject")
        assert r.status_code == 409, (
            f"Reject on already-'rejected' proposal must return 409, got {r.status_code}"
        )
        assert db._proposals[pid]["status"] == "rejected"

    def test_reject_blocked_returns_409_no_state_change(self):
        """REJECT GUARD: reject on 'blocked' -> 409, status unchanged."""
        pid = 204
        client, db, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[self._proposal(pid, "blocked")],
        )
        r = client.post(f"/proposals/{pid}/reject")
        assert r.status_code == 409, (
            f"Reject on 'blocked' proposal must return 409, got {r.status_code}"
        )
        assert db._proposals[pid]["status"] == "blocked"

    def test_reject_not_found_returns_404(self):
        """Reject on non-existent proposal -> 404."""
        client, _, _ = _build_app(agents=[], module_rows=[_make_module_row()])
        r = client.post("/proposals/9999/reject")
        assert r.status_code == 404, (
            f"Reject on non-existent proposal must return 404, got {r.status_code}"
        )


# ============================================================================ #
# Fix 3: rollback guard — 200 on applied, 409 on everything else
# ============================================================================ #

class TestRollbackGuard:
    """Fix 3: rollback only permitted on 'applied' proposals."""

    def _proposal(self, pid: int, status: str) -> dict:
        return {
            "id": pid,
            "module_id": 1,
            "diff": "d",
            "rationale": "r",
            "confidence": 0.5,
            "status": status,
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }

    def _build_with_stub_rollback_agent(self, pid: int, status: str):
        """Build app+client with a stub agent that records rollback calls."""
        proposal = self._proposal(pid, status)
        db = FakeDb(
            module_rows=[_make_module_row()],
            proposal_rows=[proposal],
        )
        agent = _StubApplyAgent(
            module_id=1,
            outcome=ApplyOutcome(status="applied", zone="yellow", proposal_id=pid),
            db=db,
        )
        registry = FakeRegistry([agent])
        deps = HostDeps(
            db=db,
            registry=registry,
            hub=EventHub(),
            poller=None,
            fq=FakeFq(),
            run_db=_direct_run_db,
        )
        app = create_app(deps)
        return TestClient(app, raise_server_exceptions=False), db, agent

    def test_rollback_applied_calls_agent_rollback(self):
        """Rollback on 'applied' proceeds and calls agent.rollback."""
        pid = 300
        client, db, agent = self._build_with_stub_rollback_agent(pid, "applied")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 200, (
            f"Rollback on 'applied' must return 200, got {r.status_code}"
        )
        assert pid in agent.rollback_calls, (
            f"agent.rollback({pid}) must be called for an applied proposal"
        )

    def test_rollback_pending_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'pending' -> 409, agent.rollback NOT called."""
        pid = 301
        client, db, agent = self._build_with_stub_rollback_agent(pid, "pending")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'pending' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls, (
            "agent.rollback must NOT be called for a non-applied proposal (pending)"
        )

    def test_rollback_approved_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'approved' -> 409, agent.rollback NOT called."""
        pid = 302
        client, db, agent = self._build_with_stub_rollback_agent(pid, "approved")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'approved' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls, (
            "agent.rollback must NOT be called for 'approved' proposal"
        )

    def test_rollback_rejected_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'rejected' -> 409, agent.rollback NOT called."""
        pid = 303
        client, db, agent = self._build_with_stub_rollback_agent(pid, "rejected")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'rejected' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls

    def test_rollback_failed_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'failed' -> 409, agent.rollback NOT called."""
        pid = 304
        client, db, agent = self._build_with_stub_rollback_agent(pid, "failed")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'failed' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls

    def test_rollback_conflict_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'conflict' -> 409, agent.rollback NOT called."""
        pid = 305
        client, db, agent = self._build_with_stub_rollback_agent(pid, "conflict")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'conflict' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls

    def test_rollback_blocked_returns_409_rollback_not_called(self):
        """ROLLBACK GUARD: rollback on 'blocked' -> 409, agent.rollback NOT called."""
        pid = 306
        client, db, agent = self._build_with_stub_rollback_agent(pid, "blocked")
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback on 'blocked' must return 409, got {r.status_code}"
        )
        assert pid not in agent.rollback_calls

    def test_rollback_not_found_returns_404(self):
        """Rollback on non-existent proposal -> 404."""
        client, _, _ = _build_app(agents=[], module_rows=[_make_module_row()])
        r = client.post("/proposals/9999/rollback")
        assert r.status_code == 404, (
            f"Rollback on non-existent proposal must return 404, got {r.status_code}"
        )

    def test_rollback_agent_not_loaded_returns_409(self):
        """Rollback when agent is not in registry -> 409 (existing behavior)."""
        pid = 310
        proposal = self._proposal(pid, "applied")
        # Empty registry — agent not loaded.
        client, _, _ = _build_app(
            agents=[],
            module_rows=[_make_module_row()],
            proposal_rows=[proposal],
        )
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 409, (
            f"Rollback with no loaded agent must return 409, got {r.status_code}"
        )


# ============================================================================ #
# U-05: forced rollback requires an explicit confirm=<proposal_id> signal
# ============================================================================ #

class TestRollbackForceConfirm:
    """`force=true` must be paired with `confirm=<proposal_id>`, else 400."""

    def _proposal(self, pid: int, status: str = "applied") -> dict:
        return {
            "id": pid,
            "module_id": 1,
            "diff": "d",
            "rationale": "r",
            "confidence": 0.5,
            "status": status,
            "base_version": None,
            "new_content": "",
            "event_id": None,
            "created_at": None,
            "reviewed_at": None,
            "applied_at": None,
        }

    def _build_with_stub_rollback_agent(self, pid: int, status: str = "applied"):
        """Build app+client with a stub agent that records rollback calls."""
        proposal = self._proposal(pid, status)
        db = FakeDb(module_rows=[_make_module_row()], proposal_rows=[proposal])
        agent = _StubApplyAgent(
            module_id=1,
            outcome=ApplyOutcome(status="applied", zone="yellow", proposal_id=pid),
            db=db,
        )
        registry = FakeRegistry([agent])
        deps = HostDeps(
            db=db,
            registry=registry,
            hub=EventHub(),
            poller=None,
            fq=FakeFq(),
            run_db=_direct_run_db,
        )
        app = create_app(deps)
        return TestClient(app, raise_server_exceptions=False), db, agent

    def test_force_without_confirm_returns_400(self):
        """force=true with no confirm param -> 400 naming the required param."""
        pid = 400
        client, _, agent = self._build_with_stub_rollback_agent(pid)
        r = client.post(f"/proposals/{pid}/rollback?force=true")
        assert r.status_code == 400, (
            f"force=true without confirm must return 400, got {r.status_code}"
        )
        assert "confirm" in r.json()["detail"], (
            "400 detail must name the required 'confirm' param"
        )
        assert pid not in agent.rollback_calls, (
            "agent.rollback must NOT be called when confirm is missing"
        )

    def test_force_with_wrong_confirm_returns_400(self):
        """force=true with a confirm that doesn't match proposal_id -> 400."""
        pid = 401
        client, _, agent = self._build_with_stub_rollback_agent(pid)
        r = client.post(f"/proposals/{pid}/rollback?force=true&confirm={pid + 1}")
        assert r.status_code == 400, (
            f"force=true with mismatched confirm must return 400, got {r.status_code}"
        )
        assert "confirm" in r.json()["detail"]
        assert pid not in agent.rollback_calls, (
            "agent.rollback must NOT be called when confirm doesn't match proposal_id"
        )

    def test_force_with_correct_confirm_proceeds(self):
        """force=true with confirm=<proposal_id> proceeds normally (200)."""
        pid = 402
        client, _, agent = self._build_with_stub_rollback_agent(pid)
        r = client.post(f"/proposals/{pid}/rollback?force=true&confirm={pid}")
        assert r.status_code == 200, (
            f"force=true with matching confirm must proceed, got {r.status_code}"
        )
        assert pid in agent.rollback_calls, (
            "agent.rollback must be called once confirm matches proposal_id"
        )

    def test_non_force_rollback_ignores_confirm(self):
        """force=false/absent -> confirm is ignored entirely (unchanged behavior)."""
        pid = 403
        client, _, agent = self._build_with_stub_rollback_agent(pid)
        # No confirm, force absent — must behave exactly as a plain rollback.
        r = client.post(f"/proposals/{pid}/rollback")
        assert r.status_code == 200
        assert pid in agent.rollback_calls

        pid2 = 404
        client2, _, agent2 = self._build_with_stub_rollback_agent(pid2)
        # confirm present but WRONG, force absent — must still succeed since
        # confirm is only meaningful when force=true.
        r2 = client2.post(f"/proposals/{pid2}/rollback?confirm={pid2 + 999}")
        assert r2.status_code == 200, (
            "confirm must be ignored when force is absent, even if it doesn't "
            f"match proposal_id, got {r2.status_code}"
        )
        assert pid2 in agent2.rollback_calls

    def test_force_confirm_audit_event_records_override(self):
        """The rollback audit event payload durably records forced+confirmed."""
        pid = 405
        module = _make_module_row(apply_zone="yellow")
        proposal_row = self._proposal(pid, "applied")
        proposal_row["applied_version"] = "v1"

        class DriftedAdapter(FakeAdapter):
            async def get_source(self, runnable):
                # live differs from applied_version -> drift path -> force required
                return Source(runnable_ref=runnable.ref, content="print('drifted')", version="v-newer")

        adapter = DriftedAdapter()
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module, adapter=adapter, compute=FakeCompute(), db=db, embed=_fake_embed,
        )
        recording = RecordingAgent(real_agent)
        client, _, _ = _build_app(
            agents=[recording], module_rows=[module], proposal_rows=[proposal_row],
        )
        r = client.post(f"/proposals/{pid}/rollback?force=true&confirm={pid}")
        assert r.status_code == 200, r.text

        rollback_events = [
            e for e in db._events
            if e["payload"].get("rollback_of") == pid
        ]
        assert len(rollback_events) == 1, (
            "expected exactly one rollback audit event for this proposal"
        )
        payload = rollback_events[0]["payload"]
        assert payload["forced"] is True, "audit payload must record forced=True"
        assert payload["confirmed"] is True, (
            "audit payload must record confirmed=True for the host's "
            "validated force+confirm path"
        )

    @pytest.mark.asyncio
    async def test_direct_force_call_without_confirmed_logs_confirmed_false(self):
        """A direct agent.rollback(force=True) call (no host, no confirm) MUST NOT
        be recorded as confirmed — `confirmed` is threaded through and recorded
        verbatim, not derived from `force`, so bypassing the host's confirm gate
        (e.g. a script or test calling the agent directly) truthfully logs
        confirmed=False: no confirmation actually happened on that path."""
        pid = 406
        module = _make_module_row(apply_zone="yellow")
        proposal_row = self._proposal(pid, "applied")
        proposal_row["applied_version"] = "v1"

        class DriftedAdapter(FakeAdapter):
            async def get_source(self, runnable):
                return Source(runnable_ref=runnable.ref, content="print('drifted')", version="v-newer")

        adapter = DriftedAdapter()
        db = FakeDb(module_rows=[module], proposal_rows=[proposal_row])
        real_agent = ModuleAgent(
            module=module, adapter=adapter, compute=FakeCompute(), db=db, embed=_fake_embed,
        )

        # Direct call — bypasses the host route entirely — force=True but no
        # confirmed kwarg passed (defaults to False).
        outcome = await real_agent.rollback(pid, force=True)
        assert outcome.status == "applied"

        rollback_events = [
            e for e in db._events
            if e["payload"].get("rollback_of") == pid
        ]
        assert len(rollback_events) == 1
        payload = rollback_events[0]["payload"]
        assert payload["forced"] is True
        assert payload["confirmed"] is False, (
            "a direct caller that forces without passing confirmed=True must "
            "NOT have the audit trail claim a confirmation that never happened"
        )


# ============================================================================ #
# Step 3.5 — Ingest durability (webhook contract)
# ============================================================================ #

class TestIngestDurability:
    """Webhook always enqueues durably, regardless of route or duplication."""

    def test_yellow_webhook_enqueues_with_correct_job_id(self):
        """Webhook stores the exact job_id from the payload."""
        fq = FakeFq()
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow")
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(apply_zone="yellow")],
            fq=fq,
        )
        payload = {"path": "u/test/script", "job_id": "my-unique-job-123", "error": "err"}
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert r.json()["job_id"] == "my-unique-job-123"
        assert len(fq.enqueue_calls) == 1
        assert fq.enqueue_calls[0]["job_id"] == "my-unique-job-123"

    def test_duplicate_job_id_returns_202_with_duplicate_true(self):
        """ON CONFLICT DO NOTHING path: enqueue_failure returns None → 202 {duplicate:true}."""
        fq = FakeFq(enqueue_result=None)  # simulate duplicate
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {"path": "u/test/script", "job_id": "dup-job", "error": "crash"}
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202, (
            f"Duplicate job_id must still return 202 (not an error), got {r.status_code}"
        )
        data = r.json()
        assert data["queued"] is False
        assert data["duplicate"] is True
        assert data["job_id"] == "dup-job"

    def test_unrouted_failure_enqueued_with_module_id_none(self):
        """Unrouted failures are enqueued with module_id=None — they are never dropped."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {"path": "u/unknown/script", "job_id": "lost-job", "error": "oops"}
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert len(fq.enqueue_calls) == 1
        assert fq.enqueue_calls[0]["module_id"] is None, (
            "Unrouted failure must be stored with module_id=None"
        )

    def test_malformed_payload_still_422(self):
        """Malformed payload (missing path and module_id) is still rejected with 422."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post("/module/failure", json={})
        assert r.status_code == 422
        # Must not have been enqueued
        assert len(fq.enqueue_calls) == 0


# ============================================================================ #
# Step 3.5 — DLQ endpoints (GET /dlq, POST /dlq/{id}/replay)
# ============================================================================ #

class TestDlqEndpoints:
    """Coverage for the dead-letter queue operator surface."""

    def _dead_row(self, id: int) -> dict:
        return {
            "id": id,
            "module_id": 1,
            "engine": "windmill",
            "runnable_ref": "u/test/script",
            "job_id": f"job-{id}",
            "status": "dead",
            "attempts": 5,
            "last_error": "RuntimeError: transient failure",
            "raw_payload": {"secret": "MUST_NOT_LEAK"},  # must be omitted in output
            "next_attempt_at": None,
            "created_at": None,
            "updated_at": None,
        }

    def test_get_dlq_returns_list(self):
        """GET /dlq returns a list of serialized dead rows."""
        fq = FakeFq()
        fq.list_dead_result = [self._dead_row(1), self._dead_row(2)]
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.get("/dlq")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert len(data) == 2

    def test_get_dlq_omits_raw_payload(self):
        """GET /dlq must NOT include raw_payload in any row (security: may contain secrets)."""
        fq = FakeFq()
        fq.list_dead_result = [self._dead_row(1)]
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.get("/dlq")
        data = r.json()
        assert len(data) == 1
        assert "raw_payload" not in data[0], (
            "raw_payload must NOT be exposed via GET /dlq — it may contain secrets"
        )

    def test_get_dlq_includes_triage_fields(self):
        """GET /dlq rows include the fields operators need to triage."""
        fq = FakeFq()
        fq.list_dead_result = [self._dead_row(1)]
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.get("/dlq")
        row = r.json()[0]
        for key in ("id", "engine", "runnable_ref", "job_id", "status", "attempts", "last_error"):
            assert key in row, f"DLQ row must include {key!r}"

    def test_get_dlq_empty_returns_empty_list(self):
        """GET /dlq with no dead rows returns []."""
        fq = FakeFq()
        fq.list_dead_result = []
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.get("/dlq")
        assert r.status_code == 200
        assert r.json() == []

    def test_replay_resets_and_broadcasts(self):
        """POST /dlq/{id}/replay resets the row and broadcasts 'failure_replayed'."""
        hub = EventHub()
        q = hub.subscribe()
        fq = FakeFq()
        fq.replay_result = {
            "id": 55,
            "module_id": 1,
            "engine": "windmill",
            "runnable_ref": "u/test/script",
            "job_id": "job-55",
            "status": "pending",
            "attempts": 0,
            "last_error": None,
            "next_attempt_at": None,
            "created_at": None,
            "updated_at": None,
        }
        client, _, _ = _build_app(agents=[], fq=fq, hub=hub)
        r = client.post("/dlq/55/replay")

        assert r.status_code == 200, f"Replay must return 200, got {r.status_code}"
        # Response must include the reset row fields
        data = r.json()
        assert data["status"] == "pending"
        assert data["attempts"] == 0

        # Must broadcast failure_replayed
        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass
        types = [e["type"] for e in events]
        assert "failure_replayed" in types, (
            f"POST /dlq/{{id}}/replay must broadcast 'failure_replayed'. Got: {types!r}"
        )

    def test_replay_broadcasts_failure_replayed_with_id(self):
        """The 'failure_replayed' event carries the replayed failure id."""
        hub = EventHub()
        q = hub.subscribe()
        fq = FakeFq()
        fq.replay_result = {
            "id": 77, "module_id": None, "engine": "windmill",
            "runnable_ref": "u/x/y", "job_id": "j77", "status": "pending",
            "attempts": 0, "last_error": None, "next_attempt_at": None,
            "created_at": None, "updated_at": None,
        }
        client, _, _ = _build_app(agents=[], fq=fq, hub=hub)
        client.post("/dlq/77/replay")

        events = []
        try:
            while True:
                events.append(q.get_nowait())
        except asyncio.QueueEmpty:
            pass
        replayed = [e for e in events if e["type"] == "failure_replayed"]
        assert replayed, "Must broadcast 'failure_replayed'"
        assert replayed[0]["data"]["id"] == 77

    def test_replay_missing_id_returns_404(self):
        """POST /dlq/{id}/replay returns 404 when the failure_id does not exist."""
        fq = FakeFq()
        fq.replay_result = None  # id not found
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post("/dlq/9999/replay")
        assert r.status_code == 404, (
            f"Replay of non-existent failure must return 404, got {r.status_code}"
        )

    def test_replaying_a_failure_that_is_not_stuck_is_409(self):
        fq = FakeFq()
        fq.replay_result = NotReplayable(5, "handled")
        client, _, _ = _build_app(agents=[], fq=fq)

        r = client.post("/dlq/5/replay")

        assert r.status_code == 409
        assert "handled" in r.json()["detail"]

    def test_replay_response_omits_raw_payload(self):
        """POST /dlq/{id}/replay response must not include raw_payload."""
        fq = FakeFq()
        fq.replay_result = {
            "id": 1, "module_id": None, "engine": "windmill",
            "runnable_ref": "u/x/y", "job_id": "j1", "status": "pending",
            "attempts": 0, "last_error": None, "next_attempt_at": None,
            "created_at": None, "updated_at": None,
            "raw_payload": {"secret": "DO_NOT_LEAK"},
        }
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post("/dlq/1/replay")
        assert r.status_code == 200
        assert "raw_payload" not in r.json(), (
            "replay response must not include raw_payload"
        )


# ============================================================================ #
# Step 3.5 — Per-module serialization (integration test, skipped without DB)
# ============================================================================ #

@pytest.mark.integration
@pytest.mark.skip(
    reason=(
        "Requires a live PostgreSQL instance with maestro schema applied "
        "(docker compose -f infra/docker-compose.yml up -d + migrations). "
        "Per-module serialization is enforced by the SQL claim CTE, not the "
        "drainer — this test verifies the SQL semantics directly."
    )
)
class TestPerModuleSerializationIntegration:
    """claim_due_failures skips a module that already has a 'processing' row.

    This test runs against the real DB schema. It inserts two pending rows for
    the same module_id and one 'processing' row for that module, then verifies
    that claim_due_failures claims 0 rows for the serialized module. NULL-module
    rows are exempt — they are always claimable.
    """

    def test_serialized_module_not_claimed_while_processing(self):
        from maestro.db import failure_queue as fq

        engine = "windmill"
        module_id = 99901  # use a high ID unlikely to collide

        # Clean up any prior run artefacts

        from maestro.db import transaction
        with transaction() as s:
            s.execute(
                "DELETE FROM maestro.failure_queue WHERE engine = %s AND module_id = %s",
                (engine, module_id),
            )

        # Insert: 1 processing row + 1 pending row for the same module_id
        fq.enqueue_failure(engine, module_id, "u/test/s", "int-job-1",
                           {"event": {"runnable_ref": "u/test/s", "job_id": "int-job-1",
                                      "error": "e", "occurred_at": None, "engine_meta": {}}})
        fq.enqueue_failure(engine, module_id, "u/test/s", "int-job-2",
                           {"event": {"runnable_ref": "u/test/s", "job_id": "int-job-2",
                                      "error": "e", "occurred_at": None, "engine_meta": {}}})
        # Manually flip one to 'processing' (simulates an in-flight handler)
        with transaction() as s:
            s.execute(
                "UPDATE maestro.failure_queue SET status = 'processing' "
                "WHERE engine = %s AND module_id = %s AND job_id = 'int-job-1'",
                (engine, module_id),
            )

        # Insert one NULL-module row — must still be claimable
        fq.enqueue_failure(engine, None, "u/unrouted/s", "int-null-job",
                           {"event": {"runnable_ref": "u/unrouted/s", "job_id": "int-null-job",
                                      "error": "e", "occurred_at": None, "engine_meta": {}}})

        claimed = fq.claim_due_failures(limit=10)
        claimed_job_ids = {r["job_id"] for r in claimed}

        # The serialized module (has 'processing' row) must yield no new claims.
        assert "int-job-2" not in claimed_job_ids, (
            "Module with a 'processing' row must be serialized — int-job-2 must not be claimed"
        )
        # NULL-module row is exempt from serialization — must be claimable.
        assert "int-null-job" in claimed_job_ids, (
            "NULL-module row must always be claimable regardless of per-module serialization"
        )

        # Cleanup
        with transaction() as s:
            s.execute(
                "DELETE FROM maestro.failure_queue WHERE engine = %s AND "
                "(module_id = %s OR job_id = 'int-null-job')",
                (engine, module_id),
            )


# ============================================================================ #
# Item 1 (webhook side) — malformed module_id → 422 + nothing enqueued
# ============================================================================ #

class TestWebhookMalformedModuleId:
    """Webhook with non-numeric module_id must return 422, never 500, never enqueue."""

    def test_alpha_module_id_returns_422(self):
        """module_id='abc' is non-numeric → MalformedFailure → 422."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post(
            "/module/failure",
            json={"path": "u/test/script", "job_id": "j1", "module_id": "abc"},
        )
        assert r.status_code == 422, (
            f"Non-numeric module_id must return 422, got {r.status_code}"
        )

    def test_alpha_module_id_nothing_enqueued(self):
        """422 on bad module_id must NOT enqueue anything."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        client.post(
            "/module/failure",
            json={"path": "u/test/script", "job_id": "j1", "module_id": "abc"},
        )
        assert len(fq.enqueue_calls) == 0, (
            "Nothing must be enqueued when the webhook body is malformed (422)"
        )

    def test_float_string_module_id_returns_422(self):
        """module_id='3.14' → 422."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post(
            "/module/failure",
            json={"path": "u/test/script", "job_id": "j2", "module_id": "3.14"},
        )
        assert r.status_code == 422

    def test_valid_numeric_string_module_id_is_202(self):
        """Regression: module_id='7' (valid) must still return 202."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post(
            "/module/failure",
            json={"path": "u/test/script", "job_id": "j3", "module_id": "7"},
        )
        assert r.status_code == 202


# ============================================================================ #
# Item 2 — Ingest bounds
# ============================================================================ #

class TestIngestBounds:
    """Request body and field-size limits (FIX B)."""

    def test_body_over_256kb_returns_413(self):
        """A request body larger than 256 KB must be rejected with 413."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        # Build a >256 KB body: a valid JSON object with a huge padding field.
        # The webhook reads the body and checks its length before JSON parse.
        big_value = "x" * (260 * 1024)
        # Send raw bytes with the right Content-Type so FastAPI receives it.
        import json as _json
        raw = _json.dumps({"path": "u/x/y", "job_id": "j-big", "padding": big_value})
        r = client.post(
            "/module/failure",
            content=raw.encode(),
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 413, (
            f"Body > 256 KB must return 413, got {r.status_code}"
        )

    def test_body_over_256kb_not_enqueued(self):
        """A 413 body must never reach enqueue_failure."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        import json as _json
        big_value = "x" * (260 * 1024)
        raw = _json.dumps({"path": "u/x/y", "job_id": "j-big", "padding": big_value})
        client.post(
            "/module/failure",
            content=raw.encode(),
            headers={"Content-Type": "application/json"},
        )
        assert len(fq.enqueue_calls) == 0

    def test_content_length_header_triggers_413(self):
        """Content-Length header > 256 KB triggers 413 before body read."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        r = client.post(
            "/module/failure",
            content=b'{"path":"u/x/y","job_id":"j"}',
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(300 * 1024),  # lie about size
            },
        )
        assert r.status_code == 413

    def test_job_id_over_512_chars_truncated(self):
        """job_id longer than 512 chars is truncated to 512 before storage."""
        from adapters.base import FailureEvent
        from orchestrator.host.intake import _bound_event

        long_job_id = "j" * 600
        event = FailureEvent(
            runnable_ref="u/x/y",
            job_id=long_job_id,
            error="err",
            occurred_at=None,
            engine_meta={},
        )
        bounded = _bound_event(event)
        assert len(bounded.job_id) == 512
        assert bounded.job_id == long_job_id[:512]

    def test_runnable_ref_over_512_chars_truncated(self):
        """runnable_ref longer than 512 chars is truncated to 512."""
        from adapters.base import FailureEvent
        from orchestrator.host.intake import _bound_event

        long_ref = "u/" + "a" * 600
        event = FailureEvent(
            runnable_ref=long_ref,
            job_id="j",
            error="err",
            occurred_at=None,
            engine_meta={},
        )
        bounded = _bound_event(event)
        assert len(bounded.runnable_ref) == 512
        assert bounded.runnable_ref == long_ref[:512]

    def test_error_over_8kb_truncated(self):
        """Error text longer than 8 KB is truncated to 8 KB."""
        from adapters.base import FailureEvent
        from orchestrator.host.intake import _bound_event

        long_error = "e" * (9 * 1024)
        event = FailureEvent(
            runnable_ref="u/x/y",
            job_id="j",
            error=long_error,
            occurred_at=None,
            engine_meta={},
        )
        bounded = _bound_event(event)
        assert len(bounded.error) == 8 * 1024
        assert bounded.error == long_error[: 8 * 1024]

    def test_oversized_webhook_body_replaced_with_truncation_marker(self):
        """When original webhook body > 32 KB, raw_payload carries truncation marker."""
        from adapters.base import FailureEvent
        from orchestrator.host.intake import _MAX_WEBHOOK_SLICE, _raw_payload

        event = FailureEvent(
            runnable_ref="u/x/y",
            job_id="j",
            error="err",
            occurred_at=None,
            engine_meta={},
        )
        # Build an original body whose serialized form exceeds _MAX_WEBHOOK_SLICE.
        oversized_original = {"path": "u/x/y", "padding": "x" * (_MAX_WEBHOOK_SLICE + 1)}
        payload = _raw_payload(event, original=oversized_original)

        assert "webhook_truncated" in payload, (
            "Oversized original body must set webhook_truncated=True in raw_payload"
        )
        assert payload["webhook_truncated"] is True
        assert "webhook_bytes" in payload
        assert payload["webhook_bytes"] > _MAX_WEBHOOK_SLICE
        assert "webhook" not in payload, (
            "The oversized original body must NOT appear verbatim in raw_payload"
        )

    def test_normal_webhook_body_stored_inline(self):
        """A body within the 32 KB limit is stored verbatim in raw_payload['webhook']."""
        from adapters.base import FailureEvent
        from orchestrator.host.intake import _raw_payload

        event = FailureEvent(
            runnable_ref="u/x/y",
            job_id="j",
            error="err",
            occurred_at=None,
            engine_meta={},
        )
        small_original = {"path": "u/x/y", "job_id": "j", "error": "err"}
        payload = _raw_payload(event, original=small_original)

        assert "webhook" in payload
        assert payload["webhook"] == small_original
        assert "webhook_truncated" not in payload

    def test_webhook_truncation_keeps_total_payload_reasonable(self):
        """Truncated raw_payload total size stays well under the 64 KB DB CHECK."""
        import json as _json

        from adapters.base import FailureEvent
        from orchestrator.host.intake import _raw_payload

        event = FailureEvent(
            runnable_ref="u/x/y",
            job_id="j",
            error="err",
            occurred_at=None,
            engine_meta={},
        )
        # Massive original — many times larger than any real Windmill body.
        huge_original = {"path": "u/x/y", "data": "y" * (200 * 1024)}
        payload = _raw_payload(event, original=huge_original)

        serialized = _json.dumps(payload)
        assert len(serialized) < 64 * 1024, (
            f"raw_payload must stay < 64 KB even with oversized original. "
            f"Got {len(serialized)} bytes."
        )


# ============================================================================ #
# Item 4 — module_id validation fallback (FIX D)
# ============================================================================ #

class TestModuleIdValidationFallback:
    """Webhook-supplied module_id is validated against the live registry.

    A module_id that matches no loaded agent must be rejected and resolved
    via runnable_ref lookup instead — the stored module_id must be the
    *resolved* one (or None), NOT the attacker-supplied garbage.

    A valid module_id (agent loaded) must be honoured as-is.
    """

    def test_valid_module_id_is_honoured(self):
        """Webhook supplies module_id matching a loaded agent → stored as-is."""
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow", module_id=1)
        fq = FakeFq()
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(module_id=1, apply_zone="yellow")],
            fq=fq,
        )
        payload = {"path": "u/test/script", "job_id": "j-valid-mid", "module_id": 1}
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert len(fq.enqueue_calls) == 1
        # Supplied module_id matches a loaded agent → stored directly.
        assert fq.enqueue_calls[0]["module_id"] == 1

    def test_unknown_module_id_falls_back_to_runnable_resolution(self):
        """Webhook supplies module_id=9999 (no agent loaded) → falls back to runnable lookup."""
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow", module_id=1)
        fq = FakeFq()
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(module_id=1, apply_zone="yellow")],
            fq=fq,
        )
        # module_id=9999 not in registry; runnable_ref matches agent with module_id=1
        payload = {
            "path": "u/test/script",  # matches agent 1's runnable_ref
            "job_id": "j-bad-mid",
            "module_id": 9999,
        }
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert len(fq.enqueue_calls) == 1
        stored_mid = fq.enqueue_calls[0]["module_id"]
        assert stored_mid != 9999, (
            "Attacker-supplied module_id=9999 must NOT be stored — "
            f"registry rejected it. Stored: {stored_mid!r}"
        )
        # Runnable-based fallback resolves to agent 1
        assert stored_mid == 1, (
            f"Fallback must resolve module_id via runnable_ref; expected 1, got {stored_mid!r}"
        )

    def test_unknown_module_id_no_runnable_match_stores_none(self):
        """Webhook supplies bad module_id AND runnable matches nothing → module_id=None stored."""
        recording, _, _ = _make_agent_and_recording(apply_zone="yellow", module_id=1)
        fq = FakeFq()
        client, _, _ = _build_app(
            agents=[recording],
            module_rows=[_make_module_row(module_id=1, apply_zone="yellow")],
            fq=fq,
        )
        payload = {
            "path": "u/nobody/script",   # no agent owns this runnable
            "job_id": "j-no-route",
            "module_id": 9999,           # also not in registry
        }
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert len(fq.enqueue_calls) == 1
        assert fq.enqueue_calls[0]["module_id"] is None, (
            "When both module_id and runnable fallback fail to route, "
            "module_id=None must be stored (unrouted but durable)"
        )


# ============================================================================ #
# Item 5 — occurred_at wiring (webhook path)
# ============================================================================ #

class TestOccurredAtWiring:
    """enqueue_failure is called with occurred_at taken from the normalized event."""

    def test_occurred_at_from_started_at_passed_to_enqueue(self):
        """started_at in webhook body → occurred_at passed to enqueue_failure."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {
            "path": "u/x/y",
            "job_id": "j-occ",
            "error": "boom",
            "started_at": "2026-01-15T10:00:00Z",
        }
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        assert len(fq.enqueue_calls) == 1
        call = fq.enqueue_calls[0]
        assert "occurred_at" in call, "occurred_at must be forwarded to enqueue_failure"
        assert call["occurred_at"] == "2026-01-15T10:00:00Z", (
            f"occurred_at must match started_at from payload, got {call['occurred_at']!r}"
        )

    def test_occurred_at_alias_field_passed_to_enqueue(self):
        """occurred_at alias in webhook body → passed to enqueue_failure."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {
            "path": "u/x/y",
            "job_id": "j-occ2",
            "error": "boom",
            "occurred_at": "2026-03-20T08:30:00Z",
        }
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        call = fq.enqueue_calls[0]
        assert call["occurred_at"] == "2026-03-20T08:30:00Z"

    def test_no_timestamp_in_payload_stores_none(self):
        """Webhook body without started_at/occurred_at → occurred_at=None stored."""
        fq = FakeFq()
        client, _, _ = _build_app(agents=[], fq=fq)
        payload = {"path": "u/x/y", "job_id": "j-no-ts", "error": "crash"}
        r = client.post("/module/failure", json=payload)

        assert r.status_code == 202
        call = fq.enqueue_calls[0]
        assert call["occurred_at"] is None


# ============================================================================ #
# CONTROL PLANE (U-13a) — GET /runnables, POST /modules, PATCH /modules/{id}
# ============================================================================ #

def _drain_event_types(q) -> list[str]:
    types = []
    while True:
        try:
            types.append(q.get_nowait()["type"])
        except asyncio.QueueEmpty:
            return types


class TestListRunnables:

    def test_runnables_returns_live_list(self):
        client, _, _ = _build_app(agents=[])
        r = client.get("/runnables")
        assert r.status_code == 200
        rows = r.json()
        assert {row["ref"] for row in rows} == {"u/test/script", "f/test/flow"}
        assert {row["kind"] for row in rows} == {"script", "flow"}

    def test_runnables_passes_requested_workspace_to_factory(self):
        factory = FakeAdapterFactory()
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.get("/runnables", params={"engine": "windmill", "workspace": "team-b"})
        assert r.status_code == 200
        assert factory.for_module_calls[-1]["engine_workspace"] == "team-b"

    def test_runnables_unknown_engine_returns_422(self):
        client, _, _ = _build_app(agents=[])
        r = client.get("/runnables", params={"engine": "n8n"})
        assert r.status_code == 422
        assert "n8n" in r.json()["detail"]

    def test_runnables_engine_error_returns_502_without_body_leak(self):
        """Engine I/O failure → clean 502 naming only the exception TYPE (§4.3)."""
        import httpx as _httpx

        class ErroringAdapter(FakeAdapter):
            async def list_runnables(self):
                raise _httpx.ConnectError("http://secret-host:8000/?token=super-secret-token")

        factory = FakeAdapterFactory(adapter=ErroringAdapter())
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.get("/runnables")
        assert r.status_code == 502
        assert "super-secret-token" not in r.text
        assert "secret-host" not in r.text
        assert "ConnectError" in r.json()["detail"]

    def test_runnables_no_factory_returns_503(self):
        """A host wired without an adapter factory → clean 503, not a crash."""
        deps = HostDeps(
            db=FakeDb(), registry=FakeRegistry([]), hub=EventHub(), poller=None,
            fq=FakeFq(), run_db=_direct_run_db, adapter_factory=None,
        )
        client = TestClient(create_app(deps), raise_server_exceptions=False)
        r = client.get("/runnables")
        assert r.status_code == 503


class TestCreateModule:

    def _post(self, client, **overrides):
        body = {"runnable_ref": "u/test/script", "engine": "windmill",
                "engine_workspace": "team-b"}
        body.update(overrides)
        return client.post("/modules", json=body)

    def test_create_module_inserts_row_with_engine_workspace(self):
        client, db, _ = _build_app(agents=[])
        r = self._post(client)
        assert r.status_code == 201
        out = r.json()
        assert out["engine_workspace"] == "team-b"
        assert out["runnable_ref"] == "u/test/script"
        assert db.get_module(out["id"])["engine_workspace"] == "team-b"

    def test_create_module_registers_agent_live_without_restart(self):
        """The reload path runs inside POST /modules — the new agent resolves
        immediately (agent_loaded=True) and registry_reloaded is broadcast."""
        hub = EventHub()
        q = hub.subscribe()
        client, _, _ = _build_app(agents=[], hub=hub, reload_from_db=True)
        r = self._post(client)
        assert r.status_code == 201
        out = r.json()
        assert out["agent_loaded"] is True
        assert client.get(f"/modules/{out['id']}").json()["agent_loaded"] is True
        assert "registry_reloaded" in _drain_event_types(q)

    def test_create_module_auto_assigns_composer_from_pool(self):
        client, _, _ = _build_app(agents=[])
        r = self._post(client)
        assert r.status_code == 201
        composer = r.json()["composer_name"]
        assert composer
        assert not composer.startswith("Composer #")  # pool name, not the fallback

    def test_create_module_reserves_archived_composer_names(self):
        """An ARCHIVED module keeps its composer name, so auto-assign must still
        treat it as taken — otherwise unarchiving would yield two live agents
        with the same name (registry by_name collision)."""
        from orchestrator.host.fleet import COMPOSERS
        first = COMPOSERS[0]
        archived = _make_module_row(module_id=1, name="shelved", composer=first, ref="u/x/1")
        archived["archived_at"] = "2026-07-19T00:00:00+00:00"
        client, _, _ = _build_app(agents=[], module_rows=[archived])
        r = self._post(client)
        assert r.status_code == 201
        assert r.json()["composer_name"] != first  # archived persona stayed reserved

    def test_create_module_composer_fallback_when_pool_exhausted(self):
        """Every pool name taken → graceful 'Composer #N' fallback."""
        from orchestrator.host.fleet import COMPOSERS
        rows = [
            _make_module_row(module_id=i + 1, name=f"mod-{i}", composer=c, ref=f"u/x/{i}")
            for i, c in enumerate(COMPOSERS)
        ]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = self._post(client)
        assert r.status_code == 201
        assert r.json()["composer_name"] == f"Composer #{len(rows) + 1}"

    def test_create_module_composer_override_respected(self):
        client, _, _ = _build_app(agents=[])
        r = self._post(client, composer_name="Satie")
        assert r.status_code == 201
        assert r.json()["composer_name"] == "Satie"

    def test_create_module_bad_runnable_returns_422(self):
        """A ref the live workspace doesn't have → 422, nothing inserted."""
        client, db, _ = _build_app(agents=[])
        r = self._post(client, runnable_ref="u/missing/nope")
        assert r.status_code == 422
        assert "u/missing/nope" in r.json()["detail"]
        assert db.list_modules() == []

    def test_create_module_flow_ref_is_valid(self):
        """Validation must accept FLOW refs too (discovery covers scripts+flows)."""
        client, _, _ = _build_app(agents=[])
        r = self._post(client, runnable_ref="f/test/flow")
        assert r.status_code == 201

    def test_create_module_validates_against_requested_workspace(self):
        factory = FakeAdapterFactory()
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = self._post(client, engine_workspace="ws-check")
        assert r.status_code == 201
        assert factory.for_module_calls[-1]["engine_workspace"] == "ws-check"

    def test_create_module_unknown_engine_returns_422(self):
        client, db, _ = _build_app(agents=[])
        r = self._post(client, engine="n8n")
        assert r.status_code == 422
        assert db.list_modules() == []

    def test_create_module_duplicate_name_returns_409(self):
        # Default name derives from the ref's last segment ("script") → collides.
        rows = [_make_module_row(module_id=1, name="script")]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = self._post(client)
        assert r.status_code == 409

    def test_create_module_bad_zone_returns_422(self):
        client, _, _ = _build_app(agents=[])
        r = self._post(client, apply_zone="purple")
        assert r.status_code == 422


class TestPatchModule:

    def test_patch_module_updates_config_fields(self):
        rows = [_make_module_row(module_id=7)]
        client, db, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch(
            "/modules/7",
            json={"apply_zone": "green", "compute_config": {"provider": "ollama"}},
        )
        assert r.status_code == 200
        out = r.json()
        assert out["apply_zone"] == "green"
        assert out["compute"] == {"provider": "ollama"}
        assert db.get_module(7)["apply_zone"] == "green"

    def test_patch_module_workspace_change_persists_and_reloads(self):
        hub = EventHub()
        q = hub.subscribe()
        rows = [_make_module_row(module_id=7)]
        client, db, _ = _build_app(agents=[], module_rows=rows, hub=hub)
        r = client.patch("/modules/7", json={"engine_workspace": "ws-new"})
        assert r.status_code == 200
        assert r.json()["engine_workspace"] == "ws-new"
        assert db.get_module(7)["engine_workspace"] == "ws-new"
        assert "registry_reloaded" in _drain_event_types(q)

    def test_patch_module_partial_leaves_other_fields(self):
        """exclude_unset: only SENT fields reach the db update."""
        rows = [_make_module_row(module_id=7, composer="Bach")]
        client, db, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"apply_zone": "green"})
        assert r.status_code == 200
        assert db.update_module_calls == [{"module_id": 7, "apply_zone": "green"}]
        assert r.json()["composer_name"] == "Bach"

    def test_patch_module_missing_returns_404(self):
        client, _, _ = _build_app(agents=[])
        r = client.patch("/modules/999", json={"apply_zone": "green"})
        assert r.status_code == 404

    def test_patch_module_empty_body_returns_422(self):
        rows = [_make_module_row(module_id=7)]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={})
        assert r.status_code == 422

    def test_patch_module_bad_zone_returns_422(self):
        rows = [_make_module_row(module_id=7)]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"apply_zone": "purple"})
        assert r.status_code == 422


class TestPatchComputeConfig:
    """U-19 — PATCH compute_config drives the agent's NEXT LLM call.

    These run against the REAL AgentRegistry (fake db/adapters/providers), so
    they prove the actual switch mechanism: PATCH persists the config, the
    handler reloads the registry, and the rebuilt agent holds a provider built
    from the NEW config.
    """

    class _RecordingCompute(ComputeProvider):
        def __init__(self, built_from):
            self.built_from = built_from
            self.calls: list[dict] = []

        def complete(self, *, system, user, tier=Tier.CHEAP, max_tokens=800,
                     json_mode=False):
            self.calls.append({"tier": tier})
            return ComputeResult(text="ok", model="fake")

    def _real_registry_app(self, module_id=7):
        from orchestrator.host.registry import AgentRegistry

        db = FakeDb(module_rows=[_make_module_row(module_id=module_id)])
        factory_calls: list = []

        def provider_factory(cfg):
            factory_calls.append(cfg)
            return self._RecordingCompute(cfg)

        registry = AgentRegistry(
            db=db,
            adapter_factory=FakeAdapterFactory(),
            provider_factory=provider_factory,
            embed=_fake_embed,
        )
        registry.load()
        deps = HostDeps(
            db=db,
            registry=registry,
            hub=EventHub(),
            poller=None,
            fq=FakeFq(),
            run_db=_direct_run_db,
            adapter_factory=FakeAdapterFactory(),
            memory_embed=_fake_embed,
        )
        client = TestClient(create_app(deps), raise_server_exceptions=False)
        return client, db, registry, factory_calls

    def test_patch_compute_config_switches_provider(self):
        client, _, registry, factory_calls = self._real_registry_app()
        before = registry.get_by_module_id(7).model.compute
        new_cfg = {"provider": "anthropic", "strong_model": "claude-x"}

        r = client.patch("/modules/7", json={"compute_config": new_cfg})

        assert r.status_code == 200
        assert r.json()["compute"] == new_cfg
        after = registry.get_by_module_id(7).model.compute
        assert after is not before
        assert after.built_from == new_cfg
        assert factory_calls[-1] == new_cfg

    def test_patch_compute_tier_override_drives_next_converse(self):
        """PATCH a per-verb tier override, then converse THROUGH THE HOST —
        the rebuilt agent's very next LLM call must use the overridden tier."""
        client, _, registry, _ = self._real_registry_app()
        r = client.patch(
            "/modules/7",
            json={"compute_config": {"provider": "ollama",
                                     "tiers": {"converse": "strong"}}},
        )
        assert r.status_code == 200

        r = client.post("/modules/7/converse", json={"message": "status?"})
        assert r.status_code == 200
        compute = registry.get_by_module_id(7).model.compute
        # The SET of tiers, not a positional list: the override must hold for
        # every call converse makes, however many that turns out to be.
        assert {c["tier"] for c in compute.calls} == {Tier.STRONG}

    def test_patch_without_compute_config_keeps_provider_config(self):
        """A PATCH that doesn't touch compute_config must rebuild the agent
        from the UNCHANGED config (reload is config-driven, not lossy)."""
        client, _, registry, factory_calls = self._real_registry_app()
        r = client.patch("/modules/7", json={"composer_name": "Holst"})
        assert r.status_code == 200
        assert factory_calls[-1] is None  # row's compute_config untouched
        assert registry.get_by_module_id(7).model.compute.built_from is None


class TestGlobalContext:
    """U-20b — the operator-authored fleet-wide context store."""

    def test_global_context_get_defaults_empty(self):
        client, _, _ = _build_app(agents=[])
        r = client.get("/global-context")
        assert r.status_code == 200
        body = r.json()
        assert body["content"] == ""
        assert body["max_chars"] > 0

    def test_global_context_put_persists_roundtrip(self):
        client, db, _ = _build_app(agents=[])
        r = client.put("/global-context", json={"content": "Team glossary: …"})
        assert r.status_code == 200
        assert r.json()["content"] == "Team glossary: …"
        assert db.global_context == "Team glossary: …"
        assert client.get("/global-context").json()["content"] == "Team glossary: …"

    def test_global_context_put_over_cap_returns_422(self):
        from orchestrator.agents.prompts import GLOBAL_CONTEXT_MAX_CHARS
        client, db, _ = _build_app(agents=[])
        r = client.put(
            "/global-context",
            json={"content": "x" * (GLOBAL_CONTEXT_MAX_CHARS + 1)},
        )
        assert r.status_code == 422
        assert db.global_context == ""  # nothing reached the store

    def test_global_context_put_at_cap_is_accepted(self):
        from orchestrator.agents.prompts import GLOBAL_CONTEXT_MAX_CHARS
        client, _, _ = _build_app(agents=[])
        r = client.put(
            "/global-context", json={"content": "x" * GLOBAL_CONTEXT_MAX_CHARS}
        )
        assert r.status_code == 200

    def test_global_context_put_clears_with_empty_string(self):
        client, db, _ = _build_app(agents=[])
        db.global_context = "old"
        r = client.put("/global-context", json={"content": ""})
        assert r.status_code == 200
        assert db.global_context == ""


class TestControlPlaneReviewFixes:
    """Regression tests for the U-13a adversarial-review findings."""

    # --- 🔴 PATCH explicit null on NOT-NULL columns must 422, not 500 ------ #

    def test_patch_module_null_apply_zone_returns_422(self):
        rows = [_make_module_row(module_id=7)]
        client, db, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"apply_zone": None})
        assert r.status_code == 422
        assert "apply_zone" in r.json()["detail"]
        assert getattr(db, "update_module_calls", []) == []  # nothing reached the db

    def test_patch_module_null_compute_config_returns_422(self):
        rows = [_make_module_row(module_id=7)]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"compute_config": None})
        assert r.status_code == 422

    def test_patch_module_null_composer_returns_422(self):
        rows = [_make_module_row(module_id=7)]
        client, _, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"composer_name": None})
        assert r.status_code == 422

    def test_patch_module_null_workspace_clears_override(self):
        """Nullable columns keep their clear-with-null semantics."""
        rows = [_make_module_row(module_id=7, engine_workspace="ws-old")]
        client, db, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"engine_workspace": None})
        assert r.status_code == 200
        assert r.json()["engine_workspace"] is None
        assert db.get_module(7)["engine_workspace"] is None

    def test_patch_module_null_secret_handle_clears(self):
        rows = [_make_module_row(module_id=7)]
        rows[0]["secret_handle"] = "OLD_HANDLE"
        client, db, _ = _build_app(agents=[], module_rows=rows)
        r = client.patch("/modules/7", json={"secret_handle": None})
        assert r.status_code == 200
        assert db.get_module(7)["secret_handle"] is None

    # --- 🟡 discovery adapters are uncached + closed after use ------------- #

    class _ClosableAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.closed = 0

        async def aclose(self):
            self.closed += 1

    def test_runnables_discovery_adapter_uncached_and_closed(self):
        adapter = self._ClosableAdapter()
        factory = FakeAdapterFactory(adapter=adapter)
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.get("/runnables", params={"workspace": "ws-x"})
        assert r.status_code == 200
        assert factory.cache_flags == [False]  # never enters the factory cache
        assert adapter.closed == 1             # caller-owned close ran

    def test_runnables_adapter_closed_even_on_engine_error(self):
        class ErroringClosable(self._ClosableAdapter):
            async def list_runnables(self):
                raise RuntimeError("boom with http://internal:8000?token=leak")

        adapter = ErroringClosable()
        factory = FakeAdapterFactory(adapter=adapter)
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.get("/runnables")
        assert r.status_code == 502
        assert adapter.closed == 1

    def test_create_module_discovery_adapter_closed(self):
        adapter = self._ClosableAdapter()
        factory = FakeAdapterFactory(adapter=adapter)
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.post("/modules", json={"runnable_ref": "u/test/script"})
        assert r.status_code == 201
        assert factory.cache_flags == [False]
        assert adapter.closed == 1

    # --- 🟡 ANY discovery failure → 502 with type name only (§4.3) --------- #

    def test_runnables_nonjson_engine_response_returns_502(self):
        """A ValueError (e.g. JSONDecodeError carrying the body) must map to a
        clean 502 naming only the exception type, never the payload."""
        class NonJsonAdapter(FakeAdapter):
            async def list_runnables(self):
                raise ValueError("Expecting value: <html>secret-gateway-page token=abc123</html>")

        factory = FakeAdapterFactory(adapter=NonJsonAdapter())
        client, _, _ = _build_app(agents=[], adapter_factory=factory)
        r = client.get("/runnables")
        assert r.status_code == 502
        assert "abc123" not in r.text
        assert "secret-gateway-page" not in r.text
        assert "ValueError" in r.json()["detail"]


# ============================================================================ #
# Module archive / unarchive (feature #6) — soft-shelve an agent
# ============================================================================ #

class TestModuleArchive:
    """Archiving drops a Module off the board and (via the registry reload)
    dormant-izes its agent; history is untouched and it is reversible. The list
    endpoint hides archived rows by default and surfaces them under
    ?archived=true. All covered against the fake db + fake registry."""

    def _seed(self, hub=None):
        rows = [
            _make_module_row(module_id=1, name="alpha", ref="u/x/a"),
            _make_module_row(module_id=2, name="beta", ref="u/x/b"),
        ]
        return _build_app(agents=[], module_rows=rows, hub=hub, reload_from_db=True)

    def test_archive_hides_from_board_and_surfaces_under_archived(self):
        hub = EventHub()
        q = hub.subscribe()
        client, db, _ = self._seed(hub=hub)

        r = client.post("/modules/1/archive")
        assert r.status_code == 200
        body = r.json()
        assert body["archived_at"] is not None
        assert body["agent_loaded"] is False
        assert body["status"] == "offline"
        # The reload was broadcast so open cockpits refresh live.
        assert "registry_reloaded" in _drain_event_types(q)
        # db actually stamped it.
        assert db.get_module(1)["archived_at"] is not None

        # Default list excludes it; the archived list contains exactly it.
        active_ids = {m["id"] for m in client.get("/modules").json()}
        assert active_ids == {2}
        archived_ids = {m["id"] for m in client.get("/modules?archived=true").json()}
        assert archived_ids == {1}

    def test_unarchive_restores_to_board(self):
        client, db, _ = self._seed()
        client.post("/modules/1/archive")
        assert {m["id"] for m in client.get("/modules").json()} == {2}

        r = client.post("/modules/1/unarchive")
        assert r.status_code == 200
        assert r.json()["archived_at"] is None
        assert {m["id"] for m in client.get("/modules").json()} == {1, 2}
        assert client.get("/modules?archived=true").json() == []
        assert db.get_module(1)["archived_at"] is None

    def test_archive_missing_module_returns_404(self):
        client, _, _ = self._seed()
        assert client.post("/modules/999/archive").status_code == 404
        assert client.post("/modules/999/unarchive").status_code == 404

    def test_archive_is_idempotent(self):
        client, _, _ = self._seed()
        assert client.post("/modules/1/archive").status_code == 200
        r2 = client.post("/modules/1/archive")
        assert r2.status_code == 200
        assert r2.json()["archived_at"] is not None
        assert {m["id"] for m in client.get("/modules?archived=true").json()} == {1}
