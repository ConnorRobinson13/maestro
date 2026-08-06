---
name: maestro-data-layer
description: Maestro's Postgres schema (maestro.*), adapter seam, and the per-Module agent runtime contract
metadata:
  type: project
---

Maestro's persistence + seams the agent runtime is built on:

- **Schema `maestro`** (migration `infra/postgres/migrations/004_maestro_schema.sql`): tables `modules`, `events`, `proposals`, `snapshots`, `memory`. The `agents` table is FOLDED into `modules` (strict 1:1). Key columns: `modules.composer_name`, `agent_state` (JSONB), `runnable_ref` (OPAQUE — never parse it), `apply_zone` (green|yellow|red, default yellow), `compute_config` (JSONB {provider,model,endpoint}). Sync query helpers in `maestro/db/__init__.py` (psycopg2). Memory helpers ALWAYS require `module_id` — cross-module reads are not exposed (isolation by construction).
- **Adapter seam** `adapters/base.py`: abstract `EngineAdapter` + `Capability` enum + engine-neutral dataclasses (`FailureEvent`, `Source`, `Proposal`, `ApplyResult`, `RunRecord`, `Runnable`). `WindmillAdapter` is the concrete one. Capabilities are method-probed; `WATCH_PUSH` is the exception — it's a declared class attr (`supports_push`) folded into `capabilities()` because its receiver is the host webhook, not an adapter method.
- **Agent runtime** (this session, step 2): `ModuleAgent` in `orchestrator/agents/module_agent.py` — DI'd adapter/compute/db, the five verbs, governance gating, per-module memory. `ComputeProvider` in `orchestrator/agents/compute.py` wraps `agents/llm.py`. Dynamic routing in `orchestrator/core/routing.py` replaces the old regex `rules.py`.

- **Orchestrator host** (step 3, DONE): consolidated FastAPI runner at `orchestrator/host/` (`main.py` entrypoint = `orchestrator.host.main:app`). `create_app(HostDeps)` is fully DI'd (db/registry/poller/hub) for testing. `AgentRegistry` (registry.py) implements `routing.Registry` + reload. `AdapterFactory` (adapters.py) is the ONLY place WindmillAdapter is imported; tokens resolved by handle via `EnvSecretStore` (secrets.py). Watch push = `POST /module/failure` → normalize.py → `route_and_handle` (poller.py) → `agent.handle_failure` (stops before Apply). Watch poll = `Poller` polling distinct adapters through the SAME `route_and_handle`. The GATE: only `POST /proposals/{id}/approve` calls `agent.apply(approved=True)`. Legacy retired: `orchestrator/main.py`, `scheduler.py`, `agents/runner.py`, `orchestrator/agents/{bach,sub_agent,registry,base}.py`, `orchestrator/core/{rules,approval,db}.py`. Kept: routing.py, compute.py, module_agent.py, notifier.py (channels deferred §13).
- **Schema migration 005** (`infra/postgres/migrations/005_proposal_apply_payload.sql`): adds `proposals.new_content` + `base_version` so the COLD approval round-trip can reconstruct the ApplyArtifact after a restart. `insert_proposal` + `propose()` persist them; `list_modules`/`get_proposal` helpers added to maestro.db.
- **Compose/Dockerfile change:** orchestrator build context is now the REPO ROOT (`context: ..`, `dockerfile: orchestrator/Dockerfile`) because the host imports across packages (adapters/maestro/agents/memory). Dropped the `agent-runner` service. CMD → `orchestrator.host.main:app`.

**Why:** these are the fixed contracts downstream work builds against.

**How to apply:** build against these interfaces; don't rebuild them. Steps 1-3 of the MVP build order are done; next is step 4-6 (Diagnose→Propose diff quality, then the thin UI consuming the §7 contract — documented in `orchestrator/host/README.md`). In-container compute caveat: Ollama transport defaults to localhost; Modules need `compute_config.endpoint=http://ollama:11434`. See [[maestro-pivot]].
