-- Maestro: persist the engine revision id produced by a successful Apply.
--
-- Why: rollback must detect whether a third party modified the runnable after
-- our Apply before it overwrites their change. The check compares the current
-- live engine version against the version OUR Apply produced. That produced
-- version (ApplyResult.new_version returned by write_source) was previously
-- logged only in the events payload and was not retrievable from the proposal
-- itself. Persisting it here lets rollback do:
--
--   live_version != proposal.applied_version → conflict, abort or warn
--
-- applied_version text NULL — the engine revision id produced by our successful
--                             Apply (write_source return value). NULL until the
--                             proposal reaches status='applied'. NULL for legacy
--                             proposal rows that pre-date this migration.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/009_proposal_applied_version.sql
--
-- Idempotent (ADD COLUMN IF NOT EXISTS).

ALTER TABLE maestro.proposals
  ADD COLUMN IF NOT EXISTS applied_version TEXT;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS applied_version;
-- COMMIT;
