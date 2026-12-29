# Maestro Orchestrator Host

The consolidated agent runtime (DESIGN.md §9, §11 step 3). One FastAPI process
that replaces the two legacy runners (`orchestrator/main.py` + `agents/runner.py`).

Entrypoint: `uvicorn orchestrator.host.main:app --host 0.0.0.0 --port 8002`
(the `orchestrator` container runs this; build context is the repo root).

## What it does

- Loads one `ModuleAgent` per `maestro.modules` row into an `AgentRegistry`,
  wiring each with the right engine adapter (token resolved from `secret_handle`),
  a per-Module `ComputeProvider`, and the `maestro.db` helpers.
- **Watch — push (primary):** `POST /module/failure` receives the engine's
  error-handler payload, normalises it to a `FailureEvent`, routes it by Module
  identity, runs Watch→Diagnose→Propose, and **stops before Apply**.
- **Watch — poll (backstop, always on):** `Poller` polls each distinct adapter's
  `poll_failures()` on the host clock and routes through the SAME surface. The
  agent never learns which path delivered an event.
- Enforces the governance gate at the approval boundary: the ONLY path that
  writes to an engine is `POST /proposals/{id}/approve`, which calls
  `agent.apply(artifact, approved=True)`. Nothing else can trigger a write.

## API contract (§7 — the core↔frontend boundary)

| Method | Path | Purpose |
|---|---|---|
| GET  | `/health` | liveness + loaded-agent count + the DB's schema version (`ok:false` on a mismatch) |
| POST | `/module/failure` | **Watch push webhook** — engine error handler posts here |
| GET  | `/modules` | list Modules + per-Module status (green/yellow/red/offline) |
| GET  | `/modules/{id}` | Module detail + recent events + recent proposals |
| GET  | `/modules/{id}/events` | timeline (filter `?kind=`, `?limit=`) |
| GET  | `/modules/{id}/proposals` | proposals (filter `?status=`, `?limit=`) |
| POST | `/modules/{id}/converse` | natural-language entry `{message, allow_invoke}` |
| GET  | `/proposals/{id}` | single proposal (includes full `new_content`) |
| POST | `/proposals/{id}/approve` | **the gate** — approve → Apply (`approved=True`) |
| POST | `/proposals/{id}/reject` | reject — marks rejected, writes nothing |
| POST | `/proposals/{id}/rollback` | one-action rollback of an applied proposal |
| POST | `/admin/reload` | rebuild the registry (Module added/removed) |
| WS   | `/ws` | live deltas (`failure_handled`, `proposal_applied`, …) |

Proposal apply outcomes: `applied | queued | blocked | conflict | failed`.

## Module layout

```
orchestrator/host/
  main.py       # entrypoint — builds REAL deps, exposes module-level `app`
  app.py        # create_app(HostDeps) — FastAPI routes (the §7 contract)
  registry.py   # AgentRegistry + loader (implements routing.Registry)
  adapters.py   # AdapterFactory — engine name → EngineAdapter (only Windmill import)
  secrets.py    # SecretStore — resolve token by handle (EnvSecretStore for MVP)
  intake.py     # FailureIntake — push, poll and drain all go through it
  poller.py     # Poller — asks each adapter for new failures
  drainer.py    # Drainer — claims queued failures and has them handled
  serialize.py  # dataclasses/rows → §7 JSON wire shapes
  fleet.py      # Fleet — create, change, archive, restore, reload, discover
  events.py     # EventHub — in-process pub/sub for the WS stream
```

## Notes / tradeoffs

- **Sync DB in async:** `maestro.db` is sync psycopg2. Route handlers offload db
  calls via `asyncio.to_thread`. The brief sync db calls inside an agent verb
  (`handle_failure`/`apply`) run inside the verb's awaited coroutine and are an
  accepted MVP tradeoff (LLM/engine I/O dominates).
- **Compute endpoint in-container:** the Ollama transport defaults to `localhost`.
  For correct compute inside the container, set a Module's
  `compute_config.endpoint` to `http://ollama:11434` (or run host-network).
- **WS is non-durable:** clients re-fetch REST state on connect, then receive
  live deltas. A replayable stream is post-MVP.
