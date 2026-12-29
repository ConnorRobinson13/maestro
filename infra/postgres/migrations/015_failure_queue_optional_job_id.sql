-- 015_failure_queue_optional_job_id: a failure may arrive without a job id (#5).
--
-- The webhook accepts a body that names no job. It was stored as '', and
-- UNIQUE (engine, job_id) then read every later one as a duplicate of the first
-- and dropped it. NULL says what is true — no id — and a unique constraint never
-- treats two NULLs as equal, so each of these failures keeps its own row.
--
-- Policy (see 000_bootstrap header): runnable on an EMPTY database, internally
-- idempotent, and NO BEGIN/COMMIT of its own.

ALTER TABLE maestro.failure_queue ALTER COLUMN job_id DROP NOT NULL;

UPDATE maestro.failure_queue SET job_id = NULL WHERE job_id = '';

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- UPDATE maestro.failure_queue SET job_id = 'none-' || id WHERE job_id IS NULL;
-- ALTER TABLE maestro.failure_queue ALTER COLUMN job_id SET NOT NULL;
