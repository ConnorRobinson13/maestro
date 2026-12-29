"""maestro.db — thin query helpers for the maestro schema.

Connection pattern mirrors memory/db.py (psycopg2 + DATABASE_URL from infra/.env).
All helpers that touch maestro.memory MUST receive a module_id — cross-module
reads are not exposed here; isolation is enforced by the absence of any
helper that omits the module_id WHERE clause.

Typical usage (synchronous, one-shot scripts / hooks):
    from maestro.db import create_module, append_event, memory_upsert, memory_search

Composing writes: every helper takes an optional `session=`. Passing one from
`transaction()` enrols the write in that unit of work — one commit for the lot,
rolled back as a whole if anything raises:

    with transaction() as s:
        snapshot_before_apply(..., session=s)
        update_proposal_status(..., session=s)
        append_event(..., session=s)

Omitting `session=` keeps the one-helper-one-transaction behaviour these helpers
have always had — the helper simply opens the scope itself. Either way the
connection comes from `maestro.db.pool`, and no helper opens one of its own.

For the FastAPI orchestrator host, wire asyncpg separately (see orchestrator/core/db.py
for the pattern) — this module is the sync companion for scripts, migrations, and tests.
"""

from __future__ import annotations

import psycopg2
import psycopg2.extras

# Re-exported: `transaction` and `Session` are this package's public seam, and
# _load_env has callers (maestro.migrate, scripts) that import it from here.
from maestro.db.pool import _load_env as _load_env
from maestro.db.session import Session as Session
from maestro.db.session import transaction as transaction
from maestro.db.session import unit as _unit

# ── connection ────────────────────────────────────────────────────────────────
# `_unit(session)` is the ONLY way a helper body below reaches the database: it
# yields the caller's session when there is one, and opens a transaction of its
# own when there is not. No helper commits, closes, or knows a connection exists
# — the scope owns all three. There is no second form; a helper that wants a
# connection of its own has nothing to ask.


# ── modules ───────────────────────────────────────────────────────────────────

def create_module(
    *,
    name: str,
    engine_adapter: str,
    runnable_ref: str,
    composer_name: str,
    compute_config: dict | None = None,
    channels: dict | None = None,
    apply_zone: str = "yellow",
    secret_handle: str | None = None,
    engine_workspace: str | None = None,
    session: Session | None = None,
) -> dict:
    """Insert a module row (and its folded agent fields). Returns the full row.

    Idempotent on name: if the module already exists, returns the existing row
    without modification. Callers that need update-or-create semantics should
    call update_module() after checking the returned row.

    `engine_workspace` NULL means "use the global env default" (migration 010).
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            INSERT INTO maestro.modules
              (name, engine_adapter, runnable_ref, composer_name,
               compute_config, channels, apply_zone, secret_handle,
               engine_workspace)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (name) DO NOTHING
            RETURNING *
            """,
            (
                name,
                engine_adapter,
                runnable_ref,
                composer_name,
                psycopg2.extras.Json(compute_config or {}),
                psycopg2.extras.Json(channels or {}),
                apply_zone,
                secret_handle,
                engine_workspace,
            ),
        )
        row = cur.fetchone()
        if row is None:
            # Already existed — fetch it.
            row = s.execute(
                "SELECT * FROM maestro.modules WHERE name = %s", (name,)
            ).fetchone()
        return dict(row)


def list_modules(include_archived: bool = False, *, session: Session | None = None) -> list[dict]:
    """Return module rows (the host's loader reads this on startup/reload).

    By default ARCHIVED modules are excluded — this is what makes an archived
    module's agent dormant: the registry loader calls this with no args, so an
    archived row is never built into an agent. Pass include_archived=True to get
    every row regardless of state. Ordered by creation so composer-name
    assignment / display order is stable.
    """
    with _unit(session) as s:
        where = "" if include_archived else "WHERE archived_at IS NULL"
        cur = s.execute(
            f"SELECT * FROM maestro.modules {where} ORDER BY created_at ASC, id ASC"
        )
        return [dict(r) for r in cur.fetchall()]


