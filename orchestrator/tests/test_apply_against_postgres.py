"""Applying a proposal, start to finish, against a real Postgres.

The lifecycle's own tests use a fake database, and a fake accepts whatever it is
told. #3 is what that hides: the agent recorded statuses the schema refused, so
every Apply that stopped short became a 500. These drive the real agent and the
real data layer; only the engine is faked.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from adapters.base import (
    ApplyResult,
    Capability,
    EngineAdapter,
    EngineConflict,
    Source,
)
from maestro import db as mdb
from maestro.db import transaction
from orchestrator.agents.module_agent import ModuleAgent, ProposalArtifact
from orchestrator.core.proposals import ProposalLifecycle

from .conftest import pg_skip_reason

_PG_SKIP_REASON = pg_skip_reason()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_PG_SKIP_REASON), reason=_PG_SKIP_REASON),
]


class ScriptedEngine(EngineAdapter):
    """Holds one source; `write_raises` is what the next write does instead."""

    def __init__(self, write_raises: Exception | None = None):
        self.source = "x = 1"
        self.version = "v1"
        self.write_raises = write_raises
        self.writes = 0

    def capabilities(self):
        return {Capability.READ_SOURCE, Capability.WRITE_SOURCE}

    async def get_source(self, runnable):
        return Source(
            runnable_ref=runnable.ref,
            content=self.source, language="python3", version=self.version
        )

    async def write_source(self, proposal):
        if self.write_raises is not None:
            raise self.write_raises
        self.writes += 1
        self.source = proposal.content
        self.version = f"v{self.writes + 1}"
        return ApplyResult(runnable_ref=proposal.runnable_ref, new_version=self.version)


class OneAgent:
    def __init__(self, agent):
        self._agent = agent

    def get_by_module_id(self, module_id):
        return self._agent if module_id == self._agent.module_id else None


@pytest.fixture()
def world():
    """(proposal, lifecycle, engine) over a throwaway Module."""
    made: list[int] = []

    def _build(*, impact="green", engine=None):
        engine = engine or ScriptedEngine()
        module = mdb.create_module(
            name=f"__test_apply_pg_{uuid.uuid4().hex[:8]}", engine_adapter="fake",
            runnable_ref="u/test/apply", composer_name="Bach", apply_zone="yellow",
        )
        made.append(module["id"])
        proposal = mdb.insert_proposal(
            module_id=module["id"], diff="d", rationale="r", confidence=0.9,
            new_content="x = 2", base_version="v1", impact=impact,
            impact_reasons=["test"], impact_verdict="assessed",
        )
        agent = ModuleAgent(
            module=module, adapter=engine, compute=None, db=mdb,
            embed=lambda text, mode: [0.0] * 768,
        )
        return proposal["id"], ProposalLifecycle(db=mdb, registry=OneAgent(agent)), engine

    yield _build

    with transaction() as s:
        for table in ("snapshots", "events", "proposals"):
            s.execute(f"DELETE FROM maestro.{table} WHERE module_id = ANY(%s)", (made,))
        s.execute("DELETE FROM maestro.modules WHERE id = ANY(%s)", (made,))


def _statuses_recorded(pid: int) -> list[str | None]:
    row = mdb.get_proposal(pid)
    return [
        e["payload"].get("status")
        for e in mdb.list_events(row["module_id"], "apply")
        if e["payload"].get("proposal_id") == pid
    ]


@pytest.mark.parametrize(
    ("impact", "raises", "expected"),
    [
        ("red", None, "blocked"),
        ("green", EngineConflict("moved on"), "conflict"),
        ("green", RuntimeError("engine down"), "failed"),
    ],
)
def test_an_apply_that_stops_short_is_recorded(world, impact, raises, expected):
    pid, lifecycle, engine = world(impact=impact, engine=ScriptedEngine(raises))

    outcome = asyncio.run(lifecycle.apply(pid, approved=True))

    assert outcome.status == expected
    row = mdb.get_proposal(pid)
    assert row["status"] == expected
    assert row["reviewed_at"] is not None
    assert _statuses_recorded(pid) == [expected]
    assert engine.writes == 0


def test_an_apply_that_lost_the_race_leaves_the_winner_rollbackable(world):
    """Two applies of one proposal reach the engine; one lands. The other used to
    stamp its conflict over 'applied', and then nothing could be rolled back."""
    pid, lifecycle, engine = world()
    agent = lifecycle.registry.get_by_module_id(mdb.get_proposal(pid)["module_id"])
    artifact = ProposalArtifact.from_row(mdb.get_proposal(pid))
    assert asyncio.run(lifecycle.apply(pid, approved=True)).status == "applied"
    engine.write_raises = EngineConflict("moved on")

    assert asyncio.run(agent.apply(artifact, approved=True)).status == "conflict"

    assert mdb.get_proposal(pid)["status"] == "applied"
    assert _statuses_recorded(pid).count("conflict") == 1, "the attempt is still on record"


def test_an_apply_then_a_rollback_restores_the_source(world):
    pid, lifecycle, engine = world()

    assert asyncio.run(lifecycle.apply(pid, approved=True)).status == "applied"
    assert engine.source == "x = 2"
    assert mdb.get_proposal(pid)["applied_version"] == "v2"

    asyncio.run(lifecycle.rollback(pid))

    assert engine.source == "x = 1"
    assert mdb.get_proposal(pid)["status"] == "rolled_back"
