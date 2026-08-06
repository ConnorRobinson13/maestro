-- 012_module_archived: soft-archive for modules.
--
-- Archiving a module drops it off the fleet board and puts its operator agent
-- DORMANT (the registry loader excludes archived rows, so no agent is built, no
-- failure is processed, no LLM cost is incurred). History — events, proposals,
-- memory, snapshots — is preserved untouched, and archiving is fully reversible
-- (unarchive = set archived_at back to NULL, then reload the registry).
--
-- Policy (see 000_bootstrap header): runnable on an EMPTY database, internally
-- idempotent, and NO BEGIN/COMMIT of its own (the runner wraps each file in one
-- transaction with its version record).

ALTER TABLE maestro.modules
  ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;

-- The hot path — list active modules / load the registry — filters
-- `archived_at IS NULL` and orders by (created_at, id). A partial index keeps
-- that lookup cheap as archived rows accumulate, and never indexes archived
-- rows (which are read only by the rare Settings "Archived" list).
CREATE INDEX IF NOT EXISTS idx_modules_active
  ON maestro.modules (created_at ASC, id ASC)
  WHERE archived_at IS NULL;