def list_archived_modules(*, session: Session | None = None) -> list[dict]:
    """Archived modules only, most-recently-archived first (Settings list)."""
    with _unit(session) as s:
        cur = s.execute(
            "SELECT * FROM maestro.modules WHERE archived_at IS NOT NULL "
            "ORDER BY archived_at DESC, id ASC"
        )
        return [dict(r) for r in cur.fetchall()]


def set_module_archived(
    module_id: int, archived: bool, *, session: Session | None = None
) -> dict | None:
    """Archive (archived=True) or unarchive (False) a module. Returns the row.

    Archiving stamps archived_at=NOW(); unarchiving clears it back to NULL.
    Idempotent: re-archiving an already-archived module leaves the original
    timestamp untouched (the `archived_at IS NULL` guard), and unarchiving an
    active module is a no-op that still returns the row. Returns None if the
    module does not exist. The caller reloads the registry so the agent
    appears/disappears live.
    """
    with _unit(session) as s:
        if archived:
            cur = s.execute(
                "UPDATE maestro.modules SET archived_at = NOW() "
                "WHERE id = %s AND archived_at IS NULL RETURNING *",
                (module_id,),
            )
        else:
            cur = s.execute(
                "UPDATE maestro.modules SET archived_at = NULL "
                "WHERE id = %s AND archived_at IS NOT NULL RETURNING *",
                (module_id,),
            )
        row = cur.fetchone()
        if row is None:
            # No row updated: either the module doesn't exist, or it was already
            # in the target state (re-archive keeps the original timestamp;
            # re-unarchive is already NULL — both no-ops, no dead tuple written).
            # Fetch to disambiguate — return the row if it exists (idempotent
            # success), None if it truly doesn't.
            row = s.execute(
                "SELECT * FROM maestro.modules WHERE id = %s", (module_id,)
            ).fetchone()
        return dict(row) if row else None


def get_module(module_id: int, *, session: Session | None = None) -> dict | None:
    with _unit(session) as s:
        row = s.execute(
            "SELECT * FROM maestro.modules WHERE id = %s", (module_id,)
        ).fetchone()
        return dict(row) if row else None


def get_module_by_name(name: str, *, session: Session | None = None) -> dict | None:
    with _unit(session) as s:
        row = s.execute("SELECT * FROM maestro.modules WHERE name = %s", (name,)).fetchone()
        return dict(row) if row else None


# Columns PATCH /modules/{id} may touch (U-13a). An allowlist — NOT **kwargs
# splatted into SQL — so a caller can never update arbitrary columns.
_MODULE_UPDATE_COLUMNS = frozenset(
    {"composer_name", "compute_config", "apply_zone", "secret_handle", "engine_workspace"}
)
# JSONB columns need psycopg2 Json() adaptation.
_MODULE_JSON_COLUMNS = frozenset({"compute_config"})
# NOT NULL columns — an explicit None would be a NotNullViolation at the DB;
# reject it here so misuse is a caller bug (ValueError), never a 500.
_MODULE_NOT_NULL_COLUMNS = frozenset({"composer_name", "compute_config", "apply_zone"})


def update_module(module_id: int, *, session: Session | None = None, **fields) -> dict | None:
    """Partial-update a module's config columns. Returns the updated row.

    Only the allowlisted config columns can change (composer_name,
    compute_config, apply_zone, secret_handle, engine_workspace) — identity
    columns (name, engine_adapter, runnable_ref) are immutable here: changing
    what a Module IS means creating a new Module. Returns None if the module
    does not exist; raises ValueError on a non-allowlisted field (caller bug).
    """
    bad = set(fields) - _MODULE_UPDATE_COLUMNS
    if bad:
        raise ValueError(f"update_module: non-updatable field(s) {sorted(bad)}")
    if not fields:
        raise ValueError("update_module: no fields to update")
    null_bad = sorted(c for c in _MODULE_NOT_NULL_COLUMNS & set(fields) if fields[c] is None)
    if null_bad:
        raise ValueError(f"update_module: field(s) {null_bad} cannot be null")

    sets, params = [], []
    for col, val in fields.items():
        sets.append(f"{col} = %s")  # col is allowlist-validated above, never user input
        params.append(psycopg2.extras.Json(val) if col in _MODULE_JSON_COLUMNS and val is not None else val)
    params.append(module_id)

    with _unit(session) as s:
        row = s.execute(
            f"UPDATE maestro.modules SET {', '.join(sets)} WHERE id = %s RETURNING *",
            params,
        ).fetchone()
        return dict(row) if row else None


