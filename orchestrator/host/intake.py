"""Failure intake — from "something failed" to the agent that owns it.

Watch has two ways in, push and poll, and one way on. Both hand over what they
received and are done; the drainer hands over a claimed row and gets back what
the agent made of it. Everything between is here:

    receive_push(body)  ─┐
                         ├─> clamp ─> resolve owner ─> queue
    receive_polled(ev)  ─┘
    handle(row)           decode ─> resolve owner ─> agent.handle_failure

The owner is resolved twice on purpose. At intake it lets the queue run one
failure per Module at a time; at handling the live agents may have changed, so
the stored id is a hint and the runnable's identity is the fallback.

A failure nobody owns is stored with no Module: it is a runnable that has not
been onboarded, not an error.

Windmill's error handler is a script the user wires, so the push body is read
leniently. The canonical fields:

    {
      "path": "f/ironman/my-script",   # runnable_ref (also accepts script_path/runnable_ref)
      "job_id": "01890-...",           # also accepts id
      "error": {"message": "..."} | "...",
      "started_at": "2026-06-08T...",  # also accepts occurred_at
      "workspace_id": "ironman",       # tells same-path runnables apart
      "module_id": 7                   # OPTIONAL: if the handler knows the Module
    }

Everything stored is clamped first. The strings come from outside, and the queue's
CHECK constraints would otherwise turn a long one into a lost failure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import FailureEvent  # noqa: E402
from orchestrator.core import routing  # noqa: E402

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class Received:
    """What became of a pushed failure. `row_id` is None for a duplicate."""

    job_id: str
    row_id: int | None

    @property
    def queued(self) -> bool:
        return self.row_id is not None


class FailureIntake:
    """`queue` is maestro.db.failure_queue (or a fake); its sync calls go through
    `run_db`, which defaults to a worker thread."""

    def __init__(
        self,
        registry: routing.Registry,
        queue: Any,
        *,
        run_db: Callable[..., Awaitable[Any]] | None = None,
    ):
        self._registry = registry
        self._queue = queue
        self._run_db = run_db or asyncio.to_thread

    async def receive_push(self, body: Any) -> Received:
        """Store a webhook body. Raises `MalformedFailure` if it names no runnable."""
        failure = from_webhook(body)
        row = await self._store(
            failure.event, failure.engine, module_id=failure.module_id, original=body
        )
        return Received(
            job_id=failure.event.job_id[:_MAX_ID_LEN],
            row_id=row["id"] if row else None,
        )

    async def receive_polled(self, event: FailureEvent, engine: str) -> bool:
        """Store a polled failure. False if it was already there."""
        return await self._store(event, engine) is not None

    async def resume_point(self, engine: str, workspace: str | None) -> str | None:
        """Where polling left off, so a restart does not start over."""
        return await self._run_db(
            self._queue.max_stored_occurred_at, engine, workspace=workspace
        )

    async def handle(self, row: dict) -> dict | None:
        """Run a claimed row through its agent: Watch, Diagnose, Propose.

        Returns the agent's result, or None when no Module owns the runnable.
        Whatever the agent raises comes through; retrying is the caller's call.
        """
        event = _event_from_payload(row.get("raw_payload") or {})
        agent = self._owner(event, row["engine"], row.get("module_id"))
        return None if agent is None else await agent.handle_failure(event)

    # ----- internal ------------------------------------------------------- #
    def _owner(
        self, event: FailureEvent, engine: str, module_id: int | None = None
    ) -> routing.AgentLike | None:
        """`module_id` may come from outside, so it counts only while it names a
        live agent; otherwise the runnable decides."""
        try:
            return routing.resolve_failure(
                self._registry, event, engine_adapter=engine, module_id=module_id
            )
        except routing.NoRouteError as e:
            log.info("[watch] unrouted failure: %s", e)
            return None

    async def _store(
        self,
        event: FailureEvent,
        engine: str,
        *,
        module_id: int | None = None,
        original: dict | None = None,
    ) -> dict | None:
        event = _bound_event(event)
        agent = self._owner(event, engine, module_id)
        return await self._run_db(
            self._queue.enqueue_failure,
            engine=engine,
            module_id=agent.module_id if agent else None,
            runnable_ref=event.runnable_ref,
            job_id=event.job_id,
            raw_payload=_raw_payload(event, original=original),
            occurred_at=event.occurred_at,
        )


# --------------------------------------------------------------------------- #
# What the queue will hold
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


def _raw_payload(event: FailureEvent, *, original: dict | None = None) -> dict[str, Any]:
    """Build the JSONB blob stored on the queue row.

    Carries enough to reconstruct the `FailureEvent` at drain time (its full
    field set, already clamped by `_bound_event`) plus, for the push path, a
    bounded slice of the original webhook body for audit. The `event` passed in
    should already be bounded; original bodies larger than `_MAX_WEBHOOK_SLICE`
    are replaced with a truncation marker so the total JSONB stays well within
    the 64 KB DB CHECK.
    """
    payload: dict[str, Any] = {"event": asdict(event)}
    if original is not None:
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


def _event_from_payload(raw: dict) -> FailureEvent:
    """Reconstruct a `FailureEvent` from a stored queue row's raw_payload.

    Inverse of `_raw_payload`. Tolerant of partial/legacy blobs: unknown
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


