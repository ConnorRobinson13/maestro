-- Maestro: persist the Apply payload on the proposal artifact.
--
-- Why: the approval round-trip is COLD. A failure produces a Proposal now; a
-- human approves it minutes/hours later via the UI, in a different request (and
-- possibly after a host restart). To Apply an approved proposal the host must
-- reconstruct the in-memory ProposalArtifact — specifically the full proposed
-- source (`new_content`, what write_source receives) and the propose-time
-- source version (`base_version`, the optimistic-concurrency anchor, DESIGN.md
-- §6). The original proposals table stored only diff/rationale/confidence, so
-- those two fields would be lost across the round-trip. We persist them here.
--
-- new_content is nullable: a Propose-only Module (engine has no READ_SOURCE)
-- has no full source to carry, only a rationale.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/005_proposal_apply_payload.sql
--
-- Idempotent (IF NOT EXISTS).

ALTER TABLE maestro.proposals
  ADD COLUMN IF NOT EXISTS new_content  TEXT,
  ADD COLUMN IF NOT EXISTS base_version TEXT;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS new_content;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS base_version;
-- COMMIT;
