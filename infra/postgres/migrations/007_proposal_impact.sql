-- Maestro: persist impact classification on the proposal artifact.
--
-- Why: the Propose verb now computes a per-change impact zone (green/yellow/red)
-- via a deterministic heuristic over the drafted diff, plus a list of reasons
-- for audit/UI (e.g. ["touches secrets", "signature change"]). Governance uses
-- effective_zone = stricter of (Module.apply_zone ceiling, proposal.impact).
-- The impact must be stored on the proposal so the COLD approval round-trip
-- (human approves after a possible host restart) can recompute effective_zone
-- without re-drafting the proposal.
--
-- impact        text NULL  — one of green | yellow | red; NULL for legacy rows
--                            that pre-date this migration.
-- impact_reasons jsonb NULL — heuristic reason list, for audit and UI; NULL for
--                             legacy rows or when the heuristic produced no
--                             reasons.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/007_proposal_impact.sql
--
-- Idempotent (ADD COLUMN IF NOT EXISTS).

ALTER TABLE maestro.proposals
  ADD COLUMN IF NOT EXISTS impact         TEXT
    CHECK (impact IN ('green', 'yellow', 'red') OR impact IS NULL),
  ADD COLUMN IF NOT EXISTS impact_reasons JSONB;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS impact;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS impact_reasons;
-- COMMIT;
