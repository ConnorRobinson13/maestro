-- Maestro: persist language, schema, and version on the snapshot artifact.
--
-- Why: rollback restores a pre-Apply snapshot by re-writing it to the engine.
-- The existing snapshots table stores only the runnable's source text. For a
-- faithful restore the adapter also needs the language the runnable was written
-- in (e.g. python3, deno, bash), the input schema (which the engine enforces),
-- and the live engine revision id at snapshot time (useful as a concurrency
-- anchor and for audit). Without these the restored runnable loses metadata
-- that the engine considers part of the runnable's definition.
--
-- language text NULL  — the runnable's language at snapshot time (e.g. python3,
--                       deno, bash). NULL for legacy snapshot rows that pre-date
--                       this migration; those rows restore source-only as before.
-- schema   jsonb NULL — the runnable's input schema at snapshot time. NULL when
--                       the runnable had no schema, or for legacy rows.
-- version  text NULL  — the engine revision id being overwritten at Apply time
--                       (the live version, not the proposal's base_version).
--                       Useful as a rollback concurrency anchor and for audit.
--                       NULL for legacy rows.
--
-- All three columns are NULL-able so pre-008 snapshot rows remain valid without
-- a backfill.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/008_snapshot_fidelity.sql
--
-- Idempotent (ADD COLUMN IF NOT EXISTS).

ALTER TABLE maestro.snapshots
  ADD COLUMN IF NOT EXISTS language TEXT,
  ADD COLUMN IF NOT EXISTS schema   JSONB,
  ADD COLUMN IF NOT EXISTS version  TEXT;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.snapshots DROP COLUMN IF EXISTS language;
-- ALTER TABLE maestro.snapshots DROP COLUMN IF EXISTS schema;
-- ALTER TABLE maestro.snapshots DROP COLUMN IF EXISTS version;
-- COMMIT;
