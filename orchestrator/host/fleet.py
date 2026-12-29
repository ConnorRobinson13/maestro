"""The fleet — which Modules exist, and an agent running for each one.

A Module is a row; its operator agent is an object built from that row. Every
change here does both halves: write the row, rebuild the agents, tell the cockpit.
A caller cannot do the first and forget the rest.

Changes run one at a time. A reload reads every row and then swaps the agents in,
so of two running together the one that read first could finish last, and leave
agents built from rows that have since changed.

A change that cannot be made raises a `FleetRefused`. Nothing here knows HTTP.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .adapters import UnknownEngine
from .events import EventHub
from .registry import AgentRegistry

log = logging.getLogger(__name__)

# Names handed to new agents, in order. Once they are all taken it is
# "Composer #N". Cosmetic: nothing depends on them being unique.
COMPOSERS: tuple[str, ...] = (
    "Bach", "Mahler", "Chopin", "Liszt", "Brahms", "Holst",
    "Verdi", "Ravel", "Elgar", "Haydn", "Sibelius", "Dvorak",
)

# A change may clear the other fields back to their default. These have none.
_NEVER_NULL = ("composer_name", "compute_config", "apply_zone")


class FleetRefused(Exception):
    """The change could not be made; the message says why."""


class ModuleNotFound(FleetRefused):
    """No Module with that id."""


class NameTaken(FleetRefused):
    """Another Module already has this name."""


class InvalidModule(FleetRefused):
    """What was asked for makes no sense: an engine or a runnable that does not
    exist, a field that cannot be empty, or nothing to change."""


class EngineUnavailable(FleetRefused):
    """The engine could not be reached, or no credential for it was found."""


class DiscoveryUnavailable(FleetRefused):
    """This host was built without a way to reach engines it has no Module on."""


class Fleet:
    """`db` is maestro.db (or a fake); its sync calls go through `run_db`."""

    def __init__(
        self,
        *,
        db: Any,
        registry: AgentRegistry,
        hub: EventHub,
        run_db: Callable[..., Awaitable[Any]],
        adapter_factory: Any = None,
    ):
        self._db = db
        self._registry = registry
        self._hub = hub
        self._run_db = run_db
        self._adapter_factory = adapter_factory
        self._changing = asyncio.Lock()

    # ----- changes ---------------------------------------------------------- #
    async def create(
        self,
        *,
        runnable_ref: str,
        engine: str,
        engine_workspace: str | None = None,
        name: str | None = None,
        composer_name: str | None = None,
        **config: Any,
    ) -> dict:
        """Onboard a runnable the engine really has. Returns the Module's row.

        The name defaults to the last part of the ref, and the agent gets the
        next free composer.
        """
        engine = engine.lower()
        live = {r.ref for r in await self.discover(engine, engine_workspace)}
        if runnable_ref not in live:
            raise InvalidModule(
                f"runnable {runnable_ref!r} not found in "
                f"workspace {engine_workspace or '<default>'}"
            )

        name = name or runnable_ref.rsplit("/", 1)[-1]
        taken = NameTaken(f"module name {name!r} already exists — pass an explicit name")
        async with self._changing:
            if await self._run_db(self._db.get_module_by_name, name):
                raise taken
            row = await self._run_db(
                self._db.create_module,
                name=name,
                engine_adapter=engine,
                runnable_ref=runnable_ref,
                composer_name=composer_name or await self._next_composer(),
                engine_workspace=engine_workspace,
                **config,
            )
            # Creating is idempotent on the name, so a row another process slipped
            # in since the check comes back as if it were ours.
            if row.get("runnable_ref") != runnable_ref or row.get("engine_adapter") != engine:
                raise taken
            await self._reload()
        return row

    async def change(self, module_id: int, fields: dict[str, Any]) -> dict:
        """Update a Module's settings. They hold from its agent's next action.

        Only the fields given change. An explicit None clears a field back to the
        host's default, where there is one.
        """
        if not fields:
            raise InvalidModule("no updatable fields in body")
        nulls = sorted(k for k in _NEVER_NULL if k in fields and fields[k] is None)
        if nulls:
            raise InvalidModule(f"field(s) {nulls} cannot be null")
        return await self._update(module_id, self._db.update_module, module_id, **fields)

    async def archive(self, module_id: int) -> dict:
        """Take a Module off the board. Its agent stops; its history stays.

        A diagnosis already running finishes, and its proposal waits like any
        other. New failures are no longer routed here. Archiving twice is fine.
        """
        return await self._update(
            module_id, self._db.set_module_archived, module_id, True
        )

    async def restore(self, module_id: int) -> dict:
        """Bring an archived Module and its agent back."""
        return await self._update(
            module_id, self._db.set_module_archived, module_id, False
        )

    async def reload(self) -> int:
        """Rebuild every agent from its row. Returns how many are running."""
        async with self._changing:
            return await self._reload()

    # ----- discovery -------------------------------------------------------- #
    async def discover(self, engine: str, workspace: str | None) -> list:
        """The runnables an engine workspace has, whether or not we watch them.

        The adapter is built for this one call and closed after it. The workspace
        comes from the request, and keeping one per value ever asked for would
        pile up open connections.

        §4.3: only the TYPE of an engine error is passed on. The error itself can
        hold a credential, or whatever a proxy sent back.
        """
        engine = engine.lower()
        if self._adapter_factory is None:
            raise DiscoveryUnavailable(
                "module control plane unavailable — no adapter factory wired"
            )
        try:
            adapter = self._adapter_factory.for_module(
                {
                    "engine_adapter": engine,
                    "engine_workspace": workspace,
                    "secret_handle": None,
                    "name": f"<discovery:{engine}>",
                },
                cache=False,
            )
        except UnknownEngine:
            raise InvalidModule(f"unknown engine {engine!r}") from None
        except Exception as exc:  # noqa: BLE001 — e.g. unresolved token env var
            log.warning("[fleet] could not build discovery adapter: %s", type(exc).__name__)
            raise EngineUnavailable(
                f"could not build adapter for engine {engine!r} ({type(exc).__name__})"
            ) from None
        try:
            return await adapter.list_runnables()
        except Exception as exc:  # noqa: BLE001 — see docstring
            log.warning("[fleet] runnable discovery failed: %s", type(exc).__name__)
            raise EngineUnavailable(
                f"engine {engine!r} unreachable ({type(exc).__name__})"
            ) from None
        finally:
            await self._close(adapter)

    # ----- internal --------------------------------------------------------- #
    async def _update(self, module_id: int, write: Callable, *args: Any, **kwargs: Any) -> dict:
        async with self._changing:
            row = None
            if await self._run_db(self._db.get_module, module_id) is not None:
                row = await self._run_db(write, *args, **kwargs)
            if row is None:
                raise ModuleNotFound("module not found")
            await self._reload()
        return row

    async def _reload(self) -> int:
        count = await asyncio.to_thread(self._registry.reload)
        self._hub.broadcast({"type": "registry_reloaded", "data": {"agents": count}})
        return count

    async def _next_composer(self) -> str:
        # Archived Modules count too: they keep their name, and restoring one must
        # not give two running agents the same.
        rows = await self._run_db(self._db.list_modules, include_archived=True)
        used = {r.get("composer_name") for r in rows}
        return next((c for c in COMPOSERS if c not in used), f"Composer #{len(rows) + 1}")

    @staticmethod
    async def _close(adapter: Any) -> None:
        close = getattr(adapter, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception as exc:  # noqa: BLE001 — cleanup must never mask the answer
            log.warning("[fleet] discovery adapter close failed: %s", type(exc).__name__)
