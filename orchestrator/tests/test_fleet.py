"""The fleet's rules, without HTTP: a Module and its agent change together."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from orchestrator.host.adapters import UnknownEngine
from orchestrator.host.events import EventHub
from orchestrator.host.fleet import (
    COMPOSERS,
    DiscoveryUnavailable,
    EngineUnavailable,
    Fleet,
    InvalidModule,
    ModuleNotFound,
    NameTaken,
)

pytestmark = pytest.mark.asyncio


class Rows:
    """The Module table."""

    def __init__(self):
        self.rows: dict[int, dict] = {}

    def list_modules(self, include_archived=False):
        return [
            dict(r) for r in self.rows.values() if include_archived or not r["archived_at"]
        ]

    def get_module(self, module_id):
        return self.rows.get(module_id)

    def get_module_by_name(self, name):
        return next((r for r in self.rows.values() if r["name"] == name), None)

    def create_module(self, **fields):
        row = {"id": len(self.rows) + 1, "archived_at": None, **fields}
        self.rows[row["id"]] = row
        return dict(row)

    def update_module(self, module_id, **fields):
        self.rows[module_id].update(fields)
        return dict(self.rows[module_id])

    def set_module_archived(self, module_id, archived):
        self.rows[module_id]["archived_at"] = "now" if archived else None
        return dict(self.rows[module_id])


class Agents:
    """The registry: whatever the rows said when it last looked."""

    def __init__(self, rows: Rows):
        self._rows = rows
        self.running: dict[int, dict] = {}

    def reload(self):
        self.running = {r["id"]: r for r in self._rows.list_modules()}
        return len(self.running)


class Engine:
    """An adapter factory whose engine has the given runnables."""

    def __init__(self, *refs: str, error: Exception | None = None):
        self._refs, self._error = refs, error
        self.open = 0
        self.asked_for: list[dict] = []

    def for_module(self, module, *, cache=True):
        assert cache is False, "a workspace from a request must not be kept"
        self.asked_for.append(module)
        if module["engine_adapter"] != "windmill":
            raise UnknownEngine(module["engine_adapter"])
        self.open += 1
        return self

    async def list_runnables(self):
        if self._error:
            raise self._error
        return [SimpleNamespace(ref=r) for r in self._refs]

    async def aclose(self):
        self.open -= 1


async def _run_db(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _fleet(engine: Engine | None = None):
    rows, hub = Rows(), EventHub()
    agents = Agents(rows)
    engine = engine or Engine("f/a/one", "f/a/two", "f/b/one")
    fleet = Fleet(
        db=rows, registry=agents, hub=hub, run_db=_run_db, adapter_factory=engine
    )
    return fleet, rows, agents, hub.subscribe()


async def test_a_new_module_has_a_name_a_composer_and_a_running_agent():
    fleet, _, agents, heard = _fleet()

    row = await fleet.create(runnable_ref="f/a/one", engine="Windmill", apply_zone="yellow")

    assert (row["name"], row["composer_name"]) == ("one", COMPOSERS[0])
    assert row["engine_adapter"] == "windmill"
    assert row["id"] in agents.running
    assert heard.get_nowait() == {"type": "registry_reloaded", "data": {"agents": 1}}


async def test_a_runnable_the_engine_does_not_have_is_refused():
    fleet, rows, _, heard = _fleet()

    with pytest.raises(InvalidModule, match="not found in workspace ws-1"):
        await fleet.create(runnable_ref="f/nope", engine="windmill", engine_workspace="ws-1")

    assert rows.rows == {} and heard.empty()


async def test_a_taken_name_is_refused():
    fleet, rows, _, _ = _fleet()
    await fleet.create(runnable_ref="f/a/one", engine="windmill")

    with pytest.raises(NameTaken):
        await fleet.create(runnable_ref="f/b/one", engine="windmill")

    assert len(rows.rows) == 1


async def test_modules_created_together_get_different_composers():
    fleet, rows, _, _ = _fleet()

    await asyncio.gather(
        fleet.create(runnable_ref="f/a/one", engine="windmill"),
        fleet.create(runnable_ref="f/a/two", engine="windmill"),
    )

    assert len({r["composer_name"] for r in rows.rows.values()}) == 2


async def test_an_archived_module_keeps_its_composer():
    fleet, _, _, _ = _fleet()
    first = await fleet.create(runnable_ref="f/a/one", engine="windmill")
    await fleet.archive(first["id"])

    second = await fleet.create(runnable_ref="f/a/two", engine="windmill")

    assert second["composer_name"] == COMPOSERS[1]


async def test_a_change_reaches_the_agent():
    fleet, _, agents, _ = _fleet()
    row = await fleet.create(runnable_ref="f/a/one", engine="windmill", apply_zone="yellow")

    await fleet.change(row["id"], {"apply_zone": "red"})

    assert agents.running[row["id"]]["apply_zone"] == "red"


async def test_what_a_change_may_clear():
    fleet, rows, _, _ = _fleet()
    row = await fleet.create(
        runnable_ref="f/a/one", engine="windmill", engine_workspace="ws", apply_zone="green"
    )

    await fleet.change(row["id"], {"engine_workspace": None})
    assert rows.rows[row["id"]]["engine_workspace"] is None
    with pytest.raises(InvalidModule, match="apply_zone"):
        await fleet.change(row["id"], {"apply_zone": None})
    with pytest.raises(InvalidModule):
        await fleet.change(row["id"], {})


async def test_archiving_stops_the_agent_and_restoring_starts_it():
    fleet, _, agents, _ = _fleet()
    module_id = (await fleet.create(runnable_ref="f/a/one", engine="windmill"))["id"]

    await fleet.archive(module_id)
    assert module_id not in agents.running

    await fleet.restore(module_id)
    assert module_id in agents.running


async def test_an_unknown_module_is_not_found_and_nothing_reloads():
    fleet, _, _, heard = _fleet()
    for attempt in (fleet.archive(9), fleet.restore(9), fleet.change(9, {"apply_zone": "red"})):
        with pytest.raises(ModuleNotFound):
            await attempt
    assert heard.empty()


async def test_a_slow_reload_never_undoes_a_later_change():
    """It read the rows before the change. Finishing after it, it used to put the
    old agents back."""
    fleet, _, agents, _ = _fleet()
    row = await fleet.create(runnable_ref="f/a/one", engine="windmill", apply_zone="green")
    has_read, may_finish = threading.Event(), threading.Event()
    quick = agents.reload

    def slow_once():
        agents.reload = quick
        seen = {r["id"]: r for r in agents._rows.list_modules()}
        has_read.set()
        may_finish.wait(timeout=5)
        agents.running = seen
        return len(seen)

    agents.reload = slow_once
    reloading = asyncio.create_task(fleet.reload())
    await asyncio.to_thread(has_read.wait, 5)
    changing = asyncio.create_task(fleet.change(row["id"], {"apply_zone": "red"}))
    await asyncio.sleep(0.05)  # long enough to overtake, if nothing stopped it
    may_finish.set()
    await asyncio.gather(reloading, changing)

    assert agents.running[row["id"]]["apply_zone"] == "red"


class TestDiscovery:
    async def test_it_closes_what_it_opened_even_when_the_engine_fails(self):
        for error in (None, RuntimeError("token abc123 rejected")):
            engine = Engine("f/a/one", error=error)
            fleet, *_ = _fleet(engine)
            try:
                await fleet.discover("windmill", "ws-1")
            except EngineUnavailable as e:
                assert "abc123" not in str(e), "an engine error can hold a credential"
                assert "RuntimeError" in str(e)
            assert engine.asked_for[0]["engine_workspace"] == "ws-1"
            assert engine.open == 0

    async def test_an_unknown_engine_is_refused(self):
        fleet, *_ = _fleet()
        with pytest.raises(InvalidModule, match="unknown engine 'n8n'"):
            await fleet.discover("n8n", None)

    async def test_a_host_without_a_factory_says_so(self):
        fleet = Fleet(db=Rows(), registry=None, hub=EventHub(), run_db=_run_db)
        with pytest.raises(DiscoveryUnavailable):
            await fleet.discover("windmill", None)
