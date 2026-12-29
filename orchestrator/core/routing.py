"""Dynamic per-Module routing (DESIGN.md §5) — replaces static regex rules.py.

Routing is data-driven by MODULE IDENTITY, not hardcoded patterns. A failure
resolves to its owning Module by `runnable_ref`; a message resolves by Module
name/id. The owning Module's single agent (1:1) handles it.

This is the host's resolution surface. The host (step 3) holds an
`AgentRegistry` of live `ModuleAgent` instances (one per Module row) and uses
this router to turn an inbound event/message into the right agent. The router
is deliberately thin and storage-injected so it is testable without a live DB.

Both Watch paths (push webhook + poll backstop) feed the SAME resolver — they
both produce a `FailureEvent`, and `resolve_failure` routes both identically.
The agent never learns which path delivered the event (DESIGN.md §4.1).
"""

from __future__ import annotations

import logging
import pathlib
import sys
from typing import Protocol

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import FailureEvent  # noqa: E402

log = logging.getLogger(__name__)


class AgentLike(Protocol):
    """The slice of ModuleAgent the router cares about."""

    module_id: int
    name: str
    runnable_ref: str
    engine_adapter_name: str

    async def handle_failure(self, event: FailureEvent) -> dict | None:
        """Run the Watch->Diagnose->Propose loop for one failure (stops before Apply)."""
        ...


class Registry(Protocol):
    """The host's live-agent registry the router resolves against.

    The host implements this (step 3). The router only reads it.
    """

    def get_by_module_id(self, module_id: int) -> AgentLike | None: ...
    def get_by_runnable(
        self, engine_adapter: str, runnable_ref: str, workspace: str | None = None
    ) -> AgentLike | None: ...
    def get_by_name(self, name: str) -> AgentLike | None: ...


class NoRouteError(Exception):
    """No live agent owns the addressed runnable/Module.

    For a failure event this means the runnable is not (yet) Module-ified — the
    host can log/drop it or surface an onboarding hint. It is NOT an error in the
    agent; it is "nobody owns this".
    """


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #
def resolve_failure(
    registry: Registry,
    event: FailureEvent,
    *,
    engine_adapter: str,
    module_id: int | None = None,
) -> AgentLike:
    """Resolve a FailureEvent (push OR poll) to the owning Module's agent.

    Resolution order (most-specific first):
      1. explicit `module_id` (the push webhook may already know it)
      2. (engine_adapter, runnable_ref, workspace) identity lookup  <- the
         data-driven path. Without a workspace it resolves only when a single
         Module is on that ref.

    The opaque `runnable_ref` is matched as an exact identity key — never parsed
    or regex-matched (that was the old rules.py model this replaces).
    """
    if module_id is not None:
        agent = registry.get_by_module_id(module_id)
        if agent:
            return agent

    agent = registry.get_by_runnable(
        engine_adapter, event.runnable_ref, event.workspace
    )
    if agent is None:
        raise NoRouteError(
            f"no single Module owns runnable_ref={event.runnable_ref!r} "
            f"on engine={engine_adapter!r} workspace={event.workspace!r}"
        )
    return agent


def resolve_message(
    registry: Registry,
    *,
    module_id: int | None = None,
    module_name: str | None = None,
) -> AgentLike:
    """Resolve a Converse message to an agent by Module identity (id or name)."""
    if module_id is not None:
        agent = registry.get_by_module_id(module_id)
        if agent:
            return agent
    if module_name is not None:
        agent = registry.get_by_name(module_name)
        if agent:
            return agent
    raise NoRouteError(
        f"no Module addressed (module_id={module_id}, module_name={module_name})"
    )
