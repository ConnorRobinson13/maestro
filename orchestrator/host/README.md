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
  identity and queues it. The drainer then runs Watch→Diagnose→Propose.
- **Watch — poll (backstop, always on):** `Poller` polls each distinct adapter's
  `poll_failures()` on the host clock and routes through the SAME surface. The
  agent never learns which path delivered an event.
- Enforces the governance gate. An engine write happens in two cases: an operator
  approves a proposal, or a green-impact fix is drafted on a green Module, which
  applies without asking. Everything else waits or is blocked. Rollback is
  operator-only.

## API

Every endpoint, its auth and the live events are in [`CONTRACT.md`](./CONTRACT.md).
A test keeps that file and `openapi.json` in step with the code.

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