def update_agent_state(module_id: int, state: dict, *, session: Session | None = None) -> None:
    """Overwrite the agent_state JSON blob for a module."""
    with _unit(session) as s:
        s.execute(
            "UPDATE maestro.modules SET agent_state = %s WHERE id = %s",
            (psycopg2.extras.Json(state), module_id),
        )


# ── events ────────────────────────────────────────────────────────────────────

def append_event(
    *,
    module_id: int,
    kind: str,
    payload: dict | None = None,
    summary: str | None = None,
    session: Session | None = None,
) -> dict:
    """Append one event to the timeline. Returns the inserted row.

    kind must be one of: failure | health | conversation | diagnosis | apply
    """
    with _unit(session) as s:
        row = s.execute(
            """
            INSERT INTO maestro.events (module_id, kind, payload, summary)
            VALUES (%s, %s, %s, %s)
            RETURNING *
            """,
            (module_id, kind, psycopg2.extras.Json(payload or {}), summary),
        ).fetchone()
        return dict(row)


def list_events(
    module_id: int,
    kind: str | None = None,
    limit: int = 50,
    include_telemetry: bool = False,
    *,
    session: Session | None = None,
) -> list[dict]:
    """Time-ordered (newest first) event list for a module, optionally filtered by kind.

    LLM-telemetry events (payload.llm_call = true — propose's per-call cost
    records, U-24) are EXCLUDED by default: they are spend bookkeeping, not
    operator-timeline material, and would interleave a synthetic row between
    every diagnosis and its proposal. Cost aggregation (`cost_summary`) reads
    events directly, so it is unaffected by this filter.
    """
    telemetry = (
        "" if include_telemetry
        else "AND NOT COALESCE((payload->>'llm_call')::boolean, false)"
    )
    with _unit(session) as s:
        if kind:
            cur = s.execute(
                f"""
                SELECT * FROM maestro.events
                WHERE module_id = %s AND kind = %s {telemetry}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (module_id, kind, limit),
            )
        else:
            cur = s.execute(
                f"""
                SELECT * FROM maestro.events
                WHERE module_id = %s {telemetry}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (module_id, limit),
            )
        return [dict(r) for r in cur.fetchall()]


# ── cost / observability (U-24) ───────────────────────────────────────────────
# Every ComputeProvider.complete() call is recorded as an event carrying a
# payload->'llm' object ({verb, tier, model, input_tokens, output_tokens,
# cost_usd, duration_ms}). Exactly one llm-bearing event exists per call, so a
# SUM over payload->'llm' never double-counts. These helpers are the read side.