# --------------------------------------------------------------------------- #
# Reading a push body
# --------------------------------------------------------------------------- #
class MalformedFailure(Exception):
    """The webhook body carried no runnable identity — cannot route it."""


@dataclass
class NormalizedFailure:
    """A `FailureEvent` plus optional routing hints from the push payload.

    `module_id` is set only when the engine's error handler already knows which
    Module it is (the most-specific route); `engine` defaults to windmill since
    that is the only push-capable adapter today but is read from the payload if
    present, so a second push-capable engine routes correctly without a code
    change.
    """

    event: FailureEvent
    engine: str
    module_id: int | None = None


def _extract_error(payload: dict) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("error") or err) or "job failed"
    if err:
        return str(err)
    # Windmill sometimes nests under result.error.
    result = payload.get("result")
    if isinstance(result, dict) and result.get("error"):
        e = result["error"]
        if isinstance(e, dict):
            return str(e.get("message") or e) or "job failed"
        return str(e)
    return "job failed"


def _coerce_module_id(raw) -> int | None:
    """Coerce a webhook-supplied module_id to int, raising MalformedFailure on bad values.

    A string like "7" is accepted (engines often serialise numbers as strings).
    A non-numeric string like "abc" raises MalformedFailure (-> 422) rather than
    letting a ValueError propagate to an uncaught 500.
    """
    if raw is None:
        return None
    try:
        return int(raw)
    except (ValueError, TypeError) as exc:
        raise MalformedFailure(
            f"module_id must be an integer, got {raw!r}"
        ) from exc


def from_webhook(payload: dict, *, default_engine: str = "windmill") -> NormalizedFailure:
    """Normalise a push webhook body into a `NormalizedFailure`.

    Accepts the several field aliases an error handler may forward. Raises
    `MalformedFailure` only when there is no runnable identity at all (we cannot
    route an event with no runnable_ref AND no module_id), or when a field
    carries a value that cannot be coerced to its expected type (e.g. a
    non-numeric module_id).
    """
    if not isinstance(payload, dict):
        raise MalformedFailure("failure payload must be a JSON object")
    runnable_ref = (
        payload.get("path")
        or payload.get("script_path")
        or payload.get("runnable_ref")
        or ""
    )
    # Coerce module_id through the guarded helper so a bad value raises
    # MalformedFailure (-> 422) rather than an uncaught ValueError (-> 500).
    module_id = _coerce_module_id(payload.get("module_id"))
    if not runnable_ref and module_id is None:
        raise MalformedFailure(
            "failure payload has neither a runnable path nor a module_id — cannot route"
        )

    # engine: both aliases are plain strings — no coercion risk beyond .lower().
    engine_raw = payload.get("engine") or payload.get("engine_adapter") or default_engine
    engine = str(engine_raw).lower()

    # job_id: accept either field alias; str() is always safe on None -> "".
    job_id_raw = payload.get("job_id") or payload.get("id") or ""
    job_id = str(job_id_raw)

    event = FailureEvent(
        runnable_ref=str(runnable_ref),
        job_id=job_id,
        error=_extract_error(payload),
        occurred_at=payload.get("started_at") or payload.get("occurred_at"),
        engine_meta={"source": "push"},
        workspace=str(payload.get("workspace_id") or "") or None,
    )
    return NormalizedFailure(
        event=event,
        engine=engine,
        module_id=module_id,
    )
