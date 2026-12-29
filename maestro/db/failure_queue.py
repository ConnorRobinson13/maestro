"""maestro.db.failure_queue — query helpers for maestro.failure_queue.

Transaction scope and dict-row return shape mirror maestro/db/__init__.py: the
connection comes from `maestro.db.pool` (psycopg2 + RealDictCursor +
DATABASE_URL from infra/.env), and the scope decides when it commits.

All helpers are synchronous (psycopg2). The async orchestrator host should
call these via run_in_executor or use asyncpg directly — same pattern the rest
of maestro.db follows.

Like the helpers in the package root, each takes an optional `session=` to join
a caller's `maestro.db.transaction()` unit of work instead of committing on its
own — e.g. claiming a row and appending the event it produces as one commit.
Omitting it keeps the historical behaviour: one transaction per helper call.

Per-module serialization contract
----------------------------------
claim_due_failures enforces at-most-one-in-flight per module at two levels:

  Cross-cycle guard (NOT EXISTS):
    A module that already has a row in status='processing' from a prior cycle
    yields zero new claims. This guard uses the statement-start snapshot and
    is therefore sufficient for rows that entered 'processing' before this
    statement began.

  Intra-batch guard (ROW_NUMBER window):
    Within a single claim call, the candidates CTE may find multiple due rows
    for the same module (e.g. two pending rows, none yet processing). The NOT
    EXISTS guard cannot see the sibling claimed CTE's UPDATE mid-statement, so
    without an intra-batch guard both rows would pass and two workers would run
    concurrently for the same module. ROW_NUMBER() OVER (PARTITION BY
    module_id ORDER BY next_attempt_at, id) selects only rn=1 for each
    non-NULL module_id, ensuring at most one row per module enters the claimed
    UPDATE per call.

  NULL module_id rows are exempt from both guards — unrouted failures are
  always claimable and are never collapsed against each other.
"""

from __future__ import annotations

import datetime
from typing import Any

import psycopg2
import psycopg2.extras

# `_unit(session)` is how a helper body reaches the database: the caller's
# session when there is one, a transaction of its own when there is not. No
# helper below commits or closes — the scope that opened it owns the outcome.
from maestro.db import Session, _unit

# ── enqueue ───────────────────────────────────────────────────────────────────


def enqueue_failure(
    engine: str,
    module_id: int | None,
    runnable_ref: str,
    job_id: str | None,
    raw_payload: dict[str, Any],
    occurred_at: datetime.datetime | None = None,
    *,
    session: Session | None = None,
) -> dict | None:
    """Insert a failure event into the queue, deduplicating by (engine, job_id).

    `occurred_at` is the engine job's real start/occurrence timestamp (e.g.
    Windmill job started_at). It is used by max_stored_occurred_at() to seed
    the poll backstop cursor correctly across restarts. Pass None when the
    adapter cannot determine the job's occurrence time; the column is nullable.

    Returns the inserted row as a dict, or None if the row already existed
    (conflict on the UNIQUE (engine, job_id) constraint). Callers should treat
    None as success — the event is already durably stored.

    A failure with no job id (None or "") has nothing to be deduplicated by, so
    it is always stored: two of them may well be two failures.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            INSERT INTO maestro.failure_queue
              (engine, module_id, runnable_ref, job_id, raw_payload, occurred_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (engine, job_id) DO NOTHING
            RETURNING *
            """,
            (
                engine,
                module_id,
                runnable_ref,
                job_id or None,
                psycopg2.extras.Json(raw_payload),
                occurred_at,
            ),
        ).fetchone()
        return dict(row) if row else None


# ── drainer claim ─────────────────────────────────────────────────────────────


