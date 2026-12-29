"""Watch poll backstop — always-on reconciliation (DESIGN.md §4.1).

Push is primary; this is the secondary path that catches what the webhook
misses: engines that cannot push, and failures fired while Maestro was down.
Both paths normalise to the same `FailureEvent` and, as of Step 3.5, both
INGEST durably: they write the failure to `maestro.failure_queue` and return.
The actual Watch->Diagnose->Propose handling happens in the `Drainer` worker
pool (drainer.py), which re-uses `route_and_handle` below.

The poller runs on the host's own clock (replaces the legacy `scheduler.py`
health-check job). Each tick:
  1. collect the DISTINCT adapter instances across all live agents (many
     Modules share one Windmill adapter -> one poll, one cursor);
  2. seed each adapter's cursor from the DB on first sight so a host restart
     resumes from the last durably-stored failure (not the lookback window);
  3. for each, call `adapter.poll_failures()` (dedup is the adapter's job via
     its internal cursor — we never double-emit);
     Poll, seed and cursor are declared on the adapter seam (`adapters.base`),
     including the contract that a cursor is an ISO-8601 string whose
     lexicographic order is chronological — which is what lets `MAX(occurred_at)`
     from the durable queue be handed straight back as a cursor. An adapter
     without `Capability.WATCH` is reported, not skipped in silence;
  4. ENQUEUE each returned `FailureEvent` into the failure queue (resolving the
     owning module_id best-effort so the drainer can serialize per Module).

`route_and_handle` is retained as the ONE routing surface (Watch->Diagnose->
Propose, stops before Apply). The `Drainer` drives it for both the push and
poll paths; keeping it factored out keeps that code path unit-testable.

Ingest bounds (FIX B)
---------------------
All string fields from untrusted engine output are clamped before storage to
stay inside the DB CHECK constraints:
  * `job_id` / `runnable_ref` : 512 chars (DB enforces ≤512 via CHECK).
  * `error`                   : 8 KB — caps what lands in raw_payload and
                                later in the LLM prompt.
  * `raw_payload` JSONB blob  : bounded via `raw_payload_for()` which stores
                                only the normalized FailureEvent fields (always
                                small) plus a capped slice of the original
                                webhook body. Total budget: 64 KB (DB CHECK).
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import sys
from dataclasses import asdict
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import Capability, EngineAdapter, FailureEvent, NotSupported  # noqa: E402
from orchestrator.core import routing  # noqa: E402

from .registry import AgentRegistry  # noqa: E402

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Ingest bound constants (FIX B)
# --------------------------------------------------------------------------- #
# DB CHECK constraint: length(job_id) <= 512, length(runnable_ref) <= 512.
_MAX_ID_LEN: int = 512
# Error text cap: 8 KB prevents a huge engine error from ballooning the JSONB
# payload and later the LLM context window.
_MAX_ERROR_LEN: int = 8 * 1024
# Webhook body slice stored in raw_payload["webhook"]: keep a bounded window
# that's enough to reconstruct context but won't approach the 64 KB JSONB cap.
# The FailureEvent fields above it are ~500 bytes; 32 KB of webhook leaves us
# well inside the 64 KB limit.
_MAX_WEBHOOK_SLICE: int = 32 * 1024
# Combined ceiling for the whole raw_payload (event + webhook), in bytes. Kept
# safely under the 64 KB DB CHECK so a multibyte body can never trip it.
_MAX_PAYLOAD_BYTES: int = 60 * 1024


# --------------------------------------------------------------------------- #
# Ingest helpers — shared by the webhook (app.py) and the poll loop
# --------------------------------------------------------------------------- #
def _bound_event(event: FailureEvent) -> FailureEvent:
    """Return a copy of `event` with all string fields clamped to safe sizes.

    Truncates rather than rejects: we never want to silently drop a failure
    because the engine sent a longer-than-expected string. The truncated form
    is stored; the drainer reconstructs the event from the stored form so the
    truncation is visible to the agent as well.
    """
    return FailureEvent(
        runnable_ref=event.runnable_ref[:_MAX_ID_LEN],
        job_id=event.job_id[:_MAX_ID_LEN],
        error=event.error[:_MAX_ERROR_LEN],
        occurred_at=event.occurred_at,
        engine_meta=event.engine_meta,
        workspace=event.workspace[:_MAX_ID_LEN] if event.workspace else None,
    )


def resolve_module_id(
    registry: AgentRegistry,
    event: FailureEvent,
    *,
    engine: str,
    module_id: int | None = None,
) -> int | None:
    """Best-effort resolve the owning Module's id for `event`.

    The drainer serializes handling per Module, so it needs the row to carry
    `module_id` whenever the failure is routable. An UNROUTED failure
    (`NoRouteError`) is still ingested with `module_id=None` — durably stored,
    just not serialized against any Module. Never raises.
    """
    try:
        agent = routing.resolve_failure(
            registry, event, engine_adapter=engine, module_id=module_id
        )
    except routing.NoRouteError:
        return None
    return getattr(agent, "module_id", None)


def raw_payload_for(event: FailureEvent, *, original: dict | None = None) -> dict[str, Any]:
    """Build the JSONB blob stored on the queue row (FIX B — bounded).

    Carries enough to reconstruct the `FailureEvent` at drain time (its full
    field set, already clamped by `_bound_event`) plus, for the push path, a
    bounded slice of the original webhook body for audit. The `event` passed in
    should already be bounded; original bodies larger than `_MAX_WEBHOOK_SLICE`
    are replaced with a truncation marker so the total JSONB stays well within
    the 64 KB DB CHECK.
    """
    payload: dict[str, Any] = {"event": asdict(event)}
    if original is not None:
        import json
        try:
            raw_str = json.dumps(original)
        except (TypeError, ValueError):
            raw_str = str(original)
        # Measure BYTES, not chars: the DB CHECK is pg_column_size (bytes), and
        # multibyte UTF-8 can be up to 4x the char count — bounding by len() can
        # still overshoot 64 KB. Only attach the webhook body when both the slice
        # and the combined payload stay under budget, so the INSERT can never
        # trip the CHECK (which would otherwise surface as a raw 500).
        raw_bytes = len(raw_str.encode("utf-8"))
        event_bytes = len(json.dumps(payload, default=str).encode("utf-8"))
        if raw_bytes <= _MAX_WEBHOOK_SLICE and event_bytes + raw_bytes <= _MAX_PAYLOAD_BYTES:
            payload["webhook"] = original
        else:
            # Store a truncation marker rather than an unbounded blob.
            payload["webhook_truncated"] = True
            payload["webhook_bytes"] = raw_bytes
    return payload


def event_from_payload(raw: dict) -> FailureEvent:
    """Reconstruct a `FailureEvent` from a stored queue row's raw_payload.

    Inverse of `raw_payload_for`. Tolerant of partial/legacy blobs: unknown
    keys are ignored and missing optional fields fall back to defaults.
    """
    ev = (raw or {}).get("event") or {}
    meta = ev.get("engine_meta") or {}
    return FailureEvent(
        runnable_ref=str(ev.get("runnable_ref") or ""),
        job_id=str(ev.get("job_id") or ""),
        error=str(ev.get("error") or "job failed"),
        occurred_at=ev.get("occurred_at"),
        engine_meta=meta,
        # Rows queued before `workspace` was a field kept it in the metadata.
        workspace=ev.get("workspace") or meta.get("workspace_id"),
    )


async def route_and_handle(
    registry: AgentRegistry,
    event: FailureEvent,
    *,
    engine: str,
    module_id: int | None = None,
) -> dict | None:
    """Resolve one `FailureEvent` to its agent and run the Watch->Propose loop.

    Returns the agent's `handle_failure` result, or None if no Module owns the
    runnable (`NoRouteError` — not Module-ified; logged, dropped, not an error).
    This is the ONE routing surface the drainer drives for both Watch paths.
    """
    try:
        agent = routing.resolve_failure(
            registry, event, engine_adapter=engine, module_id=module_id
        )
    except routing.NoRouteError as e:
        log.info("[watch] dropped unrouted failure: %s", e)
        return None
    # handle_failure is the agent's end-to-end Green loop; it STOPS before Apply
    # (the gate). No write happens here — Apply only via the approval endpoint.
    return await agent.handle_failure(event)


def _distinct_adapters(registry: AgentRegistry):
    """Yield (adapter, engine_name) once per distinct adapter instance.

    Many Modules share one adapter; polling each adapter once avoids redundant
    engine calls and keeps each adapter's dedup cursor authoritative.
    """
    seen: set[int] = set()
    for agent in registry.all():
        adapter = agent.adapter
        if id(adapter) in seen:
            continue
        seen.add(id(adapter))
        yield adapter, agent.engine_adapter_name


def _report_no_poll(
    adapter: EngineAdapter,
    engine: str,
    *,
    reason: str,
    can_push: bool,
    reported: set[int] | None,
    level: int = logging.WARNING,
) -> None:
    """Say out loud that `adapter` has no working poll path, once per adapter.

    Watch's poll backstop is what reconciles failures the push webhook missed
    (host down, engine that cannot push at all). An adapter that cannot poll
    gets none of that, and if it cannot push either its Modules are not watched
    at all — a configuration mistake that used to be invisible because the
    poller simply skipped the adapter.

    The two ways to have no poll path share this one reporter so they are
    de-duped together: an adapter that never claimed `Capability.WATCH`
    (`level=WARNING` — honest degradation) and one that claimed it but raised
    `NotSupported` when polled (`level=ERROR` — an adapter bug).

    `reported` de-dupes across ticks so a persistent misconfiguration is one
    log line, not one every poll interval; None (tests, one-shot calls) reports
    every time.
    """
    if reported is not None:
        if id(adapter) in reported:
            return
        reported.add(id(adapter))
    log.log(
        level,
        "[watch] %s adapter (%s) cannot poll: %s%s",
        engine, type(adapter).__name__, reason,
        "" if can_push else " — and it cannot push either, so its Modules are unwatched",
    )


async def poll_once(
    registry: AgentRegistry,
    *,
    db: Any = None,
    seeded: set[int] | None = None,
    reported: set[int] | None = None,
) -> int:
    """One poll pass across all distinct adapters. Returns failures ENQUEUED.

    For each distinct adapter that declares `Capability.WATCH`: seed its cursor
    from the DB the first time we see it (via `max_stored_occurred_at`, which is
    occurred_at-based), poll, bound each returned `FailureEvent` to safe sizes,
    and enqueue it into the failure queue (resolving module_id best-effort). The
    "one bad event must not abort the batch" guard is preserved; a failure to
    enqueue is the only per-event failure mode.

    Poll, seed and cursor are declared members of the adapter seam, so this
    calls them directly — an adapter that cannot back them is reported (see
    `_report_no_poll`), and one that *claims* WATCH without implementing
    `poll_failures` raises `NotSupported` rather than returning nothing.

    `db` is the maestro.db.failure_queue facade exposing `enqueue_failure` and
    `max_stored_occurred_at`. When None (tests exercising pure routing), enqueue
    is skipped — handling moved to the drainer, so there is nothing else to do.
    `seeded` tracks adapter ids already cursor-seeded across ticks (seed once
    per adapter, not every tick); `reported` does the same for the no-poll
    warning.
    """
    enqueued = 0
    for adapter, engine in _distinct_adapters(registry):
        # `capabilities()` is adapter code and can itself misbehave; probe it
        # once, inside the guard, so one broken adapter cannot abort the tick
        # for the healthy ones.
        try:
            caps = adapter.capabilities()
        except Exception as e:  # noqa: BLE001 — a broken adapter must not kill the loop
            log.warning(
                "[watch] capability probe failed for %s: %s", engine, type(e).__name__
            )
            continue
        can_push = Capability.WATCH_PUSH in caps
        if Capability.WATCH not in caps:
            _report_no_poll(
                adapter, engine,
                reason="it does not implement poll_failures",
                can_push=can_push, reported=reported,
            )
            continue
        # Seed the durable cursor once per adapter so a restart resumes from the
        # last stored occurred_at (FIX E: max_stored_occurred_at now returns
        # MAX(occurred_at), the correct clock for cursor seeding).
        if db is not None and seeded is not None and id(adapter) not in seeded:
            seeded.add(id(adapter))
            try:
                cursor = await asyncio.to_thread(
                    db.max_stored_occurred_at, engine, workspace=adapter.workspace
                )
                adapter.seed_cursor(cursor)
            except Exception as e:  # noqa: BLE001 — seeding is best-effort
                log.warning("[watch] cursor seed failed for %s: %s", engine, type(e).__name__)
        try:
            events = await adapter.poll_failures()
        except NotSupported as e:
            if e.capability is not Capability.WATCH:
                # Some *other* verb the poll path leans on is unsupported (e.g.
                # an adapter polling via get_run_history). Degradation, not a
                # broken WATCH declaration — report it as itself.
                log.warning(
                    "[watch] poll_failures for %s needs an unsupported capability: %s",
                    engine, e.capability.value,
                )
                continue
            # The adapter advertised WATCH but cannot back it. That is a bug in
            # the adapter, not a flaky engine: name it loudly instead of letting
            # it look like a quiet tick with no failures.
            _report_no_poll(
                adapter, engine,
                reason=f"it advertises {Capability.WATCH.value} but poll_failures "
                       f"raised NotSupported",
                can_push=can_push, reported=reported, level=logging.ERROR,
            )
            continue
        except Exception as e:  # noqa: BLE001 — a flaky engine must not kill the loop
            log.warning("[watch] poll_failures failed for %s: %s", engine, type(e).__name__)
            continue
        for event in events:
            try:
                if db is None:
                    continue
                # Clamp all string fields before ingest (FIX B).
                event = _bound_event(event)
                module_id = resolve_module_id(registry, event, engine=engine)
                row = await asyncio.to_thread(
                    db.enqueue_failure,
                    engine=engine,
                    module_id=module_id,
                    runnable_ref=event.runnable_ref,
                    job_id=event.job_id,
                    raw_payload=raw_payload_for(event),
                    occurred_at=event.occurred_at,  # FIX E: populate the new column
                )
                if row is not None:
                    enqueued += 1
            except Exception as e:  # noqa: BLE001 — one bad event must not abort the batch
                log.warning("[watch] enqueueing polled failure raised: %s", type(e).__name__)
    return enqueued


class Poller:
    """Owns the poll loop task. Started on host startup, cancelled on shutdown.

    On each tick it INGESTS (enqueues) the failures each adapter reports; the
    `Drainer` handles them. `db` is injected so the loop can enqueue and seed
    cursors; tests may leave it None to skip enqueue (pure poll behaviour).
    """

    def __init__(self, registry: AgentRegistry, *, db: Any = None, interval_s: float = 30.0):
        self._registry = registry
        self._db = db
        self._interval = interval_s
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._seeded: set[int] = set()
        # Adapters already reported as unable to poll — one log line each, not
        # one per tick.
        self._reported: set[int] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="maestro-watch-poll")
            log.info("[watch] poll backstop started — every %.0fs", self._interval)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await poll_once(
                    self._registry,
                    db=self._db,
                    seeded=self._seeded,
                    reported=self._reported,
                )
            except Exception as e:  # noqa: BLE001 — never let the loop die silently
                log.warning("[watch] poll tick raised: %s", type(e).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass  # expected — the task was cancelled
            except Exception as e:  # noqa: BLE001 — shutdown best-effort
                log.warning("[watch] poll task stop raised: %s", type(e).__name__)
            self._task = None
        log.info("[watch] poll backstop stopped")
