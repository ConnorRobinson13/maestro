# Maestro core↔frontend API/WS contract (U-02 freeze)

This document, `orchestrator/host/openapi.json`, and
`orchestrator/tests/test_contract.py` together freeze the boundary between
`orchestrator/host/app.py` (server) and `frontend/src/lib/types.ts` (client).
The test regenerates the OpenAPI schema from the live `FastAPI` app object and
diffs it against the committed snapshot, checks the WS event-name set emitted
by the host against the frontend's `MaestroEvent` union, and checks every HTTP
route appears in the table below. **If you change a route or a broadcast
`type`, regenerate the snapshot and update this file** (see "Regenerating the
snapshot" below) — this unit does not change any existing shape, only freezes
what already exists.

## HTTP endpoints

Auth guards (`orchestrator/host/auth.py`): **none** (open), **WebhookAuth**
(`X-Maestro-Secret` header, gated by `MAESTRO_WEBHOOK_SECRET`), **OperatorAuth**
(`Authorization: Bearer <token>`, gated by `MAESTRO_API_TOKEN`). Both guards are
default-open (warn-once) when their env var is unset.

| Method | Path | Auth guard | Purpose |
|---|---|---|---|
| GET  | `/health` | none | liveness + loaded-agent count + `schema` (the DB's applied migration version, from the startup guard — `ok` is false on a schema mismatch) |
| GET  | `/costs` | none | per-Module LLM spend + fleet total, summed from event `payload->'llm'` (`?since=<ISO-8601>` windows recent spend) — U-24 |
| GET  | `/metrics` | none | Prometheus text-format scrape (HTTP request counter + failure-queue depth / events / LLM cost gauges) — U-24 |
| POST | `/module/failure` | WebhookAuth | Watch push webhook — engine error handler posts here; enqueues to the failure queue |
| GET  | `/dlq` | OperatorAuth | list dead-lettered failure-queue rows |
| POST | `/dlq/{failure_id}/replay` | OperatorAuth | reset a dead/failed row to pending for re-drain (409 for any other status) |
| GET  | `/runnables` | OperatorAuth | list discoverable runnables in an engine workspace (`?engine=`, `?workspace=`) — onboarding discovery (U-13a) |
| GET  | `/modules` | none | list Modules + derived status (green/yellow/red/offline), how many proposals are pending and the newest one's id; `?archived=true` returns the archived Modules instead of the active ones |
| POST | `/modules` | OperatorAuth | create a Module (engine, `engine_workspace`, runnable ref, composer auto-assign, zone) — validates the ref against live discovery (422 on miss), registers the agent live via the reload path |
| GET  | `/modules/{module_id}` | none | Module detail + recent events + recent proposals |
| PATCH | `/modules/{module_id}` | OperatorAuth | partial config update (composer/compute/zone/secret/`engine_workspace`) + registry reload |
| POST | `/modules/{module_id}/archive` | OperatorAuth | soft-archive a Module — drops it off the board and reloads the registry so its agent goes dormant (no watching/cost); history preserved, reversible; idempotent (404 if unknown) |
| POST | `/modules/{module_id}/unarchive` | OperatorAuth | restore an archived Module — back on the board, agent reloads live; idempotent (404 if unknown) |
| GET  | `/modules/{module_id}/events` | none | timeline (`?kind=`, `?limit=`) |
| GET  | `/modules/{module_id}/proposals` | none | proposals (`?status=`, `?limit=`) |
| GET  | `/modules/{module_id}/memory` | none | per-Module memory panel (U-14) — no `?query=` lists recent items; with `?query=` semantic search (FTS fallback when the embedder is down); never bumps recall stats |
| GET  | `/proposals/{proposal_id}` | none | single proposal (includes full `new_content`) |
| POST | `/proposals/{proposal_id}/approve` | OperatorAuth | **the gate** — approve → Apply (`agent.apply(artifact, approved=True)`) |
| POST | `/proposals/{proposal_id}/reject` | OperatorAuth | reject — marks rejected, writes nothing to the engine |
| POST | `/proposals/{proposal_id}/reopen` | OperatorAuth | undo-reject (U-15) — rejected→pending only (409 otherwise); writes nothing to the engine (a revived stale proposal still conflicts at the apply gate's `base_version` anchor) |
| POST | `/proposals/{proposal_id}/rollback` | OperatorAuth | one-action rollback of an applied proposal (`?force=`; `force=true` also requires `?confirm=<proposal_id>` — 400 otherwise) |
| POST | `/modules/{module_id}/converse` | OperatorAuth | natural-language entry `{message, allow_invoke}` — invokes LLM compute. With `allow_invoke` the runnable is run once first, with the JSON object in the message as its arguments; `invoked` is that run, `not_invoked` says why it did not start |
| GET  | `/global-context` | none | the operator-authored fleet-wide context blob + its `max_chars` cap (U-20b). **World-readable** like the other cockpit reads — never author secrets into it (secrets are handle-referenced, DESIGN §8) |
| PUT  | `/global-context` | OperatorAuth | replace the global context (whole-blob `{content}`; 422 past `max_chars`) — injected nonce-fenced into every agent's diagnose/propose/converse prompt |
| POST | `/admin/reload` | OperatorAuth | rebuild the registry (Module added/removed) |
| WS   | `/ws` | none | live event stream (see below) — not part of the OpenAPI schema |

`/ws` is a WebSocket route; FastAPI's generated OpenAPI schema does not include
WebSocket endpoints, so it is listed here but not in `openapi.json`.

## WebSocket events (`/ws`)

On connect the server immediately sends `hello`; the frontend then re-fetches
REST state and receives live deltas. Every event is a JSON envelope
`{"type": "<name>", "data": <shape>}`. The set of names below is the single
source of truth `orchestrator/host/events.py`'s `EVENT_TYPES` frozenset
enumerates, and must equal the `MaestroEvent` discriminated union in
`frontend/src/lib/types.ts`.

Emitted from `app.py`'s `/ws` handler directly (`hello`), `app.py` via
`deps.hub.broadcast(...)` (`failure_replayed`, `proposal_applied`,
`proposal_rejected`, `proposal_reopened`, `proposal_rolled_back`,
`registry_reloaded`), and `drainer.py` via `self._hub.broadcast(...)`
(`failure_handled`, `failure_dead_lettered`).

| `type` | `data` shape | Emitted when |
|---|---|---|
| `hello` | `{ agents: number }` | a client connects to `/ws` |
| `failure_handled` | `HandleFailureResult` (`serialize.handle_failure_out`) | the Drainer finishes Watch→Diagnose→Propose for a claimed failure |
| `failure_dead_lettered` | `FailureRow` (`serialize.failure_row`) | the Drainer exhausts retries and marks a row dead |
| `failure_replayed` | `{ id: number }` | `POST /dlq/{id}/replay` resets a row to pending |
| `proposal_applied` | `ApplyOutcome` (`serialize.apply_outcome_out`) | `POST /proposals/{id}/approve` completes (any terminal `ApplyOutcome.status`, not only `applied`) |
| `proposal_rejected` | `{ proposal_id: number }` | `POST /proposals/{id}/reject` succeeds |
| `proposal_reopened` | `{ proposal_id: number }` | `POST /proposals/{id}/reopen` succeeds (rejected→pending, U-15) |
| `proposal_rolled_back` | `ApplyOutcome` (`serialize.apply_outcome_out`) | `POST /proposals/{id}/rollback` performs an actual rollback (not emitted for a `no_op` outcome) |
| `registry_reloaded` | `{ agents: number }` | `POST /admin/reload` succeeds |

`HandleFailureResult`, `FailureRow`, and `ApplyOutcome` field shapes are defined
in `orchestrator/host/serialize.py` and mirrored in
`frontend/src/lib/types.ts`.

## Regenerating the snapshot

```
python3 - <<'EOF'
import sys, json, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "orchestrator/tests")
import conftest  # stubs agents.llm so the import is side-effect-free
from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EventHub

class FakeRegistry:
    def __len__(self): return 0
    def get_by_module_id(self, mid): return None
    def get_by_runnable(self, e, r, workspace=None): return None
    def get_by_name(self, n): return None
    def load(self): return 0
    def reload(self): return 0

deps = HostDeps(db=object(), registry=FakeRegistry(), hub=EventHub())
schema = create_app(deps).openapi()
pathlib.Path("orchestrator/host/openapi.json").write_text(
    json.dumps(schema, indent=2, sort_keys=True) + "\n"
)
EOF
```

After regenerating, re-check this table against the routes/events in the code
and update both if anything changed.
