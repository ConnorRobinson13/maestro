---
name: project-data-layer
description: Maestro six-table schema decisions, migration location, indexes, and runtime assumptions from MVP build-order step 1
metadata:
  type: project
---

Implemented `maestro.*` schema (6 tables) in migration `infra/postgres/migrations/004_maestro_schema.sql`. Query helpers in `maestro/db/__init__.py`.

**agents-vs-modules decision:** agents table is FOLDED into modules. Composer name (`composer_name TEXT NOT NULL`) and agent state (`agent_state JSONB`) are columns on `maestro.modules`. Rationale: strict 1:1 mandated by DESIGN.md §2 — no normalization benefit from a separate table, just a mandatory join. If 1:1 ever breaks, the agent column group is a clean extraction target.

**Embedding dimension:** 768 — matches `nomic-embed-text` used in `memory/ollama.py` (EMBED_DIM = 768) and `cc_memory.memories vector(768)`. Consistent across the per-module brain and the session memory system.

**Indexes added:**
- `events_module_time (module_id, created_at DESC)` — hot path for timeline queries
- `events_module_kind (module_id, kind, created_at DESC)` — filtered timeline (e.g. all failures)
- `proposals_module_time (module_id, created_at DESC)` — proposal list per module
- `proposals_pending (status, module_id) WHERE status = 'pending'` — partial index for approval queue
- `snapshots_module (module_id, created_at DESC)` — rollback lookup
- `snapshots_proposal (proposal_id)` — fast lookup by proposal
- `memory_embedding_hnsw USING hnsw (embedding vector_cosine_ops)` — ANN semantic search
- `memory_tsv_gin USING gin (content_tsv)` — FTS hybrid search
- `memory_module (module_id, created_at DESC)` — per-module scoping

**Runtime assumptions adapters must honor:**
- `modules.secret_handle` — handle string only; runtime resolves against secrets store. Never store raw tokens.
- `modules.compute_config` — JSONB with keys `{provider, model, endpoint}`. Runtime reads this to route LLM calls.
- `modules.apply_zone` — enum `green|yellow|red`; default `yellow`. Runtime enforces governance gate before Apply.
- `proposals.confidence` — NUMERIC(4,3), range 0.000–1.000. Pass as Python float; helper rounds to 3dp.
- `proposals.status` — enum: `pending|approved|rejected|applied|rolled_back`. Use `update_proposal_status()` helper.
- `events.kind` — enum: `failure|health|conversation|diagnosis|apply`.
- `maestro.memory` — all helpers require `module_id`; cross-module reads are not exposed. Always call `memory_upsert` / `memory_search` / `memory_fts` with the module's own id.
- Snapshot MUST be written before Apply via `snapshot_before_apply()`. The rollback path calls `fetch_snapshot_for_rollback(proposal_id)`.
- Connection: same `DATABASE_URL` from `infra/.env` used by `memory/db.py` (psycopg2 sync for scripts; asyncpg pool for FastAPI host).

**cc_memory and public untouched:** confirmed — cc_memory.memories row count stable, public.agent_runs row count stable.

**Why:** MVP build-order step 1; everything downstream (agent class, orchestrator host, proposals/apply loop, UI) depends on these tables.
**How to apply:** verify any new query against these assumptions before writing; do not add cross-module memory reads.