def claim_due_failures(limit: int = 10, *, session: Session | None = None) -> list[dict]:
    """Atomically claim up to `limit` due failure rows for the drainer.

    Selection criteria
    ------------------
    * status IN ('pending', 'failed')
    * next_attempt_at <= now()
    * Per-module serialization — two guards, both required:

      Cross-cycle guard (NOT EXISTS on status='processing'):
        Skips any module that already has an in-flight row from a prior cycle.
        Evaluated against the statement-start snapshot, so it is blind to rows
        being flipped by the sibling claimed CTE within THIS statement — that
        is why the intra-batch guard is also needed.

      Intra-batch guard (ROW_NUMBER PARTITION BY module_id):
        Within a single call, a module may have multiple due rows and no prior
        processing row, so all of them pass the cross-cycle NOT EXISTS check.
        The window function over the locked pool keeps only rn=1 (earliest
        next_attempt_at, then lowest id) per non-NULL module_id, collapsing
        multiple candidates for the same module down to one per call.

    NULL module_id rows bypass both guards — unrouted failures are always
    individually claimable and are never collapsed against each other.

    CTE structure (three steps before the UPDATE):

      locked    — base table scan with FOR UPDATE SKIP LOCKED.
                  FOR UPDATE cannot reference a CTE by alias in PG16, so the
                  lock must be taken here at the innermost base-table scan.
                  We grab a pool of (limit * 10) rows — larger than `limit`
                  so that after the intra-batch dedup step the final LIMIT
                  can still be satisfied. SKIP LOCKED lets concurrent drainer
                  processes proceed without blocking each other.

      deduped   — window function (ROW_NUMBER) over the locked pool.
                  Window functions cannot appear in the same query level as
                  FOR UPDATE, so this must be a separate CTE wrapping locked.

      candidates — filter to rn=1, apply the real LIMIT, order by id for
                  stable deadlock-free UPDATE order.

    Returns the claimed rows already flipped to status='processing'.

    The claim is one statement, so the whole select-dedup-flip is atomic
    regardless of which transaction it runs in. Handed a `session`, the claim
    joins that unit of work: the row locks and the 'processing' flip become
    visible to other drainers only when the caller's scope commits, and a raise
    anywhere in that scope un-claims the rows. That is the point — claiming a
    row and recording what it produced stop being two separate outcomes.
    """
    # Pool size: fetch more than `limit` so the intra-batch dedup step can
    # always fill the output up to `limit` distinct modules. 10x is
    # conservative — real drains are small; the partial index keeps this fast.
    pool = limit * 10
    with _unit(session) as s:
        cur = s.execute(
            """
            WITH locked AS (
              -- Base scan: apply status/time filter and cross-cycle guard,
              -- then lock rows immediately. FOR UPDATE must be on the base
              -- table (not a CTE alias) — this is the only level where locking
              -- is legal. SKIP LOCKED prevents drainer-vs-drainer blocking.
              SELECT fq.id, fq.module_id, fq.next_attempt_at
              FROM maestro.failure_queue fq
              WHERE fq.status IN ('pending', 'failed')
                AND fq.next_attempt_at <= NOW()
                AND (
                  -- NULL module_id: never serialized, always eligible.
                  fq.module_id IS NULL
                  OR
                  -- Cross-cycle guard: skip modules that already have an
                  -- in-flight row from a prior (committed) cycle.
                  NOT EXISTS (
                    SELECT 1
                    FROM maestro.failure_queue inf
                    WHERE inf.module_id = fq.module_id
                      AND inf.status = 'processing'
                  )
                )
              ORDER BY fq.next_attempt_at ASC, fq.id ASC
              LIMIT %s
              FOR UPDATE SKIP LOCKED
            ),
            deduped AS (
              -- Intra-batch guard: window function cannot share a query level
              -- with FOR UPDATE, so it runs here over the already-locked pool.
              -- ROW_NUMBER() partitions by module_id so only the earliest due
              -- row per module advances. NULL module_id rows each get rn=1
              -- (each NULL is its own partition of size 1).
              SELECT
                id,
                CASE
                  WHEN module_id IS NULL THEN 1
                  ELSE ROW_NUMBER() OVER (
                    PARTITION BY module_id
                    ORDER BY next_attempt_at ASC, id ASC
                  )
                END AS rn
              FROM locked
            ),
            candidates AS (
              -- Trim to the requested limit; stable id order avoids
              -- deadlocks when two drainers claim overlapping pools.
              SELECT id FROM deduped
              WHERE rn = 1
              ORDER BY id
              LIMIT %s
            ),
            claimed AS (
              UPDATE maestro.failure_queue fq
              SET status     = 'processing',
                  updated_at = NOW()
              FROM candidates
              WHERE fq.id = candidates.id
              RETURNING fq.*
            )
            SELECT * FROM claimed
            """,
            (pool, limit),
        )
        return [dict(r) for r in cur.fetchall()]


