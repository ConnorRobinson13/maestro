"""Unit tests for U-24 observability + per-agent LLM cost.

Three surfaces, all with injected fakes — no live Postgres/Ollama/Claude:

  1. Cost recording — every ComputeProvider.complete() a verb makes lands one
     llm-bearing event (diagnose -> diagnosis event, converse -> conversation
     event, propose -> a dedicated 'health' event). Ollama (cost 0.0, tokens
     set) and Claude (priced) both record faithfully.
  2. GET /costs — per-Module summary + fleet total, db.cost_summary stubbed.
  3. GET /metrics — Prometheus text format incl. the failure-queue depth gauge,
     with the DB stubbed and resilient when the DB raises.

A single live-DB integration test (marked `integration`, skipped by
`pytest -m "not integration"`) proves the real cost_summary SQL SUMs payloads.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from adapters.base import ApplyResult, Capability, EngineAdapter, FailureEvent, Runnable, Source
from orchestrator.agents.compute import ComputeProvider, ComputeResult, Tier
from orchestrator.agents.module_agent import ModuleAgent, _llm_meta
from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EventHub


# ============================================================================ #
# Fakes
# ============================================================================ #
class FakeAdapter(EngineAdapter):
    engine_name = "fake"

    def capabilities(self):
        return {
            Capability.READ_SOURCE, Capability.HISTORY,
            Capability.WRITE_SOURCE, Capability.WATCH,
        }

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        return []

    async def get_source(self, runnable):
        return Source(runnable_ref=runnable.ref, content="print('x')", version="v1")

    async def write_source(self, proposal):
        return ApplyResult(runnable_ref=proposal.runnable_ref, new_version="v2")

    async def list_runnables(self):
        return [Runnable(ref="u/t/s", kind="script", name="u/t/s")]


class FakeCompute(ComputeProvider):
    """Returns a fixed ComputeResult; diagnose needs JSON-parseable text.

    Counts calls so the recording tests can assert the U-24 invariant as a
    RATIO — one llm-bearing event per `complete()` — instead of hard-coding how
    many calls a verb makes. A verb that grows a second LLM step should still
    account for its spend, not fail an arithmetic assertion.
    """

    def __init__(self, result: ComputeResult):
        self._result = result
        self.calls = 0

    def complete(self, *, system, user, tier=Tier.CHEAP, max_tokens=800, json_mode=False):
        self.calls += 1
        return self._result


# A local Ollama call: zero cost, but real token counts.
OLLAMA = ComputeResult(
    text=json.dumps({"root_cause": "boom", "fix": "guard", "summary": "s", "confidence": 0.7}),
    model="qwen2.5-coder", cost_usd=0.0, input_tokens=120, output_tokens=45, duration_ms=900,
)
# A hosted Claude call: priced.
CLAUDE = ComputeResult(
    text=json.dumps({"root_cause": "boom", "fix": "guard", "summary": "s", "confidence": 0.7}),
    model="claude-sonnet", cost_usd=0.0123, input_tokens=200, output_tokens=90, duration_ms=1400,
)


class FakeDb:
    """Captures append_event / insert_proposal; stubs memory + global context."""

    def __init__(self):
        self.events: list[dict] = []
        self._next_event = 1
        self._next_prop = 1

    def append_event(self, *, module_id, kind, payload, summary=None):
        row = {"id": self._next_event, "module_id": module_id, "kind": kind,
               "payload": payload, "summary": summary}
        self._next_event += 1
        self.events.append(row)
        return row

    def insert_proposal(self, **kw):
        row = {"id": self._next_prop, **kw}
        self._next_prop += 1
        return row

    def get_global_context(self):
        return ""

    def memory_search(self, *, module_id, embedding, k=10):
        return []

    def memory_upsert(self, *, module_id, kind, content, embedding):
        return True

    def events_with_llm(self):
        return [e for e in self.events if "llm" in (e["payload"] or {})]


def _fake_embed(text, mode="document"):
    return [0.0] * 768


def _module_row(module_id=1):
    return {
        "id": module_id, "name": "crm-nudge", "composer_name": "Bach",
        "runnable_ref": "u/t/s", "engine_adapter": "fake", "apply_zone": "yellow",
        "agent_state": {}, "compute_config": None,
    }


def _agent(result: ComputeResult):
    db = FakeDb()
    agent = ModuleAgent(
        module=_module_row(), adapter=FakeAdapter(), compute=FakeCompute(result),
        db=db, embed=_fake_embed,
    )
    return agent, db


def _event(err="KeyError"):
    return FailureEvent(runnable_ref="u/t/s", job_id="j1", error=err, occurred_at=None)


# ============================================================================ #
# 1. Cost recording — one llm-bearing event per ComputeProvider.complete()
# ============================================================================ #
class TestCostRecording:
    pytestmark = pytest.mark.asyncio

    async def test_diagnose_records_llm_on_diagnosis_event(self):
        agent, db = _agent(OLLAMA)
        await agent.diagnose(_event())
        diag = [e for e in db.events if e["kind"] == "diagnosis"]
        assert len(diag) == 1
        llm = diag[0]["payload"]["llm"]
        assert llm["verb"] == "diagnose"
        assert llm["cost_usd"] == 0.0
        assert llm["input_tokens"] == 120 and llm["output_tokens"] == 45
        assert llm["model"] == "qwen2.5-coder"
        # One llm-bearing event per complete() call, so a SUM over
        # payload->'llm' never double-counts (and never misses a call).
        assert len(db.events_with_llm()) == agent.compute.calls

    async def test_converse_records_llm_on_conversation_event(self):
        agent, db = _agent(OLLAMA)
        await agent.converse("why did it fail?")
        conv = [e for e in db.events if e["kind"] == "conversation"]
        assert len(conv) == 1
        llm = conv[0]["payload"]["llm"]
        assert llm["verb"] == "converse"
        assert llm["input_tokens"] == 120
        assert len(db.events_with_llm()) == agent.compute.calls

    async def test_propose_records_llm_on_dedicated_event(self):
        agent, db = _agent(OLLAMA)
        diag = await agent.diagnose(_event())
        db.events.clear()          # isolate the propose call's recording
        agent.compute.calls = 0    # ...and its call count
        await agent.propose(diag)
        with_llm = db.events_with_llm()
        assert len(with_llm) == agent.compute.calls, (
            "propose must record one llm event per complete() call"
        )
        assert with_llm, "propose must make at least one llm call"
        rec = with_llm[0]
        assert rec["kind"] == "health"  # reuses an existing enum value, no migration
        assert rec["payload"]["llm"]["verb"] == "propose"
        assert rec["payload"].get("llm_call") is True

    async def test_claude_records_priced_cost(self):
        agent, db = _agent(CLAUDE)
        await agent.diagnose(_event())
        llm = [e for e in db.events if e["kind"] == "diagnosis"][0]["payload"]["llm"]
        assert llm["cost_usd"] == pytest.approx(0.0123)
        assert llm["model"] == "claude-sonnet"

    async def test_llm_recording_failure_never_sinks_propose(self):
        """A db fault in the telemetry write must not crash the verb (best-effort)."""
        agent, db = _agent(OLLAMA)
        diag = await agent.diagnose(_event())

        def _boom(**kw):
            if kw.get("kind") == "health":
                raise RuntimeError("db down")
            return db.__class__.append_event(db, **kw)

        agent.db.append_event = _boom  # type: ignore[assignment]
        # Should not raise despite the telemetry event failing.
        artifact = await agent.propose(diag)
        assert artifact.proposal_id is not None


def test_llm_meta_shape():
    meta = _llm_meta(CLAUDE, "diagnose", Tier.STRONG)
    assert set(meta) == {
        "verb", "tier", "model", "input_tokens", "output_tokens",
        "cost_usd", "duration_ms",
    }
    assert isinstance(meta["cost_usd"], float)
    assert isinstance(meta["input_tokens"], int)


# ============================================================================ #
# 2 + 3. Host endpoints — /costs and /metrics
# ============================================================================ #
_COST_SUMMARY = {
    "modules": [
        {"module_id": 1, "name": "crm-nudge", "composer_name": "Bach",
         "calls": 3, "input_tokens": 300, "output_tokens": 120, "cost_usd": 0.0123},
        {"module_id": 2, "name": "news-digest", "composer_name": "Chopin",
         "calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
    ],
    "total": {"calls": 3, "input_tokens": 300, "output_tokens": 120, "cost_usd": 0.0123},
}


class _CostDb:
    """Stub exposing only the read helpers /costs and /metrics need."""

    def __init__(self, *, raise_on=None):
        self._raise_on = raise_on or set()
        self.since_seen = "unset"

    def cost_summary(self, since=None):
        self.since_seen = since
        return _COST_SUMMARY

    def events_count_by_kind(self):
        if "events" in self._raise_on:
            raise RuntimeError("db down")
        return {"diagnosis": 5, "conversation": 2, "health": 3}

    def llm_cost_by_model(self):
        if "llm" in self._raise_on:
            raise RuntimeError("db down")
        return [
            {"module": "crm-nudge", "model": "qwen2.5-coder",
             "cost_usd": 0.0, "input_tokens": 300, "output_tokens": 120},
            {"module": "crm-nudge", "model": "claude-sonnet",
             "cost_usd": 0.0123, "input_tokens": 200, "output_tokens": 90},
        ]


class _CostFq:
    def __init__(self, *, raise_it=False):
        self._raise = raise_it

    def queue_depth(self):
        if self._raise:
            raise RuntimeError("db down")
        return {"pending": 2, "processing": 1, "dead": 4}


class _EmptyRegistry:
    def load(self):
        return 0

    def get_by_module_id(self, mid):
        return None

    def __len__(self):
        return 0


async def _direct_run_db(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _client(db, fq):
    deps = HostDeps(
        db=db, registry=_EmptyRegistry(), hub=EventHub(), poller=None,
        fq=fq, run_db=_direct_run_db, adapter_factory=None,
    )
    return TestClient(create_app(deps), raise_server_exceptions=False)


class TestCostsEndpoint:
    def test_costs_returns_modules_and_total(self):
        db = _CostDb()
        client = _client(db, _CostFq())
        r = client.get("/costs")
        assert r.status_code == 200
        body = r.json()
        assert body["total"]["cost_usd"] == 0.0123
        assert [m["name"] for m in body["modules"]] == ["crm-nudge", "news-digest"]
        assert db.since_seen is None

    def test_costs_passes_since_window(self):
        db = _CostDb()
        client = _client(db, _CostFq())
        client.get("/costs?since=2026-07-01T00:00:00Z")
        assert db.since_seen == "2026-07-01T00:00:00Z"


class TestMetricsEndpoint:
    def test_metrics_text_format_with_queue_depth(self):
        client = _client(_CostDb(), _CostFq())
        r = client.get("/metrics")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/plain")
        text = r.text
        # Queue-depth gauge, all statuses present (zero-filled where absent).
        assert 'maestro_failure_queue_depth{status="pending"} 2.0' in text
        assert 'maestro_failure_queue_depth{status="dead"} 4.0' in text
        assert 'maestro_failure_queue_depth{status="handled"} 0.0' in text
        # Events + LLM cost gauges are exported too.
        assert "maestro_events_total" in text
        assert "maestro_llm_cost_usd" in text
        assert 'model="claude-sonnet"' in text

    def test_metrics_resilient_when_db_down(self):
        # Every DB source raises — the scrape must still return 200 text, never 500.
        client = _client(_CostDb(raise_on={"events", "llm"}), _CostFq(raise_it=True))
        r = client.get("/metrics")
        assert r.status_code == 200
        assert "maestro_http_requests_total" in r.text or r.text is not None

    def test_request_counter_increments(self):
        client = _client(_CostDb(), _CostFq())
        client.get("/health")
        r = client.get("/metrics")
        # The /health GET was counted by the middleware.
        assert 'maestro_http_requests_total{method="GET",status="200"}' in r.text


# ============================================================================ #
# Integration — real cost_summary SQL against a THROWAWAY database (opt-in).
# Never touches the populated dev DB (U-21 discipline): a fresh database is
# created on the same server, the migration chain builds the schema, and the
# database is dropped afterwards.
# ============================================================================ #
@pytest.mark.integration
class TestCostSummaryThrowawayDB:
    @pytest.fixture()
    def throwaway_db(self, monkeypatch):
        import uuid

        import psycopg2

        from maestro.db import _load_env

        _load_env()
        admin = os.environ.get("DATABASE_URL")
        if not admin:
            pytest.skip("no DATABASE_URL — integration test needs live Postgres")
        try:
            conn = psycopg2.connect(admin)
        except psycopg2.Error:
            pytest.skip("DATABASE_URL not reachable")
        conn.autocommit = True  # CREATE/DROP DATABASE can't run in a transaction
        dbname = f"maestro_cost_test_{uuid.uuid4().hex[:10]}"
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{dbname}"')
        base, _, _ = admin.rpartition("/")
        url = f"{base}/{dbname}"
        try:
            from maestro.migrate import apply_all

            apply_all(url, echo=lambda *_: None)  # full schema on the fresh DB
            # Pools are keyed on the resolved DATABASE_URL — point it at the
            # throwaway for the duration of the test and the data layer's
            # connections can only land there.
            monkeypatch.setenv("DATABASE_URL", url)
            yield url
        finally:
            with conn.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
            conn.close()

    def test_cost_summary_sums_llm_payloads(self, throwaway_db):
        from maestro import db as mdb

        mod = mdb.create_module(
            name="u24-cost-itest", engine_adapter="fake",
            runnable_ref="u/t/cost", composer_name="Bach",
        )
        mdb.append_event(
            module_id=mod["id"], kind="diagnosis",
            payload={"llm": _llm_meta(CLAUDE, "diagnose", "strong")},
            summary="itest",
        )
        # Propose-style telemetry event: counted by cost_summary…
        mdb.append_event(
            module_id=mod["id"], kind="health",
            payload={"llm": _llm_meta(CLAUDE, "propose", "strong"), "llm_call": True},
            summary="llm call — propose",
        )
        summary = mdb.cost_summary()
        row = next(m for m in summary["modules"] if m["module_id"] == mod["id"])
        assert row["calls"] == 2
        assert row["cost_usd"] == pytest.approx(2 * 0.0123)
        assert row["input_tokens"] == 400

        # Archived Modules are excluded from the fleet spend (rows AND total):
        # an archived Module with real spend must not appear or inflate the total.
        arch = mdb.create_module(
            name="u24-cost-archived", engine_adapter="fake",
            runnable_ref="u/t/cost-arch", composer_name="Bach",
        )
        mdb.append_event(
            module_id=arch["id"], kind="diagnosis",
            payload={"llm": _llm_meta(CLAUDE, "diagnose", "strong")},
            summary="itest-archived",
        )
        before = mdb.cost_summary()["total"]
        assert any(m["module_id"] == arch["id"] for m in mdb.cost_summary()["modules"])
        mdb.set_module_archived(arch["id"], True)
        after = mdb.cost_summary()
        assert not any(m["module_id"] == arch["id"] for m in after["modules"])
        assert after["total"]["cost_usd"] == pytest.approx(before["cost_usd"] - 0.0123)
        assert after["total"]["calls"] == before["calls"] - 1

        # …and the /metrics spend surface agrees — llm_cost_by_model drops the
        # archived Module too, so /costs and /metrics never diverge.
        by_model = mdb.llm_cost_by_model()
        assert all(r["module"] != "u24-cost-archived" for r in by_model)
        assert any(r["module"] == "u24-cost-itest" for r in by_model)

        # …but EXCLUDED from the operator timeline by default (reviewer 🟡:
        # spend bookkeeping must not interleave with diagnosis/proposal rows).
        kinds = [e["kind"] for e in mdb.list_events(mod["id"])]
        assert kinds == ["diagnosis"]
        kinds_all = [e["kind"] for e in mdb.list_events(mod["id"], include_telemetry=True)]
        assert sorted(kinds_all) == ["diagnosis", "health"]
