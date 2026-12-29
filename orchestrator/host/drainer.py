"""Failure-queue drainer — the bounded worker pool (DESIGN.md §4.1, Step 3.5).

Both Watch paths (push webhook + poll backstop) now INGEST durably: they write
the failure to `maestro.failure_queue` and return immediately. The `Drainer`
is the other half — a single background task that repeatedly CLAIMS due rows
and processes them through the one routing surface (`route_and_handle`:
Watch->Diagnose->Propose, stops before Apply) with retry/backoff -> dead-letter.

Why this exists
---------------
* "No failure is ever lost": a crash/restart mid-handle does not drop the event
  — it stays in the queue and is reclaimed on next start.
* Concurrency answer: handling moves off the poll/request path into a bounded
  pool sized by `MAESTRO_DRAINER_WORKERS`, so a slow LLM/engine call never
  stalls ingest or the event loop.

Per-Module serialization is enforced by `claim_due_failures` itself (a Module
with an in-flight 'processing' row yields no new claims), so the pool can run
claimed rows concurrently without two handlers racing on one Module.

The class mirrors `Poller`'s lifecycle (start/stop + a single asyncio.Task) and
is DI-friendly: `db`/`registry`/`hub` are injected; sync db helpers are offloaded
with `asyncio.to_thread` exactly like the rest of the host.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import pathlib
import re
import sys
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from . import serialize  # noqa: E402
from .events import EventHub  # noqa: E402
from .poller import event_from_payload, route_and_handle  # noqa: E402
from .registry import AgentRegistry  # noqa: E402

log = logging.getLogger(__name__)

# Cap on stored last_error text — type + message, never a full payload/secret.
_MAX_ERROR_LEN = 500

# Best-effort token scrub: match common secret/token patterns in error messages.
# We match sequences that look like bearer tokens or long base64/hex blobs
# (20+ contiguous non-whitespace chars starting with common prefixes, or any
# 40+ char alphanumeric run). Cheap regex; correctness is best-effort.
_SECRET_RE = re.compile(
    r"(?:"
    r"(?:bearer|token|secret|key|auth|password|pass|pwd|credential|api[_-]?key)\s*[=:]\s*\S+"
    r"|"
    r"\b[A-Za-z0-9+/]{40,}={0,2}\b"  # long base64-ish blobs
    r"|"
    r"\b[0-9a-f]{32,}\b"              # hex strings (sha/UUIDs/tokens)
    r")",
    re.IGNORECASE,
)


def _backoff_seconds(attempts: int, *, base: float = 30.0) -> float:
    """Exponential backoff: base * 2**attempts seconds before the next attempt."""
    return base * (2 ** attempts)


def _error_summary(exc: Exception) -> str:
    """Compact, secret-safe error text for last_error (FIX F #10).

    Follows the codebase's "log the type, be careful with the value" caution:
    we keep the type name (always safe) and a truncated message. A lightweight
    regex scrub replaces token-like substrings with '[REDACTED]' before storage
    — best-effort, not a security boundary, but avoids persisting verbatim
    secrets that occasionally appear in engine error payloads.
    """
    raw = f"{type(exc).__name__}: {exc}"
    scrubbed = _SECRET_RE.sub("[REDACTED]", raw)
    if len(scrubbed) > _MAX_ERROR_LEN:
        scrubbed = scrubbed[: _MAX_ERROR_LEN - 1] + "…"
    return scrubbed


class Drainer:
    """Owns the drain loop task. Started on host startup, cancelled on shutdown.

    Public API
    ----------
    * ``start()``      — reclaim orphaned rows, launch the drain loop task.
    * ``stop()``       — signal + cancel the loop, await it (idempotent).
    * ``drain_once()`` — one claim+process cycle; returns rows claimed (testable).

    Environment knobs (read once at construction, overridable via ctor args):
    * ``MAESTRO_DRAINER_WORKERS``      (default 6)  — claim batch size + max concurrency.
    * ``MAESTRO_DRAINER_MAX_ATTEMPTS`` (default 5)  — attempts before dead-letter.
    * ``MAESTRO_DRAINER_INTERVAL_S``   (default 2)  — sleep between EMPTY claims.

    Workers are the host's main source of concurrent database work, and each
    holds a connection for the length of its unit of work — so the pool's
    retention (``MAESTRO_DB_POOL_SIZE``, default 10, see ``maestro.db.pool``)
    wants to be at or above the worker count. Both are documented together in
    ``infra/.env.example``.
    """

    def __init__(
        self,
        registry: AgentRegistry,
        db: Any,
        hub: EventHub,
        *,
        workers: int | None = None,
        max_attempts: int | None = None,
        interval_s: float | None = None,
    ):
        self._registry = registry
        self._db = db
        self._hub = hub
        self._workers = workers or int(os.environ.get("MAESTRO_DRAINER_WORKERS", "6"))
        self._max_attempts = max_attempts or int(
            os.environ.get("MAESTRO_DRAINER_MAX_ATTEMPTS", "5")
        )
        self._interval = (
            interval_s
            if interval_s is not None
            else float(os.environ.get("MAESTRO_DRAINER_INTERVAL_S", "2"))
        )
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    # ----- db offload (mirrors app.py's _db helper) ---------------------- #
    async def _run_db(self, fn, *args, **kwargs):
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    # ----- lifecycle ----------------------------------------------------- #
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="maestro-failure-drainer")
            log.info(
                "[drainer] started — %d workers, max_attempts=%d, interval=%.0fs",
                self._workers, self._max_attempts, self._interval,
            )

    async def _run(self) -> None:
        # Startup reclaim: single-host MVP, so any 'processing' row at startup is
        # the residue of a prior crash. Reset it to 'pending' or its Module would
        # be deadlocked forever (per-Module serialization blocks on it).
        try:
            n = await self._run_db(self._db.reclaim_processing)
            if n:
                log.info("[drainer] reclaimed %d orphaned 'processing' row(s) on startup", n)
        except Exception as e:  # noqa: BLE001 — reclaim is best-effort; never block startup
            log.warning("[drainer] startup reclaim failed: %s", type(e).__name__)

        while not self._stop.is_set():
            try:
                claimed = await self.drain_once()
            except Exception as e:  # noqa: BLE001 — never let the loop die silently
                log.warning("[drainer] drain cycle raised: %s", type(e).__name__)
                claimed = 0
            if claimed >= self._workers:
                # Batch was full — there may be more ready; loop promptly.
                continue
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
                log.warning("[drainer] task stop raised: %s", type(e).__name__)
            self._task = None
        log.info("[drainer] stopped")

    # ----- one drain cycle ----------------------------------------------- #
    async def drain_once(self) -> int:
        """Claim up to `workers` due rows and process them concurrently.

        Returns the number of rows claimed (0 when the queue had nothing due).
        Each row is processed in isolation: one row's exception never aborts the
        batch (the per-row coroutine catches everything and routes it to
        reschedule/dead-letter).
        """
        rows = await self._run_db(self._db.claim_due_failures, limit=self._workers)
        if not rows:
            return 0
        await asyncio.gather(*(self._process_row(row) for row in rows))
        return len(rows)

    async def _process_row(self, row: dict) -> None:
        """Process one claimed row end-to-end. Never raises."""
        row_id = row["id"]
        try:
            event = event_from_payload(row.get("raw_payload") or {})
            result = await route_and_handle(
                self._registry,
                event,
                engine=row["engine"],
                module_id=row.get("module_id"),
            )
        except Exception as exc:  # noqa: BLE001 — failure here means retry/dead-letter
            await self._handle_failure(row, exc)
            return

        # Success — including the unrouted case (result is None): the failure is
        # durably recorded and there is nothing to do, so mark it handled.
        # FIX F: use the new bool return — False means the row was concurrently
        # reclaimed/replayed; log at debug and skip broadcast (don't error).
        handled = await self._run_db(self._db.mark_handled, row_id)
        if handled is False:
            log.debug("[drainer] mark_handled row %s was already reclaimed — skipping", row_id)
            return
        if result is not None:
            try:
                out = serialize.handle_failure_out(result)
            except Exception as e:  # noqa: BLE001 — broadcast is best-effort
                log.warning("[drainer] could not serialize handled result: %s", type(e).__name__)
            else:
                self._hub.broadcast({"type": "failure_handled", "data": out})

    async def _handle_failure(self, row: dict, exc: Exception) -> None:
        """Route a processing exception to reschedule (retry) or dead-letter."""
        row_id = row["id"]
        attempts = (row.get("attempts") or 0) + 1
        last_error = _error_summary(exc)
        log.warning(
            "[drainer] row %s failed (attempt %d/%d): %s",
            row_id, attempts, self._max_attempts, type(exc).__name__,
        )
        if attempts >= self._max_attempts:
            # FIX F: bool return from mark_dead — False = already reclaimed; log + skip.
            dead = await self._run_db(
                self._db.mark_dead, row_id, attempts=attempts, last_error=last_error
            )
            if dead is False:
                log.debug("[drainer] mark_dead row %s was already reclaimed — skipping", row_id)
                return
            # FIX F: route dead-letter broadcast through serialize.failure_row
            # so the WS shape matches GET /dlq exactly (no drift between the two
            # surfaces). Merge the in-memory row with the updated fields.
            dlq_row = {
                **row,
                "status": "dead",
                "attempts": attempts,
                "last_error": last_error,
            }
            self._hub.broadcast(
                {"type": "failure_dead_lettered", "data": serialize.failure_row(dlq_row)}
            )
            return

        next_attempt_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            seconds=_backoff_seconds(attempts)
        )
        # FIX F: bool return from reschedule_failure — False = already reclaimed.
        rescheduled = await self._run_db(
            self._db.reschedule_failure,
            row_id,
            attempts=attempts,
            next_attempt_at=next_attempt_at,
            last_error=last_error,
        )
        if rescheduled is False:
            log.debug(
                "[drainer] reschedule row %s was already reclaimed — skipping", row_id
            )