def cost_summary(since: str | None = None, *, session: Session | None = None) -> dict:
    """Per-Module + fleet-total LLM spend, summed from event payloads (U-24).

    Returns {"modules": [{module_id, name, composer_name, calls, input_tokens,
    output_tokens, cost_usd}, ...], "total": {calls, input_tokens,
    output_tokens, cost_usd}}. LEFT JOIN so a Module with zero spend still
    appears (cost 0). `since` (ISO-8601 timestamp) optionally windows to recent
    spend; it is applied in the JOIN condition so zero-cost Modules stay listed.

    **Archived Modules are excluded** (rows and fleet total): once a Module is
    archived its agent is dormant and it drops off the board, so its historical
    spend must not inflate the live fleet LLM-spend view (mirrors the registry's
    `list_modules(include_archived=False)` default).
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            SELECT m.id AS module_id, m.name, m.composer_name,
                   COUNT(e.id) AS calls,
                   COALESCE(SUM((e.payload->'llm'->>'input_tokens')::bigint), 0)  AS input_tokens,
                   COALESCE(SUM((e.payload->'llm'->>'output_tokens')::bigint), 0) AS output_tokens,
                   COALESCE(SUM((e.payload->'llm'->>'cost_usd')::numeric), 0)     AS cost_usd
            FROM maestro.modules m
            LEFT JOIN maestro.events e
              ON e.module_id = m.id
             AND e.payload ? 'llm'
             AND (%s IS NULL OR e.created_at >= %s)
            WHERE m.archived_at IS NULL
            GROUP BY m.id, m.name, m.composer_name, m.created_at
            ORDER BY m.created_at ASC, m.id ASC
            """,
            (since, since),
        )
        modules: list[dict] = []
        t_calls = t_in = t_out = 0
        t_cost = 0.0
        for r in cur.fetchall():
            row = {
                "module_id": r["module_id"],
                "name": r["name"],
                "composer_name": r["composer_name"],
                "calls": int(r["calls"] or 0),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            }
            modules.append(row)
            t_calls += row["calls"]
            t_in += row["input_tokens"]
            t_out += row["output_tokens"]
            t_cost += row["cost_usd"]
        return {
            "modules": modules,
            "total": {
                "calls": t_calls,
                "input_tokens": t_in,
                "output_tokens": t_out,
                "cost_usd": round(t_cost, 6),
            },
        }


def llm_cost_by_model(*, session: Session | None = None) -> list[dict]:
    """Cumulative LLM cost + tokens grouped by (module, model) — the /metrics
    label set (U-24). Bounded cardinality (few Modules × few models).

    Archived Modules are excluded, matching `cost_summary` — the /costs and
    /metrics spend surfaces must agree, so archived spend drops off both."""
    with _unit(session) as s:
        cur = s.execute(
            """
            SELECT m.name AS module,
                   COALESCE(NULLIF(e.payload->'llm'->>'model', ''), 'unknown') AS model,
                   COALESCE(SUM((e.payload->'llm'->>'cost_usd')::numeric), 0)     AS cost_usd,
                   COALESCE(SUM((e.payload->'llm'->>'input_tokens')::bigint), 0)  AS input_tokens,
                   COALESCE(SUM((e.payload->'llm'->>'output_tokens')::bigint), 0) AS output_tokens
            FROM maestro.events e
            JOIN maestro.modules m ON m.id = e.module_id
            WHERE e.payload ? 'llm'
              AND m.archived_at IS NULL
            GROUP BY m.name, model
            """,
        )
        return [
            {
                "module": r["module"],
                "model": r["model"],
                "cost_usd": float(r["cost_usd"] or 0.0),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
            }
            for r in cur.fetchall()
        ]


def events_count_by_kind(*, session: Session | None = None) -> dict:
    """Total timeline events grouped by kind — the /metrics events gauge (U-24)."""
    with _unit(session) as s:
        cur = s.execute("SELECT kind, COUNT(*) AS n FROM maestro.events GROUP BY kind")
        return {r["kind"]: int(r["n"]) for r in cur.fetchall()}


# ── proposals ─────────────────────────────────────────────────────────────────

