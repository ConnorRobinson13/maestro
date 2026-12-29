"""Serialisers — turn agent dataclasses + db rows into the §7 JSON contract.

Pure functions (no I/O) so the wire shape the frontend depends on is unit-
testable. The host's read endpoints and the webhook response both go through
here, so the contract is defined in exactly one place.
"""

from __future__ import annotations

import pathlib
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from orchestrator.agents.impact import (  # noqa: E402
    effective_zone as _effective_zone,
)
from orchestrator.agents.impact import (  # noqa: E402
    is_unassessable as _is_unassessable,
)
from orchestrator.agents.module_agent import (  # noqa: E402
    ApplyOutcome,
    Diagnosis,
    ProposalArtifact,
)


def _jsonable(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if is_dataclass(v) and not isinstance(v, type):
        return {k: _jsonable(x) for k, x in asdict(v).items()}
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    return v


def module_summary(
    module: dict, *, agent_loaded: bool, status: str, pending: list[dict]
) -> dict:
    """One Module + its agent for the Module-list / detail surface (§7).

    `pending` is its proposals awaiting a decision, newest first.
    """
    return {
        "id": module["id"],
        "name": module["name"],
        "composer_name": module.get("composer_name"),
        "engine_adapter": module.get("engine_adapter"),
        "engine_workspace": module.get("engine_workspace"),  # NULL → global env default
        "runnable_ref": module.get("runnable_ref"),
        "apply_zone": module.get("apply_zone"),
        "agent_loaded": agent_loaded,
        "status": status,  # green | yellow | red | offline (derived, see app.py)
        "pending_proposals": len(pending),
        "pending_proposal_id": pending[0]["id"] if pending else None,  # the newest
        "compute": _jsonable(module.get("compute_config") or {}),
        "created_at": _jsonable(module.get("created_at")),
        "updated_at": _jsonable(module.get("updated_at")),
        "archived_at": _jsonable(module.get("archived_at")),  # NULL → active
    }


def schema_state(state: Any) -> dict:
    """The DB's schema version for `GET /health` (#145).

    Takes a `maestro.schema_guard.SchemaState`; its version tuples become
    lists so the block is plain JSON.
    """
    return {
        "status": state.status,  # ok | behind | ahead | drift | unavailable | unchecked
        "applied": state.applied,
        "expected": state.expected,
        "pending": list(state.pending),
        "ahead": list(state.ahead),
        "drifted": list(state.drifted),
        "detail": state.detail,
    }


def runnable_row(r: Any) -> dict:
    """One discoverable engine runnable for `GET /runnables` (U-13a).

    Takes an `adapters.base.Runnable`; `engine_meta` is intentionally omitted
    (engine-internal noise the onboarding UI doesn't need).
    """
    return {
        "ref": r.ref,
        "kind": r.kind,
        "name": r.name,
        "summary": r.summary,
    }


def event_row(row: dict) -> dict:
    """One timeline event for the event/log stream (§7)."""
    return {
        "id": row["id"],
        "module_id": row["module_id"],
        "kind": row["kind"],
        "summary": row.get("summary"),
        "payload": _jsonable(row.get("payload") or {}),
        "created_at": _jsonable(row.get("created_at")),
    }


def memory_row(row: dict) -> dict:
    """One per-Module memory item for `GET /modules/{id}/memory` (U-14).

    Shapes all three db helpers onto one wire row: `score` is the search
    signal — cosine `sim` (semantic), `ts_rank_cd` `rank` (FTS fallback), or
    null for the recent-items listing (`memory_recent`), which has no query
    to score against. `created_at`/recall stats are only selected by
    `memory_recent`, so they're null on search hits.
    """
    score = row.get("sim", row.get("rank"))
    return {
        "id": row["id"],
        "kind": row.get("kind"),
        "content": row.get("content"),
        "score": float(score) if score is not None else None,
        "created_at": _jsonable(row.get("created_at")),
        "recall_count": row.get("recall_count"),
        "last_recalled_at": _jsonable(row.get("last_recalled_at")),
    }


def proposal_row(row: dict, *, module_apply_zone: str | None = None) -> dict:
    """One persisted proposal for the proposal review surface (§7).

    `new_content` is intentionally omitted from the list shape (it can be large
    source); the diff carries what the reviewer needs. `get` can include it.

    `impact` (per-change green/yellow/red zone) and `impact_reasons` (the
    heuristic's human-readable "why", migration 007) are included so the review
    surface can show the governance verdict and its justification on every
    proposal row. `impact_reasons` is normalised to a list (NULL/legacy -> []).

    `effective_zone` (U-15) is the zone the Apply gate will actually enforce —
    computed server-side with the gate's own formula (`effective_zone` in
    module_agent) from the owning Module's `apply_zone` ceiling, so the
    console renders governance truth instead of recomputing it client-side.
    Callers pass `module_apply_zone` (the owning Module row's zone); None —
    an unknown/deleted Module or an unconfigured ceiling — falls back to
    yellow inside the formula, so the field is never null on the wire and
    never MORE permissive than the gate.

    `unassessable` (#144) says WHICH KIND of red this is: True when the
    classifier could not look at the change at all (no readable source, empty
    diff), False when it looked and found a risk. Read off the row's
    machine-readable `impact_verdict` tag (migration 013, #166) — never off the
    reason prose, which is free to be reworded. Purely a presentation
    discriminator — `effective_zone` is identical either way and an
    unassessable proposal blocks exactly as it did before. It exists because
    the two read identically in the cockpit otherwise, and a working fail-safe
    on a green-ceilinged Module then reads as "the agent proposed something
    dangerous".
    """
    reasons = row.get("impact_reasons")
    if not isinstance(reasons, list):
        reasons = []
    effective = _effective_zone(module_apply_zone, row.get("impact"))
    return {
        "id": row["id"],
        "module_id": row["module_id"],
        "event_id": row.get("event_id"),
        "diff": row.get("diff"),
        "rationale": row.get("rationale"),
        "confidence": float(row["confidence"]) if row.get("confidence") is not None else None,
        "status": row.get("status"),
        "base_version": row.get("base_version"),
        "impact": row.get("impact"),
        "impact_reasons": _jsonable(reasons),
        "effective_zone": effective,
        "unassessable": _is_unassessable(row.get("impact"), row.get("impact_verdict")),
        "created_at": _jsonable(row.get("created_at")),
        "reviewed_at": _jsonable(row.get("reviewed_at")),
        "applied_at": _jsonable(row.get("applied_at")),
    }


def failure_row(row: dict) -> dict:
    """One maestro.failure_queue row for the DLQ surface (GET /dlq, replay).

    `raw_payload` is intentionally omitted — it can be large (it carries the
    full original webhook body for reconstruction). The operator-facing fields
    (engine, runnable, attempts, last_error, status, timestamps) are enough to
    triage and decide on a replay; the full payload stays in the db.
    """
    return {
        "id": row["id"],
        "module_id": row.get("module_id"),
        "engine": row.get("engine"),
        "runnable_ref": row.get("runnable_ref"),
        "job_id": row.get("job_id"),
        "status": row.get("status"),
        "attempts": row.get("attempts"),
        "last_error": row.get("last_error"),
        "next_attempt_at": _jsonable(row.get("next_attempt_at")),
        "created_at": _jsonable(row.get("created_at")),
        "updated_at": _jsonable(row.get("updated_at")),
    }


def diagnosis_out(d: Diagnosis) -> dict:
    return {
        "root_cause": d.root_cause,
        "summary": d.summary,
        "suggested_fix": d.suggested_fix,
        "confidence": d.confidence,
        "event_id": d.event_id,
        "recalled": _jsonable(d.recalled),
    }


def proposal_artifact_out(p: ProposalArtifact) -> dict:
    return {
        "proposal_id": p.proposal_id,
        "diff": p.diff,
        "rationale": p.rationale,
        "confidence": p.confidence,
        "base_version": p.base_version,
        "impact": p.impact,
        "impact_reasons": _jsonable(p.impact_reasons),
    }


def apply_outcome_out(o: ApplyOutcome) -> dict:
    return {
        "status": o.status,  # applied | queued | blocked | conflict | failed | no_op
        "zone": o.zone,
        # What `zone` was computed from: "effective" (an Apply — the stricter of
        # the Module ceiling and the change's impact) or "ceiling" (a Rollback —
        # the Module ceiling alone). Without it the two are indistinguishable
        # over the wire. See orchestrator.agents.impact.ZoneBasis.
        "zone_basis": o.zone_basis,
        "proposal_id": o.proposal_id,
        "snapshot_id": o.snapshot_id,
        "new_version": o.new_version,
        "reason": o.reason,
    }


def handle_failure_out(result: dict) -> dict:
    """Serialise the agent's `handle_failure` return for the webhook response."""
    return {
        "module_id": result.get("module_id"),
        "agent": result.get("agent"),
        "event_id": result.get("event_id"),
        "diagnosis": diagnosis_out(result["diagnosis"]) if result.get("diagnosis") else None,
        "proposal": proposal_artifact_out(result["proposal"]) if result.get("proposal") else None,
        "apply": apply_outcome_out(result["apply"]) if result.get("apply") else None,
        # Governance verdict the UI shows alongside the proposal/apply outcome:
        # WHY a change was queued/blocked even on a green-ceiling Module.
        "impact": result.get("impact"),
        "impact_reasons": _jsonable(result.get("impact_reasons") or []),
        "effective_zone": result.get("effective_zone"),
    }
