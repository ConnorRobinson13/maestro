---
name: maestro-mvp-build-order
description: Maestro MVP is built in numbered steps; step 1 (adapter+data) and step 2 (agent runtime) merged to main, step 3 (host) next
metadata:
  type: project
---

Maestro MVP is built as a vertical slice in steps (DESIGN.md §11). As of the catch-up review:
- **Step 1** (engine adapter + data layer): `adapters/base.py`, `adapters/windmill.py`, `maestro/db/__init__.py`, `infra/postgres/migrations/004_maestro_schema.sql` — merged to main.
- **Step 2** (agent runtime): `orchestrator/agents/module_agent.py` (the `ModuleAgent`, all five verbs + gate + snapshot/rollback), `orchestrator/agents/compute.py` (`ComputeProvider` seam), `orchestrator/core/routing.py` (dynamic per-Module routing) — merged to main.
- **Step 3** (the host): the FastAPI host that loads agents into an `AgentRegistry`, owns the `POST /module/failure` webhook, drives the poll loop, and wires the approval round-trip. NOT built yet.

**Why:** steps 1+2 were merged WITHOUT a prior review pass; the review is a catch-up gate before step 3 builds on top.

**How to apply:** the host (step 3) is where the gate is enforced end-to-end with the registry; several step-2 seams are stubs awaiting it (e.g. `routing.Registry` is a Protocol the host implements; the secrets-store resolution of the Windmill token is "upstream"). Judge step-2 code against what the host will need, but don't fault it for the host not existing yet. See [[maestro-pivot]].
