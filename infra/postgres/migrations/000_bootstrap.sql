-- 000 — bootstrap prerequisites (U-21).
--
-- Historically these objects were created by infra/postgres/init.sql, which
-- only runs on FIRST container start (docker-entrypoint-initdb.d). That made
-- the migration chain non-runnable on a fresh database: 001 ALTERs
-- agent_registry and 002/004 need the pgvector extension, both of which only
-- existed if init.sql had run. This file front-loads exactly those
-- prerequisites so `python -m maestro.migrate` can build the schema from an
-- EMPTY database. On a database initialized by init.sql everything here is a
-- no-op (IF NOT EXISTS throughout).
--
-- Policy from here on: every migration must (1) be runnable on an empty
-- database — never depend on init.sql; (2) be internally idempotent; and
-- (3) contain NO BEGIN/COMMIT of its own — the runner wraps each file in a
-- single transaction (SQL + version record together), and a stray COMMIT
-- would silently break that atomicity.
--
-- Deliberately OUT of scope: application-domain tables belonging to whatever
-- else shares this cluster. This chain carries only what migrations 001-011
-- need; `maestro.migrate` does not reproduce `init.sql` wholesale, and
-- `init.sql` is cluster bootstrap (the Windmill database, pgvector) rather
-- than a place to define schema.
--
-- Apply (standalone):
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/000_bootstrap.sql

-- pgvector — required by 002 (cc_memory.memories.embedding) and 004
-- (maestro.memory.embedding).
CREATE EXTENSION IF NOT EXISTS vector;

-- agent_registry as it existed BEFORE 001 (which adds the agent_type column
-- and seeds a row): 001 must run against this shape so the chain reproduces
-- the real schema evolution. Definition mirrors init.sql minus agent_type.
CREATE TABLE IF NOT EXISTS agent_registry (
  id           SERIAL PRIMARY KEY,
  name         TEXT NOT NULL UNIQUE,
  specialty    TEXT NOT NULL,
  model        TEXT NOT NULL DEFAULT 'claude-sonnet-4-6',
  tools        JSONB,
  persona      TEXT,
  active       BOOLEAN DEFAULT TRUE,
  created_at   TIMESTAMPTZ DEFAULT NOW()
);

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- DROP TABLE IF EXISTS agent_registry CASCADE;
-- DROP EXTENSION IF EXISTS vector CASCADE;  -- only if nothing else uses it
-- COMMIT;
