-- Maestro: workspace becomes a first-class per-Module attribute (U-13a).
--
-- Why: until now every Windmill adapter was built from the single global
-- WINDMILL_WORKSPACE env var, so all Modules were pinned to one workspace.
-- The control plane (POST /modules, GET /runnables?workspace=) lets each
-- Module live in its OWN engine workspace; the AdapterFactory now resolves
-- the workspace per Module row.
--
-- engine_workspace text NULL — the engine-side workspace this Module's
--                              runnable lives in. NULL means "use the global
--                              env default" (WINDMILL_WORKSPACE), which keeps
--                              every pre-existing row behaving exactly as
--                              before this migration.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/010_module_engine_workspace.sql
--
-- Idempotent (ADD COLUMN IF NOT EXISTS).

ALTER TABLE maestro.modules
  ADD COLUMN IF NOT EXISTS engine_workspace TEXT;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.modules DROP COLUMN IF EXISTS engine_workspace;
-- COMMIT;
