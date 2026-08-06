"""EventHub — minimal in-process pub/sub for the live WebSocket stream (§7).

The §7 contract names a WebSocket/event stream as part of the core↔frontend
boundary. This is a deliberately minimal, in-process fan-out: the host
broadcasts a small JSON envelope on meaningful transitions (a failure handled,
a proposal created, an apply/rollback) and any connected WS client receives it.

It is intentionally NOT a durable bus — clients re-fetch the REST surface on
connect for current state, then receive deltas live. A durable/replayable
stream is a post-MVP concern (flagged in the report). Broadcast is best-effort:
a slow/closed client is dropped, never blocking the producer.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)

# Canonical set of WS event `type` values the host ever emits (U-02 contract
# freeze). `broadcast()` enforces this at runtime (unknown `type` -> ValueError,
# an internal programming-error invariant — every call site is ours), so this
# is authoritative, not just documentation. `orchestrator/tests/test_contract.py`
# additionally checks it against `frontend/src/lib/types.ts`'s `MaestroEvent`
# union — if you add or rename an event type, update this set (and CONTRACT.md,
# and the frontend union) or the drift test fails.
#
# Emitted from:
#   * app.py's `/ws` handler directly (NOT via broadcast()): "hello"
#   * app.py via `deps.hub.broadcast(...)`: "failure_replayed", "proposal_applied",
#     "proposal_rejected", "proposal_reopened", "proposal_rolled_back",
#     "registry_reloaded"
#   * drainer.py via `self._hub.broadcast(...)`: "failure_handled",
#     "failure_dead_lettered"
EVENT_TYPES: frozenset[str] = frozenset(
    {
        "hello",
        "failure_handled",
        "failure_dead_lettered",
        "failure_replayed",
        "proposal_applied",
        "proposal_rejected",
        "proposal_reopened",
        "proposal_rolled_back",
        "registry_reloaded",
    }
)


class EventHub:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def broadcast(self, envelope: dict) -> None:
        """Fan out a JSON envelope to all subscribers (best-effort, non-blocking).

        Raises ``ValueError`` for an unrecognised ``envelope["type"]``. This is
        an internal programming-error invariant, not a runtime/user-input
        check — every call site is ours (`app.py`, `drainer.py`), so an
        unknown type here means a typo or a forgotten `EVENT_TYPES` update, not
        bad external data.
        """
        event_type = envelope.get("type")
        if event_type not in EVENT_TYPES:
            raise ValueError(
                f"unknown WS event type {event_type!r} — add it to events.EVENT_TYPES "
                "(and CONTRACT.md, and frontend/src/lib/types.ts's MaestroEvent union)"
            )
        for q in list(self._subscribers):
            try:
                q.put_nowait(envelope)
            except asyncio.QueueFull:
                # Slow consumer — drop the delta; it will re-sync via REST.
                log.debug("[events] dropped delta for a slow WS subscriber")