def insert_proposal(
    *,
    module_id: int,
    diff: str,
    rationale: str,
    confidence: float,
    event_id: int | None = None,
    new_content: str | None = None,
    base_version: str | None = None,
    impact: str | None = None,
    impact_reasons: list | dict | None = None,
    impact_verdict: str | None = None,
    session: Session | None = None,
) -> dict:
    """Create a proposal artifact (DESIGN.md §6). Returns the inserted row.

    `new_content` (the full proposed source write_source receives) and
    `base_version` (the propose-time concurrency anchor) are persisted so the
    COLD approval round-trip can reconstruct the Apply payload — a human
    approves long after Propose, in a separate request. Both are nullable for
    Propose-only Modules (no full source to carry).

    `impact` is the per-change impact zone computed by the heuristic over the
    diff (one of 'green', 'yellow', 'red'). `impact_reasons` is the heuristic's
    supporting evidence (e.g. ["touches secrets", "signature change"]) for audit
    and UI. `impact_verdict` (migration 013) is the machine-readable half of the
    same classification — 'assessed' or 'unassessable' — and is what the read
    surface discriminates the two kinds of red on, so the reason prose stays
    presentational. All three are nullable: legacy callers that do not supply
    them produce NULL columns, which governance treats as unclassified.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            INSERT INTO maestro.proposals
              (module_id, event_id, diff, rationale, confidence,
               new_content, base_version, impact, impact_reasons, impact_verdict)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                module_id,
                event_id,
                diff,
                rationale,
                round(float(confidence), 3),
                new_content,
                base_version,
                impact,
                psycopg2.extras.Json(impact_reasons) if impact_reasons is not None else None,
                impact_verdict,
            ),
        ).fetchone()
        return dict(row)


def list_proposals(
    module_id: int,
    status: str | None = None,
    limit: int = 20,
    *,
    session: Session | None = None,
) -> list[dict]:
    """List proposals for a module, optionally filtered by status, newest first."""
    with _unit(session) as s:
        if status:
            cur = s.execute(
                """
                SELECT * FROM maestro.proposals
                WHERE module_id = %s AND status = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (module_id, status, limit),
            )
        else:
            cur = s.execute(
                """
                SELECT * FROM maestro.proposals
                WHERE module_id = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (module_id, limit),
            )
        return [dict(r) for r in cur.fetchall()]


def get_proposal(proposal_id: int, *, session: Session | None = None) -> dict | None:
    """Fetch a single proposal row by id (approval round-trip reads this)."""
    with _unit(session) as s:
        row = s.execute(
            "SELECT * FROM maestro.proposals WHERE id = %s", (proposal_id,)
        ).fetchone()
        return dict(row) if row else None


# Every status `maestro.proposal_status` can hold (migrations 004 and 014). The
# test doubles check against this too: a status the database would refuse has to
# fail in a unit test, not in front of an operator.
PROPOSAL_STATUSES: frozenset[str] = frozenset({
    "pending", "approved", "rejected", "applied", "rolled_back",
    "blocked", "conflict", "failed",
})


def update_proposal_status(
    proposal_id: int,
    status: str,
    *,
    applied_version: str | None = None,
    session: Session | None = None,
) -> None:
    """Advance a proposal's status. Stamps reviewed_at/applied_at as appropriate.

    Valid statuses: `PROPOSAL_STATUSES`; anything else raises ValueError before
    the database is touched.

    `applied_version` — the engine revision id produced by a successful Apply
    (the return value of write_source / ApplyResult.new_version). Only relevant
    when status='applied'; ignored for all other statuses. When provided for an
    'applied' transition the column is stamped in the same UPDATE so the record
    is complete atomically. Defaults to None, leaving the column untouched, so
    all existing callers continue to work unchanged.
    """
    if status not in PROPOSAL_STATUSES:
        raise ValueError(f"unknown proposal status {status!r}")
    with _unit(session) as s:
        if status in ("approved", "rejected"):
            s.execute(
                """
                UPDATE maestro.proposals
                SET status = %s, reviewed_at = NOW()
                WHERE id = %s
                """,
                (status, proposal_id),
            )
        elif status == "applied":
            if applied_version is not None:
                s.execute(
                    """
                    UPDATE maestro.proposals
                    SET status = %s, applied_at = NOW(), applied_version = %s
                    WHERE id = %s
                    """,
                    (status, applied_version, proposal_id),
                )
            else:
                s.execute(
                    """
                    UPDATE maestro.proposals
                    SET status = %s, applied_at = NOW()
                    WHERE id = %s
                    """,
                    (status, proposal_id),
                )
        elif status == "pending":
            # Reopen (U-15): back to pending clears the review stamp so the
            # ledger never shows a "pending" row that claims to have already
            # been reviewed. The next approve/reject re-stamps it.
            s.execute(
                """
                UPDATE maestro.proposals
                SET status = %s, reviewed_at = NULL
                WHERE id = %s
                """,
                (status, proposal_id),
            )
        else:
            s.execute(
                "UPDATE maestro.proposals SET status = %s WHERE id = %s",
                (status, proposal_id),
            )


# ── snapshots ─────────────────────────────────────────────────────────────────

def snapshot_before_apply(
    *,
    module_id: int,
    proposal_id: int,
    source: str,
    engine_adapter: str,
    runnable_ref: str,
    language: str | None = None,
    schema: dict | None = None,
    version: str | None = None,
    session: Session | None = None,
) -> dict:
    """Capture the pre-Apply source version for rollback (DESIGN.md §6).

    Must be called BEFORE write_source()/Apply. Returns the snapshot row.

    `language` — the runnable's language at snapshot time (e.g. python3, deno,
    bash). Required for a faithful restore of non-python3 runnables.

    `schema` — the runnable's input schema at snapshot time. Wrapped with
    psycopg2.extras.Json when non-None (same pattern as impact_reasons); plain
    None becomes SQL NULL, preserving the pre-008 behaviour for callers that
    do not supply it.

    `version` — the engine revision id being overwritten (the live version at
    Apply time). Used as a rollback concurrency anchor and for audit.

    All three default to None so existing callers continue to work unchanged.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            INSERT INTO maestro.snapshots
              (module_id, proposal_id, source, engine_adapter, runnable_ref,
               language, schema, version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                module_id,
                proposal_id,
                source,
                engine_adapter,
                runnable_ref,
                language,
                psycopg2.extras.Json(schema) if schema is not None else None,
                version,
            ),
        ).fetchone()
        return dict(row)


