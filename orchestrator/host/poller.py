"""Watch poll backstop — always-on reconciliation (DESIGN.md §4.1).

Push is primary; this catches what the webhook misses: engines that cannot push,
and failures fired while Maestro was down. It runs on the host's own clock. Each
tick polls every distinct adapter once (many Modules share one) and hands each
failure to `FailureIntake`, which the webhook feeds too.

Poll, seed and cursor are declared on the adapter seam (`adapters.base`),
including the contract that a cursor is an ISO-8601 string whose lexicographic
order is chronological, which is what lets the newest stored `occurred_at` be
handed straight back as a cursor. An adapter without `Capability.WATCH` is
reported, not skipped in silence.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import sys

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import Capability, EngineAdapter, NotSupported  # noqa: E402

from .intake import FailureIntake  # noqa: E402
from .registry import AgentRegistry  # noqa: E402

log = logging.getLogger(__name__)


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
    intake: FailureIntake,
    *,
    seeded: set[int] | None = None,
    reported: set[int] | None = None,
) -> int:
    """One poll pass across all distinct adapters. Returns failures ENQUEUED.

    A failure that cannot be stored is logged and the rest of the batch goes on;
    so does the tick when an adapter breaks. An adapter that *claims* WATCH
    without implementing `poll_failures` is reported as the bug it is.

    `seeded` tracks the adapters whose cursor was restored (once each, not every
    tick; None skips it) and `reported` those already logged as unable to poll.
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
        if seeded is not None and id(adapter) not in seeded:
            seeded.add(id(adapter))
            try:
                adapter.seed_cursor(await intake.resume_point(engine, adapter.workspace))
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
                enqueued += await intake.receive_polled(event, engine)
            except Exception as e:  # noqa: BLE001 — one bad event must not abort the batch
                log.warning("[watch] enqueueing polled failure raised: %s", type(e).__name__)
    return enqueued


class Poller:
    """Owns the poll loop task. Started on host startup, cancelled on shutdown.
    """

    def __init__(
        self, registry: AgentRegistry, intake: FailureIntake, *, interval_s: float = 30.0
    ):
        self._registry = registry
        self._intake = intake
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
                    self._intake,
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
