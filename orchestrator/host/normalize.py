"""Failure normalisation — both Watch paths -> one `FailureEvent` (DESIGN.md §4.1).

Push and poll deliver the SAME shape downstream. This module owns the only two
producers of a `FailureEvent` the host emits:

  * `from_webhook(payload)` — normalises Windmill's error-handler POST body
    (the push path) into a `FailureEvent` + an optional explicit `module_id`.
  * the poll path already gets `FailureEvent`s straight from
    `adapter.poll_failures()`, so it needs no normaliser here — it routes them
    as-is.

Keeping normalisation pure (no I/O) makes the push payload contract a unit test
rather than an integration test. The agent never learns which path produced the
event (`routing.resolve_failure` routes both identically).

Windmill error-handler payload (workspace/script error handler) is flexible:
the handler is a script the user wires, so we accept the common fields it can
forward and degrade gracefully on partial bodies. The canonical fields:

    {
      "path": "f/ironman/my-script",   # runnable_ref (also accepts script_path/runnable_ref)
      "job_id": "01890-...",           # also accepts id
      "error": {"message": "..."} | "...",
      "started_at": "2026-06-08T...",  # also accepts occurred_at
      "workspace_id": "ironman",       # tells same-path runnables apart
      "module_id": 7                   # OPTIONAL: if the handler knows the Module
    }
"""

from __future__ import annotations

import pathlib
import sys
from dataclasses import dataclass

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import FailureEvent  # noqa: E402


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
    runnable_ref = (
        payload.get("path")
        or payload.get("script_path")
        or payload.get("runnable_ref")
        or ""
    )
    # FIX A: coerce module_id through the guarded helper so a bad value raises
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