def get_apply_event(
    module_id: int, proposal_id: int, *, session: Session | None = None
) -> dict | None:
    """Return the most recent kind='apply' event for `proposal_id` that carries
    a `new_version` (U-04 recovery path).

    The status-stamp UPDATE (`update_proposal_status(..., applied_version=...)`)
    and this event's INSERT are one `transaction()` on the Apply path, so they
    land together. Records written before that seam existed did not, and a crash
    between the two left `proposals.applied_version` NULL even though the write
    had landed. `ModuleAgent.rollback` calls this to recover the produced version
    from the event's payload instead of degrading to a blind restore. Returns
    None if no such event exists (e.g. the proposal was never applied, or the
    crash happened before the event itself was recorded).
    """
    with _unit(session) as s:
        row = s.execute(
            """
            SELECT * FROM maestro.events
            WHERE module_id = %s
              AND kind = 'apply'
              AND (payload ->> 'proposal_id')::int = %s
              AND payload ? 'new_version'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (module_id, proposal_id),
        ).fetchone()
        return dict(row) if row else None


def fetch_snapshot_for_rollback(proposal_id: int, *, session: Session | None = None) -> dict | None:
    """Return the snapshot captured before a given proposal was applied.

    Returns None if the proposal was never applied (no snapshot exists).

    Ordered ASC (earliest first) so the genuine PRE-APPLY snapshot is the
    restore target. A forced rollback inserts a second snapshot (of the drifted
    live state, for its own reversibility) under the same proposal_id; that one
    is NEWER, so a DESC order would wrongly restore the drifted state on a later
    rollback. The first snapshot for a proposal is always the pre-Apply one.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            SELECT * FROM maestro.snapshots
            WHERE proposal_id = %s
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            (proposal_id,),
        ).fetchone()
        return dict(row) if row else None


# ── memory ────────────────────────────────────────────────────────────────────
# All memory helpers REQUIRE module_id. Cross-module reads are not provided.

_DEDUP_SIM = 0.95  # cosine similarity threshold — mirrors cc_memory convention


