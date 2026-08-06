-- Maestro: durable failure queue for the Watch path.
--
-- Why: both Watch ingest paths (POST /module/failure webhook and the poll
-- backstop) previously handled failures inline and dropped them on any handler
-- error or host restart. This table is inserted between ingest and handling so
-- that every failure event survives restarts, handler crashes, and duplicate
-- delivery from push+poll.
--
-- Key design decisions:
--   * UNIQUE (engine, job_id) — push and poll may both deliver the same job
--     failure; the conflict collapses them to one row (INSERT … ON CONFLICT DO
--     NOTHING in enqueue_failure).
--   * module_id is nullable — an engine failure that arrives before Maestro has
--     registered the module is still stored; FK is SET NULL on module deletion
--     (matching the events table's event_id → proposals FK convention).
--   * status is constrained with CHECK (matches the kind IN (…) pattern used
--     for maestro.memory — no separate ENUM type to avoid migration overhead).
--   * Per-module serialization: claim_due_failures excludes any module that
--     already has a row in status='processing', enforcing at-most-one-in-flight
--     per module. NULL module_id rows are NOT serialized against each other.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/006_failure_queue.sql
--
-- Idempotent (IF NOT EXISTS / DO NOTHING).

-- ============================================================
-- TABLE: failure_queue
-- ============================================================

CREATE TABLE IF NOT EXISTS maestro.failure_queue (
  id               BIGSERIAL    PRIMARY KEY,

  -- Owning module; NULL if the failure arrived before the module was registered.
  -- SET NULL on module deletion mirrors the event_id → proposals FK convention.
  module_id        BIGINT       REFERENCES maestro.modules(id) ON DELETE SET NULL,

  -- Which engine emitted the failure (e.g. "windmill", "n8n")
  engine           TEXT         NOT NULL,

  -- Runnable reference within the engine (e.g. "f/ironman/my-flow")
  runnable_ref     TEXT         NOT NULL,

  -- Engine-native job identifier (used for dedup — see UNIQUE below)
  job_id           TEXT         NOT NULL,

  -- The normalized FailureEvent merged with the original webhook/poll body.
  -- Stored as JSONB so the drainer can reconstruct a FailureEvent without a
  -- schema migration when the event shape evolves.
  raw_payload      JSONB        NOT NULL,

  -- Lifecycle state machine:
  --   pending    → claimed by drainer → processing
  --   processing → handler ok         → handled
  --   processing → handler error      → failed (rescheduled with backoff)
  --   failed     → retries exhausted  → dead
  --   dead       → operator replay    → pending (via replay_failure)
  status           TEXT         NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'processing', 'handled', 'failed', 'dead')),

  -- Monotonically increasing attempt counter; incremented by reschedule_failure.
  attempts         INT          NOT NULL DEFAULT 0,

  -- Wall-clock gate for exponential backoff: drainer only claims rows where
  -- next_attempt_at <= now().
  next_attempt_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),

  -- Last handler error string; NULL until the first failure.
  last_error       TEXT,

  created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
  updated_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ── Triggers ────────────────────────────────────────────────────────────────

-- Reuse the touch_updated_at() function created in 004_maestro_schema.sql.
DROP TRIGGER IF EXISTS failure_queue_updated_at ON maestro.failure_queue;
CREATE TRIGGER failure_queue_updated_at
  BEFORE UPDATE ON maestro.failure_queue
  FOR EACH ROW EXECUTE FUNCTION maestro.touch_updated_at();

-- ── Constraints ─────────────────────────────────────────────────────────────

-- Dedup: push and poll delivering the same job failure collapse to one row.
-- enqueue_failure uses INSERT … ON CONFLICT (engine, job_id) DO NOTHING.
-- ADD CONSTRAINT does not support IF NOT EXISTS in PG16; guard with a DO block
-- to keep the migration idempotent.
DO $$ BEGIN
  ALTER TABLE maestro.failure_queue
    ADD CONSTRAINT failure_queue_engine_job_uniq UNIQUE (engine, job_id);
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

-- ── Indexes ─────────────────────────────────────────────────────────────────

-- Drainer claim scan: status + next_attempt_at.
-- Partial index covering only the two claimable states keeps it small; the
-- planner prunes it entirely for handled/dead/processing reads.
CREATE INDEX IF NOT EXISTS failure_queue_claim
  ON maestro.failure_queue (status, next_attempt_at)
  WHERE status IN ('pending', 'failed');

-- Per-module status check: "does this module already have a processing row?"
-- Used inside claim_due_failures to enforce per-module serialization.
CREATE INDEX IF NOT EXISTS failure_queue_module_status
  ON maestro.failure_queue (module_id, status);

-- ============================================================
-- ADDENDUM A — occurred_at (FIX 2: correct poll cursor column)
-- ============================================================
-- The poll backstop seeds its restart cursor from the queue so it doesn't
-- re-deliver failures already stored. The original design used MAX(created_at)
-- (enqueue wall-clock) but the poll cursor is compared against the engine
-- job's started_at. created_at is always LATER, so seeding with it can
-- advance the cursor PAST un-ingested older failures → they are never
-- re-polled. occurred_at stores the engine job's real start/occurrence time
-- (supplied by the adapter from job metadata). Erring earlier is safe (dedup
-- catches re-polls); erring later loses data — occurred_at is correct.

ALTER TABLE maestro.failure_queue
  ADD COLUMN IF NOT EXISTS occurred_at TIMESTAMPTZ;

-- Fast MAX(occurred_at) scan per engine for poll cursor seeding.
CREATE INDEX IF NOT EXISTS failure_queue_engine_occurred
  ON maestro.failure_queue (engine, occurred_at);

-- ============================================================
-- ADDENDUM B — size-cap CHECK constraints (FIX 3: DoS/cost backstop)
-- ============================================================
-- The host truncates at ingest; these constraints are the DB backstop.
-- ADD CONSTRAINT does not support IF NOT EXISTS in PG16; each is wrapped in
-- a DO block (same pattern as the UNIQUE constraint above).

DO $$ BEGIN
  ALTER TABLE maestro.failure_queue
    ADD CONSTRAINT failure_queue_job_id_len
    CHECK (length(job_id) <= 512);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
  ALTER TABLE maestro.failure_queue
    ADD CONSTRAINT failure_queue_runnable_ref_len
    CHECK (length(runnable_ref) <= 512);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- pg_column_size includes the TOAST pointer overhead for large values; the
-- intent is to reject payloads whose on-disk representation exceeds 64 KB.
-- Note: pg_column_size on a JSONB literal in a CHECK is evaluated at INSERT/
-- UPDATE time against the actual stored bytes, which is what we want.
DO $$ BEGIN
  ALTER TABLE maestro.failure_queue
    ADD CONSTRAINT failure_queue_payload_size
    CHECK (pg_column_size(raw_payload) < 65536);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- DROP TABLE IF EXISTS maestro.failure_queue CASCADE;
-- COMMIT;
