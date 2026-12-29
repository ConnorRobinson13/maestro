"""A model call takes seconds to minutes. It must not stop the host meanwhile.

#7: the call ran on the event loop, so one diagnosis froze every route, the
WebSocket and the other drain workers until the model answered.

Each fake below blocks its thread until the loop gets a turn. On the loop itself
that turn never comes, and the wait times out.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from adapters.base import FailureEvent
from orchestrator.agents.compute import ComputeProvider, ComputeResult
from orchestrator.agents.module_agent import Diagnosis, ModuleAgent

from .test_module_agent import FakeAdapter, FakeDb, _make_artifact, _module

pytestmark = pytest.mark.asyncio


class LoopProbe:
    """Records whether the loop ran while a caller was blocked on us."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.answers: list[bool] = []

    def block_until_the_loop_runs(self) -> None:
        turned = threading.Event()
        self.loop.call_soon_threadsafe(turned.set)
        self.answers.append(turned.wait(timeout=1))


class SlowCompute(ComputeProvider):
    def __init__(self, probe: LoopProbe):
        self._probe = probe

    def complete(self, **_) -> ComputeResult:
        self._probe.block_until_the_loop_runs()
        return ComputeResult(
            text=json.dumps({"root_cause": "r", "fix": "f", "summary": "s", "confidence": 0.5}),
            model="slow",
        )


def _agent(probe: LoopProbe, *, slow_embed: bool = False) -> ModuleAgent:
    def embed(text, mode):
        if slow_embed:
            probe.block_until_the_loop_runs()
        return [0.0] * 768

    return ModuleAgent(
        module=_module(), adapter=FakeAdapter(), compute=SlowCompute(probe),
        db=FakeDb(), embed=embed,
    )


async def _diagnose(agent):
    await agent.diagnose(FailureEvent(runnable_ref="u/test/test_script", job_id="j", error="e"))


async def _converse(agent):
    await agent.converse("how are you?")


async def _propose(agent):
    await agent.propose(
        Diagnosis(root_cause="r", summary="s", suggested_fix="f", confidence=0.5)
    )


@pytest.mark.parametrize("verb", [_diagnose, _converse, _propose])
async def test_the_loop_runs_while_the_model_thinks(verb):
    probe = LoopProbe()

    await verb(_agent(probe))

    assert probe.answers == [True]


@pytest.mark.parametrize("verb", [_diagnose, _converse])
async def test_the_loop_runs_while_text_is_embedded(verb):
    probe = LoopProbe()

    await verb(_agent(probe, slow_embed=True))

    assert probe.answers and all(probe.answers)


async def test_the_loop_runs_while_an_apply_is_remembered():
    probe = LoopProbe()

    outcome = await _agent(probe, slow_embed=True).apply(_make_artifact(), approved=True)

    assert outcome.status == "applied"
    assert probe.answers == [True]
