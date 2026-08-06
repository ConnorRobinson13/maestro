-- Claude Code session memory: automatic episodic capture + semantic recall.
-- Separate schema so it never collides with app-domain tables (conversations, project_context).
-- pgvector extension is already enabled by init.sql (CREATE EXTENSION vector).
-- init.sql only runs on first container start, so apply this manually on existing DBs:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < 002_cc_memory.sql

CREATE SCHEMA IF NOT EXISTS cc_memory;

CREATE TABLE IF NOT EXISTS cc_memory.memories (
  id               BIGSERIAL PRIMARY KEY,
  session_id       TEXT,
  kind             TEXT NOT NULL CHECK (kind IN ('fact','decision','preference','gotcha','episode')),
  content          TEXT NOT NULL,
  embedding        vector(768),               -- nomic-embed-text dimensionality
  content_tsv      tsvector,                  -- BM25/FTS half of hybrid search
  created_at       TIMESTAMPTZ DEFAULT NOW(),
  last_recalled_at TIMESTAMPTZ,
  recall_count     INT DEFAULT 0
);

-- Vector (semantic) index — cosine. HNSW is future-proof; trivial at single-user scale.
CREATE INDEX IF NOT EXISTS memories_embedding_hnsw
  ON cc_memory.memories USING hnsw (embedding vector_cosine_ops);

-- Keyword (BM25-ish) index for full-text search.
CREATE INDEX IF NOT EXISTS memories_tsv_gin
  ON cc_memory.memories USING gin (content_tsv);
