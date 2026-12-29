-- 014_proposal_outcome_statuses: the three ways an Apply can end short of
-- applied (#3).
--
-- The operator agent has always recorded a stopped Apply on its proposal as
-- 'blocked', 'conflict' or 'failed'. The enum from 004 never had them, so the
-- UPDATE raised and took the apply event down with it: the operator got a 500
-- and the proposal stayed 'approved'.
--
--   blocked  — the governance gate, or the engine, refused the write.
--   conflict — the source changed between Propose and Apply.
--   failed   — the engine could not be read or written.
--
-- ADD VALUE is allowed inside a transaction (Postgres 12+) as long as the new
-- value is not USED in that same transaction. The runner wraps each file in
-- one, so nothing here may reference the new values.
--
-- Policy (see 000_bootstrap header): runnable on an EMPTY database, internally
-- idempotent, and NO BEGIN/COMMIT of its own.

ALTER TYPE maestro.proposal_status ADD VALUE IF NOT EXISTS 'blocked';
ALTER TYPE maestro.proposal_status ADD VALUE IF NOT EXISTS 'conflict';
ALTER TYPE maestro.proposal_status ADD VALUE IF NOT EXISTS 'failed';

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- Postgres cannot drop an enum value. The extra values are harmless to an older
-- build, which never reads them.