def _vec_literal(vec: list[float]) -> str:
    """Format a vector for pgvector ::vector cast (no pgvector adapter needed)."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def memory_upsert(
    *,
    module_id: int,
    kind: str,
    content: str,
    embedding: list[float],
    session: Session | None = None,
) -> bool:
    """Insert a memory item for a module unless a near-duplicate already exists.

    Returns True if stored, False if deduplicated.
    Isolation: scoped to module_id — will not read other modules' memories.
    """
    with _unit(session) as s:
        vec = _vec_literal(embedding)

        # Dedup check within this module only
        row = s.execute(
            """
            SELECT 1 - (embedding <=> %s::vector) AS sim
            FROM maestro.memory
            WHERE module_id = %s AND embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector
            LIMIT 1
            """,
            (vec, module_id, vec),
        ).fetchone()
        if row and row["sim"] is not None and row["sim"] >= _DEDUP_SIM:
            return False

        s.execute(
            """
            INSERT INTO maestro.memory
              (module_id, kind, content, embedding, content_tsv)
            VALUES (%s, %s, %s, %s::vector, to_tsvector('english', %s))
            """,
            (module_id, kind, content, vec, content),
        )
        return True


def memory_search(
    *,
    module_id: int,
    embedding: list[float],
    k: int = 10,
    session: Session | None = None,
) -> list[dict]:
    """Top-k semantic (cosine) search, scoped strictly to module_id.

    Returns list of {id, kind, content, sim}.
    """
    with _unit(session) as s:
        vec = _vec_literal(embedding)
        cur = s.execute(
            """
            SELECT id, kind, content,
                   1 - (embedding <=> %s::vector) AS sim
            FROM maestro.memory
            WHERE module_id = %s AND embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector
            LIMIT %s
            """,
            (vec, module_id, vec, k),
        )
        return [dict(r) for r in cur.fetchall()]


def memory_fts(
    *,
    module_id: int,
    query: str,
    k: int = 10,
    session: Session | None = None,
) -> list[dict]:
    """Full-text search within a module's memory.

    Returns list of {id, kind, content, rank}.
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            SELECT m.id, m.kind, m.content,
                   ts_rank_cd(m.content_tsv, q) AS rank
            FROM maestro.memory m,
                 websearch_to_tsquery('english', %s) q
            WHERE m.module_id = %s AND m.content_tsv @@ q
            ORDER BY rank DESC
            LIMIT %s
            """,
            (query, module_id, k),
        )
        return [dict(r) for r in cur.fetchall()]


def memory_recent(
    *,
    module_id: int,
    limit: int = 20,
    session: Session | None = None,
) -> list[dict]:
    """Most-recent memory items for a module (the U-14 memory panel's default
    view — no search query). Scoped strictly to module_id like the search
    helpers above.

    Returns list of {id, kind, content, created_at, recall_count,
    last_recalled_at}.
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            SELECT id, kind, content, created_at, recall_count, last_recalled_at
            FROM maestro.memory
            WHERE module_id = %s
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (module_id, limit),
        )
        return [dict(r) for r in cur.fetchall()]


def memory_touch_recall(module_id: int, ids: list[int], *, session: Session | None = None) -> None:
    """Bump recall stats for surfaced memory items (mirrors cc_memory pattern).

    Scoped to module_id as a safety guard — will not touch other modules' rows.
    """
    if not ids:
        return
    with _unit(session) as s:
        s.execute(
            """
            UPDATE maestro.memory
            SET recall_count = recall_count + 1, last_recalled_at = NOW()
            WHERE module_id = %s AND id = ANY(%s)
            """,
            (module_id, ids),
        )


# --------------------------------------------------------------------------- #
# Global operator context (U-20b) — one authored markdown blob for the fleet.
# Distinct from per-Module LEARNED memory (maestro.memory): this is an
# operator-authored seed injected into every agent's prompts, never written by
# agents. Single-row table (migration 011).
# --------------------------------------------------------------------------- #
def get_global_context(*, session: Session | None = None) -> str:
    with _unit(session) as s:
        row = s.execute("SELECT content FROM maestro.global_context WHERE id = TRUE").fetchone()
        return row["content"] if row else ""


def set_global_context(content: str, *, session: Session | None = None) -> str:
    """Upsert the single context row; returns the stored content.

    Length policy is enforced at the host boundary (422 past the cap) — this
    helper stores what it is given so the cap lives in exactly one place.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            INSERT INTO maestro.global_context (id, content, updated_at)
            VALUES (TRUE, %s, NOW())
            ON CONFLICT (id)
            DO UPDATE SET content = EXCLUDED.content, updated_at = NOW()
            RETURNING content
            """,
            (content,),
        ).fetchone()
        return row["content"]