# ── terminal state transitions ────────────────────────────────────────────────


def mark_handled(id: int, *, session: Session | None = None) -> bool:
    """Transition a row to status='handled' after successful processing.

    Guards on status='processing' to avoid clobbering a row that was
    concurrently reclaimed by a drainer restart or replayed by an operator.

    Returns True if the row was updated, False if it was not found in
    status='processing' (already transitioned — caller may log and ignore).
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            UPDATE maestro.failure_queue
            SET status = 'handled', updated_at = NOW()
            WHERE id = %s AND status = 'processing'
            """,
            (id,),
        )
        return cur.rowcount == 1


def reschedule_failure(
    id: int,
    *,
    attempts: int,
    next_attempt_at: datetime.datetime,
    last_error: str,
    session: Session | None = None,
) -> bool:
    """Transition a row back to status='failed' with updated backoff fields.

    Call this when the handler raises and the row still has retries remaining.
    `attempts` is the new cumulative attempt count (caller increments).
    `next_attempt_at` is the absolute wall-clock time for the next retry.

    Guards on status='processing' — same reclaim-race protection as
    mark_handled. Returns True if updated, False if the row was not in
    status='processing' (caller may log and ignore).
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            UPDATE maestro.failure_queue
            SET status          = 'failed',
                attempts        = %s,
                next_attempt_at = %s,
                last_error      = %s,
                updated_at      = NOW()
            WHERE id = %s AND status = 'processing'
            """,
            (attempts, next_attempt_at, last_error, id),
        )
        return cur.rowcount == 1


def mark_dead(
    id: int, *, attempts: int, last_error: str, session: Session | None = None
) -> bool:
    """Transition a row to status='dead' (retries exhausted).

    `attempts` is the final count, the attempt that just failed included.

    Dead rows are surfaced via list_dead() / GET /dlq and can be replayed by
    an operator via replay_failure().

    Guards on status='processing' — same reclaim-race protection as
    mark_handled. Returns True if updated, False if not found in
    status='processing'.
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            UPDATE maestro.failure_queue
            SET status     = 'dead',
                attempts   = %s,
                last_error = %s,
                updated_at = NOW()
            WHERE id = %s AND status = 'processing'
            """,
            (attempts, last_error, id),
        )
        return cur.rowcount == 1


# ── drainer startup reclaim ────────────────────────────────────────────────────


def reclaim_processing(*, session: Session | None = None) -> int:
    """Reset orphaned 'processing' rows back to 'pending' on drainer startup.

    Single-host MVP: at startup nothing is legitimately in-flight, so any row
    left in status='processing' is the residue of a prior crash mid-handle.
    Such a row would otherwise deadlock its module forever — the per-module
    serialization in claim_due_failures refuses to claim a module that already
    has a 'processing' row. Reclaiming them makes the queue self-healing across
    crashes. Returns the number of rows reclaimed.
    """
    with _unit(session) as s:
        cur = s.execute(
            """
            UPDATE maestro.failure_queue
            SET status = 'pending', updated_at = NOW()
            WHERE status = 'processing'
            """
        )
        return cur.rowcount


# ── dead-letter queue ─────────────────────────────────────────────────────────


