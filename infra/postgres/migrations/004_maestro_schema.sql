-- Maestro data-layer: six-table schema for the agent-over-orchestration product.
-- Schema: maestro (isolated from cc_memory and public).
-- pgvector extension already enabled by init.sql.
--
-- Apply:
--   docker exec -i infra-postgres-1 psql -U maestro -d maestro < infra/postgres/migrations/004_maestro_schema.sql
--
-- Rollback (explicit down section at bottom of this file).
-- All statements are idempotent (IF NOT EXISTS / DO NOTHING).

-- ============================================================
-- SCHEMA
-- ============================================================

CREATE SCHEMA IF NOT EXISTS maestro;

-- ============================================================
-- TYPES
-- ============================================================

-- Governance zone per DESIGN.md §5
DO $$ BEGIN
  CREATE TYPE maestro.governance_zone AS ENUM ('green', 'yellow', 'red');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Proposal lifecycle
DO $$ BEGIN
  CREATE TYPE maestro.proposal_status AS ENUM ('pending', 'approved', 'rejected', 'applied', 'rolled_back');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Events are either a failure/health signal from the engine, or a conversation turn
DO $$ BEGIN
  CREATE TYPE maestro.event_kind AS ENUM ('failure', 'health', 'conversation', 'diagnosis', 'apply');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ============================================================
-- TABLE: modules
-- ============================================================
-- Design decision: agents table is FOLDED into modules.
-- Rationale: DESIGN.md §2 mandates strict 1:1 (one agent per Module, always).
-- A separate agents table would add a mandatory join on every agent read with
-- zero normalization benefit — both rows are created/deleted together and
-- there is no case where a module row exists without its agent row or vice versa.
-- Trade-off: if the 1:1 ever breaks (e.g. hot-swap an agent without recreating
-- the module) a migration to split the table back out is straightforward —
-- the agent fields here (composer_name, agent_state, compute_config) form a
-- clean column group that can be extracted.

CREATE TABLE IF NOT EXISTS maestro.modules (
  id               BIGSERIAL     PRIMARY KEY,

  -- Identity
  name             TEXT          NOT NULL UNIQUE,

  -- Engine adapter: which engine backs this module ("windmill", "n8n", …)
  engine_adapter   TEXT          NOT NULL,
  -- Runnable reference within the engine (e.g. Windmill path "f/ironman/my-flow")
  runnable_ref     TEXT          NOT NULL,

  -- Secrets: handle only — never raw tokens (DESIGN.md §4.3)
  -- The runtime resolves this handle against the secrets store.
  secret_handle    TEXT,

  -- Compute provider config (per-agent, per DESIGN.md §4.2).
  -- Stored as JSONB so it can hold {provider, model, endpoint} without schema churn.
  -- Example: {"provider": "ollama", "model": "qwen2.5:14b", "endpoint": "http://localhost:11434"}
  compute_config   JSONB         NOT NULL DEFAULT '{}',

  -- Notification channels config (deferred to post-MVP per §13, stored for future use)
  -- Example: {"ntfy": "https://ntfy.sh/my-topic", "slack": "#alerts"}
  channels         JSONB         NOT NULL DEFAULT '{}',

  -- Governance defaults (DESIGN.md §5)
  -- apply_zone: what zone gates Apply by default for this module
  apply_zone       maestro.governance_zone NOT NULL DEFAULT 'yellow',

  -- ---- Agent fields (folded from agents table) ----
  -- Composer name auto-assigned on creation (Bach, Beethoven, …); overridable.
  composer_name    TEXT          NOT NULL,
  -- Per-module agent state bag — conversation context, run counters, last error digest, etc.
  -- Intentionally open JSONB so the agent runtime can evolve its state shape without migrations.
  agent_state      JSONB         NOT NULL DEFAULT '{}',

  -- Audit
  created_at       TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
  updated_at       TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);

-- Keep updated_at current automatically.
CREATE OR REPLACE FUNCTION maestro.touch_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at = NOW();
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS modules_updated_at ON maestro.modules;
CREATE TRIGGER modules_updated_at
  BEFORE UPDATE ON maestro.modules
  FOR EACH ROW EXECUTE FUNCTION maestro.touch_updated_at();

-- ============================================================
-- TABLE: events
-- ============================================================
-- Unified timeline: failures, health pings, conversation turns, diagnoses, applies.
-- Indexed for per-module time-ordered queries (the primary access pattern).

CREATE TABLE IF NOT EXISTS maestro.events (
  id          BIGSERIAL              PRIMARY KEY,
  module_id   BIGINT                 NOT NULL REFERENCES maestro.modules(id) ON DELETE CASCADE,
  kind        maestro.event_kind     NOT NULL,
  -- Raw payload from the engine or conversation turn
  payload     JSONB                  NOT NULL DEFAULT '{}',
  -- Human-readable summary (diagnosis text, conversation snippet, error message)
  summary     TEXT,
  created_at  TIMESTAMPTZ            NOT NULL DEFAULT NOW()
);

-- Per-module time-ordered scan (the hot path: "show me this module's timeline")
CREATE INDEX IF NOT EXISTS events_module_time
  ON maestro.events (module_id, created_at DESC);

-- Kind filter within a module (e.g. "all failures for module X")
CREATE INDEX IF NOT EXISTS events_module_kind
  ON maestro.events (module_id, kind, created_at DESC);

-- ============================================================
-- TABLE: proposals
-- ============================================================
-- One artifact per proposed change (DESIGN.md §6).

