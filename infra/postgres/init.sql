-- Cluster bootstrap — runs once, on first container start, via
-- docker-entrypoint-initdb.d. This file is ONLY for things that must exist
-- before anything else connects; it is not where Maestro's schema lives.
--
-- Maestro's own schema (the maestro.* tables) is owned by the versioned
-- migrations in ../migrations/, applied by the `migrate` service on every
-- `docker compose up` and by `python -m maestro.migrate` outside compose.
-- Adding tables here instead would put them outside that version record, and
-- the schema guard (DESIGN.md, GET /health) would have nothing to check them
-- against.

-- Windmill keeps its own internal database on this cluster.
CREATE DATABASE windmill;
GRANT ALL PRIVILEGES ON DATABASE windmill TO maestro;

-- pgvector, required by maestro.memory's embedding column. Created here
-- because an extension is cluster-level setup, not a schema change.
CREATE EXTENSION IF NOT EXISTS vector;
