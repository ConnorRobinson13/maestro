"""AgentRegistry + loader (DESIGN.md §9, §11 step 3).

On startup the host reads every `maestro.modules` row and builds one
`ModuleAgent` per row (strict 1:1), wiring each with:
  * the right engine adapter (via `AdapterFactory`, token from `secret_handle`);
  * a per-Module `ComputeProvider` (`provider_from_config(row.compute_config)`);
  * the `maestro.db` helpers (shared, sync).

The registry implements the `routing.Registry` protocol
(`get_by_module_id`, `get_by_runnable`, `get_by_name`) so the dynamic router
resolves an inbound event/message to the owning Module's agent by IDENTITY —
never by pattern. It supports `reload()` so adding/removing a Module updates
the live set without restarting the host.

Indexing: the data-driven Watch path resolves by engine, runnable ref and
workspace. The registry keeps a secondary index on `(engine_adapter,
runnable_ref)` (opaque ref matched as an identity key, never parsed) holding
every Module on that pair, because the same ref can exist in several workspaces.

Construction is dependency-injected: the loader takes a `db` module, an
`AdapterFactory`, and a `provider_factory` callable so it is unit-testable with
fakes (a fake db returning fixed rows, a fake adapter, a stub provider).
"""

from __future__ import annotations

import logging
import pathlib
import sys
from collections.abc import Callable
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from orchestrator.agents.compute import ComputeProvider, provider_from_config  # noqa: E402
from orchestrator.agents.module_agent import ModuleAgent  # noqa: E402

from .adapters import AdapterFactory, UnknownEngine  # noqa: E402

log = logging.getLogger(__name__)


# A provider factory: compute_config dict -> ComputeProvider. Defaults to the
# real `provider_from_config`; injectable so tests pass a stub.
ProviderFactory = Callable[[dict | None], ComputeProvider]


class AgentRegistry:
    """Live set of `ModuleAgent`s, one per Module. Implements routing.Registry.

    Thread-safety note: reload swaps the internal dicts atomically (build new,
    then assign). Reads (`get_by_*`) see either the old or the new full set,
    never a half-built one. The poll loop and request handlers only read.
    """

    def __init__(
        self,
        *,
        db: Any,
        adapter_factory: AdapterFactory,
        provider_factory: ProviderFactory = provider_from_config,
        embed: Callable[[str, str], list[float]] | None = None,
    ):
        self._db = db
        self._adapters = adapter_factory
        self._provider_factory = provider_factory
        self._embed = embed

        self._by_id: dict[int, ModuleAgent] = {}
        self._by_name: dict[str, ModuleAgent] = {}
        self._by_runnable: dict[tuple[str, str], list[ModuleAgent]] = {}

    # ----- loading -------------------------------------------------------- #
    def load(self, rows: list[dict] | None = None) -> int:
        """(Re)build the live agent set from `maestro.modules` rows.

        `rows` may be passed in (tests / a pre-fetched list); otherwise they are
        read via the injected db. Returns the count of agents loaded.
        A Module whose engine has no adapter factory is skipped with a warning
        (it stays un-loaded rather than crashing the whole host).
        """
        if rows is None:
            rows = self._db.list_modules()

        by_id: dict[int, ModuleAgent] = {}
        by_name: dict[str, ModuleAgent] = {}
        by_runnable: dict[tuple[str, str], list[ModuleAgent]] = {}

        for row in rows:
            agent = self._build_agent(row)
            if agent is None:
                continue
            by_id[agent.module_id] = agent
            by_name[agent.name] = agent
            by_runnable.setdefault(
                (agent.engine_adapter_name, agent.runnable_ref), []
            ).append(agent)

        # Atomic swap — readers never see a partial set.
        self._by_id, self._by_name, self._by_runnable = by_id, by_name, by_runnable
        log.info("[registry] loaded %d agents: %s", len(by_id), list(by_name))
        return len(by_id)

    # `reload` is an alias the host calls when a Module is added/removed.
    reload = load

    def _build_agent(self, row: dict) -> ModuleAgent | None:
        try:
            adapter = self._adapters.for_module(row)
        except UnknownEngine as e:
            log.warning("[registry] skipping module %r: %s", row.get("name"), e)
            return None
        except Exception as e:  # noqa: BLE001 — one bad module must not sink the host
            # e.g. unresolved secret handle. Skip this Module, keep the rest.
            log.warning(
                "[registry] could not build adapter for module %r: %s",
                row.get("name"), type(e).__name__,
            )
            return None

        provider = self._provider_factory(row.get("compute_config"))
        return ModuleAgent(
            module=row,
            adapter=adapter,
            compute=provider,
            db=self._db,
            embed=self._embed,
        )

    # ----- routing.Registry protocol ------------------------------------- #
    def get_by_module_id(self, module_id: int) -> ModuleAgent | None:
        return self._by_id.get(module_id)

    def get_by_runnable(
        self, engine_adapter: str, runnable_ref: str, workspace: str | None = None
    ) -> ModuleAgent | None:
        """The one Module this runnable belongs to, or None.

        None covers both "nobody owns it" and "more than one Module could": a
        failure handed to the wrong agent gets a fix written for the wrong
        script, which is worse than one left unrouted.
        """
        owners = self._by_runnable.get((engine_adapter, runnable_ref), [])
        if workspace is not None:
            owners = [
                a for a in owners if a.adapter.workspace in (None, workspace)
            ]
        if len(owners) > 1:
            log.warning(
                "[registry] %d modules match %s %r (workspace=%r) — leaving it unrouted",
                len(owners), engine_adapter, runnable_ref, workspace,
            )
            return None
        return owners[0] if owners else None

    def get_by_name(self, name: str) -> ModuleAgent | None:
        return self._by_name.get(name)

    # ----- host conveniences --------------------------------------------- #
    def all(self) -> list[ModuleAgent]:
        return list(self._by_id.values())

    async def aclose(self) -> None:
        """Close shared engine resources on host shutdown.

        Delegates to the `AdapterFactory`, which owns the cached adapters' httpx
        clients. Idempotent and best-effort: safe to call even if nothing was
        ever constructed (the factory's cache is simply empty). Exposed here so
        the app's lifespan can reach engine cleanup through the injected
        `registry` without `HostDeps` carrying the factory directly.
        """
        await self._adapters.aclose()

    def __len__(self) -> int:
        return len(self._by_id)
