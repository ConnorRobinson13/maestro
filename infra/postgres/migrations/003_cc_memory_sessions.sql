-- Ledger of sessions already processed by capture, so the SessionStart backfill can
-- catch sessions whose SessionEnd hook never fired without ever reprocessing one twice.
-- Apply on existing DBs:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < 003_cc_memory_sessions.sql

CREATE TABLE IF NOT EXISTS cc_memory.captured_sessions (
  session_id  TEXT PRIMARY KEY,
  captured_at TIMESTAMPTZ DEFAULT NOW()
);