def list_dead(limit: int = 100, *, session: Session | None = None) -> list[dict]:
    """Return up to `limit` dead rows for GET /dlq, newest first."""
    with _unit(session) as s:
        cur = s.execute(
            """
            SELECT * FROM maestro.failure_queue
            WHERE status = 'dead'
            ORDER BY updated_at DESC
            LIMIT %s
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]


def queue_depth(*, session: Session | None = None) -> dict:
    """Failure-queue row counts grouped by status — the /metrics queue-depth
    gauge (U-24). Returns {status: count} for whatever statuses currently have
    rows (pending/processing/failed/handled/dead). The /metrics endpoint fills
    zero for any absent status and treats a raise as 'DB unavailable' so a scrape
    never 500s."""
    with _unit(session) as s:
        cur = s.execute("SELECT status, COUNT(*) AS n FROM maestro.failure_queue GROUP BY status")
        return {r["status"]: int(r["n"]) for r in cur.fetchall()}


class NotReplayable(Exception):
    """The failure exists, but is still in line, being handled, or done."""

    def __init__(self, id: int, status: str):
        self.status = status
        super().__init__(f"failure {id} is {status} — only a dead or failed one can be replayed")


def replay_failure(id: int, *, session: Session | None = None) -> dict | None:
    """Reset a dead (or failed) row to status='pending' for re-processing.

    Resets attempts to 0, next_attempt_at to now(), and clears last_error so
    the drainer picks it up on the next claim cycle.

    Any other row is left alone and raises `NotReplayable`: replaying one that is
    'processing' would run two handlers for the same failure, and replaying a
    'handled' one would propose the same fix again.

    Returns the updated row, or None if the id does not exist.
    """
    with _unit(session) as s:
        row = s.execute(
            """
            UPDATE maestro.failure_queue
            SET status          = 'pending',
                attempts        = 0,
                next_attempt_at = NOW(),
                last_error      = NULL,
                updated_at      = NOW()
            WHERE id = %s AND status IN ('dead', 'failed')
            RETURNING *
            """,
            (id,),
        ).fetchone()
        if row:
            return dict(row)
        current = s.execute(
            "SELECT status FROM maestro.failure_queue WHERE id = %s", (id,)
        ).fetchone()
        if current:
            raise NotReplayable(id, current["status"])
        return None


# ── poll cursor ───────────────────────────────────────────────────────────────


def max_stored_occurred_at(
    engine: str, *, workspace: str | None = None, session: Session | None = None
) -> str | None:
    """Return ISO-8601 of the latest occurred_at stored for `engine`.

    Give a `workspace` to count only its failures. Each workspace is polled with
    its own cursor, so seeding one from another's newest failure would skip
    whatever it had not reported yet. Rows that do not name a workspace are left
    out: the cursor may then start too early, never too late.

    The poll backstop uses this as a persistent cursor across host restarts:
    after a restart it fetches engine jobs newer than this timestamp to avoid
    re-delivering already-queued failures.

    occurred_at is the engine job's real start/occurrence time (stored by
    enqueue_failure from adapter metadata). Using MAX(occurred_at) rather than
    MAX(created_at) is critical: created_at is the enqueue wall-clock and is
    always LATER than the job's actual occurrence. Seeding the cursor from
    created_at would advance it PAST un-ingested older failures, making them
    invisible to the poll backstop forever. Erring earlier is safe — the
    UNIQUE (engine, job_id) dedup constraint collapses re-polled failures that
    are already stored. Erring later loses data.

    Returns None when no rows with a non-NULL occurred_at exist for the engine
    (first boot or all rows were enqueued without occurred_at metadata); the
    poll backstop should fall back to the engine's own retention horizon.
    """
    with _unit(session) as s:
        row: Any = s.execute(
            """
            SELECT MAX(occurred_at) AS max_ts
            FROM maestro.failure_queue
            WHERE engine = %s
              AND (
                %s::text IS NULL
                OR COALESCE(
                     raw_payload #>> '{event,workspace}',
                     raw_payload #>> '{event,engine_meta,workspace_id}'
                   ) = %s
              )
            """,
            (engine, workspace, workspace),
        ).fetchone()
        if row and row["max_ts"] is not None:
            return row["max_ts"].isoformat()
        return None