CREATE TABLE IF NOT EXISTS maestro.proposals (
  id           BIGSERIAL                PRIMARY KEY,
  module_id    BIGINT                   NOT NULL REFERENCES maestro.modules(id) ON DELETE CASCADE,
  -- The triggering event (failure that prompted this proposal), nullable (can be manual)
  event_id     BIGINT                   REFERENCES maestro.events(id) ON DELETE SET NULL,

  -- The core artifact (DESIGN.md §6)
  diff         TEXT                     NOT NULL,  -- unified diff against runnable source
  rationale    TEXT                     NOT NULL,  -- plain-language explanation
  confidence   NUMERIC(4,3)             NOT NULL   -- 0.000–1.000
                 CHECK (confidence >= 0 AND confidence <= 1),

  status       maestro.proposal_status  NOT NULL DEFAULT 'pending',

  created_at   TIMESTAMPTZ              NOT NULL DEFAULT NOW(),
  reviewed_at  TIMESTAMPTZ,
  applied_at   TIMESTAMPTZ
);

-- Per-module proposal list, newest first
CREATE INDEX IF NOT EXISTS proposals_module_time
  ON maestro.proposals (module_id, created_at DESC);

-- Pending proposals filter (approval queue)
CREATE INDEX IF NOT EXISTS proposals_pending
  ON maestro.proposals (status, module_id)
  WHERE status = 'pending';

-- ============================================================
-- TABLE: snapshots
-- ============================================================
-- Pre-Apply capture for one-action rollback (DESIGN.md §6).
-- Maestro owns this snapshot independently of whether the engine versions natively.

CREATE TABLE IF NOT EXISTS maestro.snapshots (
  id           BIGSERIAL    PRIMARY KEY,
  module_id    BIGINT       NOT NULL REFERENCES maestro.modules(id) ON DELETE CASCADE,
  proposal_id  BIGINT       NOT NULL REFERENCES maestro.proposals(id) ON DELETE CASCADE,
  -- Full source text of the runnable at the moment before Apply
  source       TEXT         NOT NULL,
  -- Which engine the source came from (for the adapter to know how to restore it)
  engine_adapter TEXT       NOT NULL,
  -- Runnable ref at time of snapshot (defensive copy — ref could theoretically change)
  runnable_ref   TEXT       NOT NULL,
  created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- Per-module snapshot lookup (rollback: "what was the state before proposal P?")
CREATE INDEX IF NOT EXISTS snapshots_module
  ON maestro.snapshots (module_id, created_at DESC);

-- Fast lookup by proposal
CREATE INDEX IF NOT EXISTS snapshots_proposal
  ON maestro.snapshots (proposal_id);

-- ============================================================
-- TABLE: memory
-- ============================================================
-- Per-module vector store for the agent brain (DESIGN.md §8).
-- 768-dim: matches nomic-embed-text used in cc_memory.memories and memory/ollama.py.
-- Isolation enforced at schema level: module_id is NOT NULL and all query helpers
-- must always scope by module_id (never cross-module reads).

CREATE TABLE IF NOT EXISTS maestro.memory (
  id               BIGSERIAL    PRIMARY KEY,
  -- Hard FK to module — no orphan rows, no cross-module leakage
  module_id        BIGINT       NOT NULL REFERENCES maestro.modules(id) ON DELETE CASCADE,

  -- Memory kind mirrors cc_memory conventions so the same extract logic can feed both
  kind             TEXT         NOT NULL
                     CHECK (kind IN ('fact','decision','preference','gotcha','episode')),

  content          TEXT         NOT NULL,

  -- 768-dim vector: nomic-embed-text (consistent with cc_memory.memories)
  embedding        vector(768),

  -- BM25/FTS column for hybrid search (same pattern as cc_memory)
  content_tsv      tsvector,

  created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
  last_recalled_at TIMESTAMPTZ,
  recall_count     INT          NOT NULL DEFAULT 0
);

-- Semantic (cosine) search per module — HNSW for low-latency ANN
-- partialindex per module not possible for HNSW; use module_id in WHERE clause always
CREATE INDEX IF NOT EXISTS memory_embedding_hnsw
  ON maestro.memory USING hnsw (embedding vector_cosine_ops);

-- FTS index for hybrid search
CREATE INDEX IF NOT EXISTS memory_tsv_gin
  ON maestro.memory USING gin (content_tsv);

-- Per-module FTS + semantic lookup support
CREATE INDEX IF NOT EXISTS memory_module
  ON maestro.memory (module_id, created_at DESC);

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- To undo everything in this migration run the following block:
--
-- BEGIN;
-- DROP TABLE IF EXISTS maestro.memory       CASCADE;
-- DROP TABLE IF EXISTS maestro.snapshots    CASCADE;
-- DROP TABLE IF EXISTS maestro.proposals    CASCADE;
-- DROP TABLE IF EXISTS maestro.events       CASCADE;
-- DROP TABLE IF EXISTS maestro.modules      CASCADE;
-- DROP FUNCTION IF EXISTS maestro.touch_updated_at CASCADE;
-- DROP TYPE IF EXISTS maestro.event_kind    CASCADE;
-- DROP TYPE IF EXISTS maestro.proposal_status CASCADE;
-- DROP TYPE IF EXISTS maestro.governance_zone CASCADE;
-- DROP SCHEMA IF EXISTS maestro CASCADE;
-- COMMIT;
