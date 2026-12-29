"""The consolidated Maestro host — FastAPI app + the §7 API contract.

This is the single runner that replaces both legacy entrypoints
(`orchestrator/main.py` + `agents/runner.py`). It:

  * loads one `ModuleAgent` per Module into an `AgentRegistry` on startup;
  * receives failures via the push webhook `POST /module/failure` (primary) and
    the always-on poll backstop, routing BOTH through the same dynamic router;
  * exposes the read + approval HTTP/WS contract the frontend consumes (§7);
  * enforces the governance gate at the approval boundary — the ONLY way a write
    reaches an engine is an explicit approve or rollback, and both hand off to
    `core.apply.ApplyLifecycle` (the single owner of both write verbs: it
    loads, reconstructs, gates, writes and records; the routes map its outcome
    to HTTP and broadcast, and hold no part of the lifecycle themselves).

Dependency injection: `create_app(deps)` takes a `HostDeps` bundle (db, registry,
poller, hub). Tests build the app with fakes; `main.py` builds it with the real
adapters/db/compute. No module-level global construction.

Sync-DB-in-async decision: `maestro.db` is sync psycopg2. Every db call from a
route handler is wrapped in `asyncio.to_thread(...)` so a blocking query never
stalls the event loop. The agent verbs (`handle_failure`, `apply`, `rollback`)
are async and already call sync db helpers internally — those run inside the
agent's own awaited coroutine; for the MVP we accept that the LLM/engine I/O
dominates and the brief sync-db calls inside a verb are an acceptable tradeoff
(documented). Route-level db reads, which are pure-db and frequent, are the ones
we explicitly offload.

Authentication posture (Step 3.5 hardening)
--------------------------------------------
Two env-var-controlled shared-secret guards protect externally-reachable write
endpoints (see orchestrator/host/auth.py for the full policy):

  MAESTRO_WEBHOOK_SECRET  — protects POST /module/failure.
    Windmill's error handler sends this in X-Maestro-Secret.

  MAESTRO_API_TOKEN       — protects GET/POST /dlq* and POST /admin/reload.
    Sent as Authorization: Bearer <token>.

DEFAULT-OPEN: if the env var is unset, the route is open and a one-time
WARNING is logged.  Production MUST set both vars.  The test suite relies on
this default-open posture and needs no changes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from maestro import schema_guard  # noqa: E402
from maestro.db.failure_queue import NotReplayable  # noqa: E402
from orchestrator.agents.prompts import GLOBAL_CONTEXT_MAX_CHARS  # noqa: E402
from orchestrator.core import apply as apply_lifecycle  # noqa: E402

from . import metrics as metrics_mod  # noqa: E402
from . import normalize, serialize  # noqa: E402
from .adapters import UnknownEngine  # noqa: E402
from .auth import OperatorAuth, WebhookAuth  # noqa: E402
from .drainer import Drainer  # noqa: E402
from .events import EventHub  # noqa: E402
from .poller import Poller, _bound_event, raw_payload_for, resolve_module_id  # noqa: E402
from .registry import AgentRegistry  # noqa: E402

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Request size limit on POST /module/failure (FIX B)
# --------------------------------------------------------------------------- #
# 256 KB is well above any legitimate Windmill error-handler body; rejects
# bodies early before JSON parse so a huge payload never reaches the handler.
_MAX_WEBHOOK_BODY_BYTES: int = 256 * 1024

# --------------------------------------------------------------------------- #
# Schema-version freshness on /health (#145)
# --------------------------------------------------------------------------- #
# How long a schema read stays good before /health re-reads it. Long enough
# that a 10s container healthcheck doesn't open a connection per probe; short
# enough that an operator watching the settings drawer sees drift appear.
_SCHEMA_REFRESH_S: float = 30.0


# --------------------------------------------------------------------------- #
# Dependency bundle (injected — no module-level globals)
# --------------------------------------------------------------------------- #
@dataclass
class HostDeps:
    """Everything the app needs, injected so the app is testable with fakes."""

    db: Any                       # maestro.db module (or a fake)
    registry: AgentRegistry
    hub: EventHub
    poller: Poller | None = None  # None in tests that don't exercise polling
    drainer: Drainer | None = None  # None in tests that don't exercise draining
    # The maestro.db.failure_queue helpers (enqueue_failure, list_dead,
    # replay_failure, ...). Injected separately because maestro.db.__init__ does
    # not re-export them; defaults to the real module so main.py needn't wire it.
    fq: Any = None
    # Override the db-offload strategy in tests (default: real to_thread).
    run_db: Callable[..., Awaitable[Any]] | None = None
    # The AdapterFactory (or a fake). Needed by the control plane (U-13a) to
    # build a discovery adapter for an arbitrary engine+workspace that has no
    # Module row yet (GET /runnables, POST /modules validation). None disables
    # discovery/creation with a clean 503 instead of a crash.
    adapter_factory: Any = None
    # Text -> vector embedder for the memory read surface (U-14). None = lazy
    # default (the memory system's nomic-embed-text via Ollama); injected so
    # tests exercise the endpoint without a live embedding backend.
    memory_embed: Callable[[str, str], list[float]] | None = None
    # Startup schema-version guard (#145): a zero-arg callable returning a
    # SchemaState, run once at lifespan startup. Raising SchemaMismatch aborts
    # startup. None (the test default) skips the check — /health then reports
    # "unchecked".
    schema_check: Callable[[], schema_guard.SchemaState] | None = None
    # The read-only twin of `schema_check`, used to refresh /health on a TTL.
    # Separate because it must never raise the startup refusal: drift that
    # appears while the host runs is something to REPORT, not to die on.
    schema_status: Callable[[], schema_guard.SchemaState] | None = None


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class ConverseBody(BaseModel):
    message: str
    allow_invoke: bool = False


class CreateModuleBody(BaseModel):
    """POST /modules — onboard a Module (U-13a).

    `engine_workspace=None` means "use the host's global env default";
    `apply_zone` is validated here so a bad zone is a 422, not a DB enum error.
    """

    runnable_ref: str
    engine: str = "windmill"
    engine_workspace: str | None = None
    name: str | None = None           # default: derived from runnable_ref
    composer_name: str | None = None  # default: auto-assigned (pool → "Composer #N")
    compute_config: dict | None = None
    apply_zone: Literal["green", "yellow", "red"] = "yellow"
    secret_handle: str | None = None


class PatchModuleBody(BaseModel):
    """PATCH /modules/{id} — partial config update (U-13a; used by U-14/U-15/U-19).

    Only fields the caller SENDS are updated (exclude_unset), so an explicit
    `"engine_workspace": null` clears the override back to the env default,
    while omitting it leaves the current value untouched.
    """

    composer_name: str | None = None
    compute_config: dict | None = None
    apply_zone: Literal["green", "yellow", "red"] | None = None
    secret_handle: str | None = None
    engine_workspace: str | None = None


class GlobalContextBody(BaseModel):
    """PUT /global-context — the whole authored blob, length-capped (U-20b).

    The cap constant lives with the renderer that motivates it
    (prompts.GLOBAL_CONTEXT_MAX_CHARS: qwen num_ctx + per-call cost);
    pydantic turns an oversized blob into a 422 before it can reach the db.
    """

    content: str = Field(max_length=GLOBAL_CONTEXT_MAX_CHARS)


# Auto-assign pool for composer names (POST /modules with no composer_name).
# Once the pool is exhausted (or every name is taken) we fall back gracefully
# to "Composer #N". Purely cosmetic — uniqueness is best-effort, not enforced.
_COMPOSER_POOL: tuple[str, ...] = (
    "Bach", "Mahler", "Chopin", "Liszt", "Brahms", "Holst",
    "Verdi", "Ravel", "Elgar", "Haydn", "Sibelius", "Dvorak",
)


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
def create_app(deps: HostDeps) -> FastAPI:
    # Default the failure-queue helper module to the real one if not injected.
    # (maestro.db.__init__ does not re-export it, so it is a separate handle.)
    if deps.fq is None:
        from maestro.db import failure_queue as _fq
        deps.fq = _fq

    # Auth guard singletons — one instance per app so the warn-once flag is
    # process-scoped. Created eagerly at app-build time (not per-request).
    _webhook_auth = WebhookAuth()
    _operator_auth = OperatorAuth()

    async def _db(fn, *args, **kwargs):
        """Run a sync maestro.db helper off the event loop (or via injected stub)."""
        if deps.run_db is not None:
            return await deps.run_db(fn, *args, **kwargs)
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    # The apply lifecycle (#136) — the single owner of "proposal id + approval
    # -> outcome". Built once per app over the same db offload the routes use.
    _apply_lifecycle = apply_lifecycle.ApplyLifecycle(
        db=deps.db, registry=deps.registry, run_db=_db,
    )

    # Monotonic timestamp of the last schema read; see _schema_state().
    _schema_read_at = [0.0]

    async def _schema_state():
        """The DB's schema state for /health, re-read on a short TTL (#145).

        A boot-time snapshot would miss the very drift this guards against: a
        process that keeps running while ANOTHER stack migrates the database
        under it (the stale-uvicorn half of the incident) only becomes wrong
        after startup. The TTL keeps the container healthcheck from opening a
        connection per probe. A failed read keeps the last known state — a DB
        blip must not rewrite the schema verdict.
        """
        if deps.schema_status is None:
            return app.state.schema_state
        if time.monotonic() - _schema_read_at[0] < _SCHEMA_REFRESH_S:
            return app.state.schema_state
        _schema_read_at[0] = time.monotonic()
        try:
            app.state.schema_state = await _db(deps.schema_status)
        except Exception:  # noqa: BLE001 — /health must answer even if this read dies
            log.warning("[schema] refresh failed — keeping the last known state")
        return app.state.schema_state

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Schema guard FIRST (#145). Loading agents queries the very tables a
        # missing migration would have added, so a mismatch must be named here
        # rather than surfacing later as a confusing psycopg2 error on a route.
        # In strict mode this raises SchemaMismatch, which aborts startup —
        # deliberately: the host never comes up half-working with a green
        # /health. Runs off-thread (sync psycopg2, like every other db call).
        if deps.schema_check is not None:
            app.state.schema_state = await asyncio.to_thread(deps.schema_check)
            _schema_read_at[0] = time.monotonic()  # the TTL starts here
        # Loader runs sync db off-thread so startup doesn't block the loop.
        await asyncio.to_thread(deps.registry.load)
        if deps.poller is not None:
            deps.poller.start()
        if deps.drainer is not None:
            deps.drainer.start()
        yield
        # Shutdown — best-effort + idempotent. Stop the DRAINER first so any
        # in-flight handling finishes/cancels cleanly before its dependencies
        # (registry/adapters) go away; then the poll loop; then close shared
        # engine clients (httpx pools the AdapterFactory owns).
        if deps.drainer is not None:
            try:
                await deps.drainer.stop()
            except Exception as e:  # noqa: BLE001 — shutdown best-effort, never raise
                log.warning("[host] drainer stop failed on shutdown: %s", type(e).__name__)
        if deps.poller is not None:
            await deps.poller.stop()
        registry_aclose = getattr(deps.registry, "aclose", None)
        if registry_aclose is not None:
            try:
                await registry_aclose()
            except Exception as e:  # noqa: BLE001 — shutdown best-effort, never raise
                log.warning("[host] registry aclose failed on shutdown: %s", type(e).__name__)

    app = FastAPI(title="Maestro Host", lifespan=lifespan)
    app.state.deps = deps
    # Pre-startup value, so /health is answerable even if the guard never ran
    # (no schema_check wired, or an ASGI harness that skips lifespan).
    app.state.schema_state = schema_guard.UNCHECKED

    # ===================================================================== #
    # CORS — the browser console (a different origin, e.g. :3000) must be able
    # to reach this host (:8002). curl/tests ignore CORS, so this gap only bites
    # a real browser: without it every cross-origin fetch reports a NetworkError.
    #
    # Ordering matters for the ERROR case. Starlette's ServerErrorMiddleware sits
    # OUTSIDE all user middleware, so an unhandled exception's 500 is generated
    # beyond CORSMiddleware's reach and carries no `Access-Control-Allow-Origin`
    # header — the browser then reports that 500 as a NetworkError instead of the
    # real status. To fix it we nest a catch-all middleware INSIDE CORS: it turns
    # any unhandled exception into a 500 JSONResponse that travels back out THROUGH
    # CORSMiddleware, so even error responses get the CORS header.
    #
    # add order: the catch-all is added first (=> inner), CORS added last
    # (=> outermost user middleware, wrapping the catch-all).
    @app.middleware("http")
    async def _cors_safe_errors(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception:  # noqa: BLE001 — deliberately catch-all: convert to a
            # CORS-decorated 500 rather than letting ServerErrorMiddleware emit a
            # header-less one. HTTPException + registered handlers already ran
            # (ExceptionMiddleware is inner), so this only sees genuine crashes.
            log.exception("[host] unhandled exception -> 500 (CORS-safe)")
            return JSONResponse({"detail": "internal server error"}, status_code=500)

    # HTTP request counter (U-24). Added AFTER the CORS-safe wrapper so it is the
    # outer of the two: it observes even the converted 500, and never itself
    # fails a request (the .inc() is guarded). Labels are bounded to method +
    # status to keep cardinality flat.
    @app.middleware("http")
    async def _metrics_requests(request: Request, call_next):
        response = await call_next(request)
        try:
            metrics_mod.HTTP_REQUESTS.labels(
                method=request.method, status=str(response.status_code)
            ).inc()
        except Exception:  # noqa: BLE001 — metrics must never break a response
            log.debug("[host] request metric increment failed", exc_info=True)
        return response

    _cors_origins = [
        o.strip()
        for o in os.environ.get("MAESTRO_CORS_ORIGINS", "http://localhost:3000").split(",")
        if o.strip()
    ]
    if not _cors_origins:
        # Fail-closed (every browser origin denied), but say so — an empty/blank
        # MAESTRO_CORS_ORIGINS silently disabling the console is confusing to
        # debug otherwise. Mirrors the auth guards' warn-on-misconfig posture.
        log.warning(
            "[host] MAESTRO_CORS_ORIGINS is empty — CORS disabled; the browser "
            "console cannot reach the host until it is set."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ===================================================================== #
    # Health
    # ===================================================================== #
    @app.get("/health")
    async def health():
        """Liveness, loaded-agent count, and the database's schema version.

        `ok` is false whenever the schema guard finds the database out of step
        with this build — a mismatch must not hide behind a green light.
        `schema.status` names which kind: ok / behind / ahead / drift /
        unavailable / unchecked. The version is re-read on a short TTL, not
        only at startup, so drift that appears later still shows up here.
        """
        state = await _schema_state()
        return {
            "ok": state.ok,
            "agents": len(deps.registry),
            "schema": serialize.schema_state(state),
        }

    # ===================================================================== #
    # COST (U-24) — per-Module LLM spend + fleet total (open read, like §7)
    # ===================================================================== #
    @app.get("/costs")
    async def costs(since: str | None = None):
        """Per-Module + fleet-total LLM spend, summed from event payloads.

        Every ComputeProvider.complete() call is recorded on an event under
        payload['llm']; this SUMs those JSONB fields per Module (and totals the
        fleet). `?since=<ISO-8601>` optionally windows to recent spend. Open
        read surface, matching /modules and /costs' sibling cockpit reads.
        """
        return await _db(deps.db.cost_summary, since)

    # ===================================================================== #
    # METRICS (U-24) — Prometheus scrape endpoint
    # ===================================================================== #
    async def _populate_scrape_gauges() -> None:
        """Fill the scrape-time gauges from the DB. Each source is independently
        guarded: a DB fault leaves that gauge's last values untouched (never a
        500, never a half-populated series set)."""
        # Failure-queue depth by status (drainer/queue health).
        try:
            depth = await _db(deps.fq.queue_depth)
            metrics_mod.QUEUE_DEPTH.clear()
            for status in metrics_mod.QUEUE_STATUSES:
                metrics_mod.QUEUE_DEPTH.labels(status=status).set(depth.get(status, 0))
        except Exception:  # noqa: BLE001 — resilient to DB-down
            log.warning("[metrics] queue_depth unavailable — keeping last values")

        # Events appended, by kind.
        try:
            by_kind = await _db(deps.db.events_count_by_kind)
            metrics_mod.EVENTS_TOTAL.clear()
            for kind, n in by_kind.items():
                metrics_mod.EVENTS_TOTAL.labels(kind=kind).set(n)
        except Exception:  # noqa: BLE001 — resilient to DB-down
            log.warning("[metrics] events_count_by_kind unavailable — keeping last values")

        # LLM cost + tokens, by module and model.
        try:
            rows = await _db(deps.db.llm_cost_by_model)
            metrics_mod.LLM_COST.clear()
            metrics_mod.LLM_TOKENS.clear()
            for r in rows:
                module, model = r["module"], r["model"]
                metrics_mod.LLM_COST.labels(module=module, model=model).set(r["cost_usd"])
                metrics_mod.LLM_TOKENS.labels(
                    module=module, model=model, direction="input"
                ).set(r["input_tokens"])
                metrics_mod.LLM_TOKENS.labels(
                    module=module, model=model, direction="output"
                ).set(r["output_tokens"])
        except Exception:  # noqa: BLE001 — resilient to DB-down
            log.warning("[metrics] llm_cost_by_model unavailable — keeping last values")

    @app.get("/metrics")
    async def metrics():
        """Prometheus text-format scrape. Always 200 (never 500 on a DB fault)."""
        await _populate_scrape_gauges()
        return Response(
            content=metrics_mod.render(), media_type=metrics_mod.CONTENT_TYPE_LATEST
        )

    # ===================================================================== #
    # WATCH — push path (PRIMARY). Windmill's error handler POSTs here.
    # ===================================================================== #
    @app.post("/module/failure", status_code=202)
    async def module_failure(
        request: Request,
        _auth: None = Depends(_webhook_auth),  # FIX C: webhook secret guard
    ):
        """Inbound failure webhook (DESIGN.md §4.1 push-primary, Step 3.5 durable).

        Accepts Windmill's error-handler body, normalises it to a FailureEvent,
        resolves the owning Module's id BEST-EFFORT (so the drainer can serialize
        per Module), and ENQUEUES it to maestro.failure_queue. Returns 202
        immediately — handling (Watch->Diagnose->Propose) happens off this path
        in the Drainer pool, and its outcome is delivered live via the WS
        `failure_handled` delta (this webhook no longer carries the diagnosis).

        Unrouted failures are still stored (module_id=None). A duplicate
        (engine, job_id) is durably present already, so it is still a 2xx.

        Security: protected by MAESTRO_WEBHOOK_SECRET (X-Maestro-Secret header).
        module_id from the body is an untrusted hint — it is validated against the
        live registry before being stored (FIX D). job_id and runnable_ref are
        truncated to 512 chars; error text is capped at 8 KB; the request body is
        rejected if it exceeds 256 KB (FIX B).
        """
        # FIX B: body size guard — reject before JSON parse to avoid parsing a huge blob.
        content_length = request.headers.get("content-length")
        if content_length is not None and int(content_length) > _MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"request body exceeds {_MAX_WEBHOOK_BODY_BYTES // 1024} KB limit",
            )
        # Read with a hard cap even if Content-Length is absent.
        body = await request.body()
        if len(body) > _MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"request body exceeds {_MAX_WEBHOOK_BODY_BYTES // 1024} KB limit",
            )
        import json as _json
        try:
            payload = _json.loads(body)
        except _json.JSONDecodeError as e:
            raise HTTPException(status_code=422, detail=f"invalid JSON: {e}") from e

        try:
            norm = normalize.from_webhook(payload)
        except normalize.MalformedFailure as e:
            raise HTTPException(status_code=422, detail=str(e)) from e

        # FIX B: clamp event fields before storage.
        norm = normalize.NormalizedFailure(
            event=_bound_event(norm.event),
            engine=norm.engine,
            module_id=norm.module_id,
        )

        # FIX D: validate webhook-supplied module_id against the live registry.
        # The body is untrusted input gated by the webhook secret; even so we
        # never store an attacker-chosen id that doesn't correspond to a real
        # loaded agent. Fall back to runnable-based resolution on mismatch.
        if norm.module_id is not None:
            if deps.registry.get_by_module_id(norm.module_id) is not None:
                module_id = norm.module_id
            else:
                log.info(
                    "[watch] webhook module_id=%s not in registry — falling back to runnable lookup",
                    norm.module_id,
                )
                module_id = resolve_module_id(
                    deps.registry, norm.event, engine=norm.engine
                )
        else:
            module_id = resolve_module_id(
                deps.registry, norm.event, engine=norm.engine
            )

        row = await _db(
            deps.fq.enqueue_failure,
            engine=norm.engine,
            module_id=module_id,
            runnable_ref=norm.event.runnable_ref,
            job_id=norm.event.job_id,
            raw_payload=raw_payload_for(norm.event, original=payload),
            occurred_at=norm.event.occurred_at,  # FIX E: populate occurred_at column
        )
        if row is None:
            # ON CONFLICT DO NOTHING — already durably queued. Still a 2xx.
            return {"queued": False, "duplicate": True, "job_id": norm.event.job_id}
        return {"queued": True, "job_id": norm.event.job_id, "id": row.get("id")}

    # ===================================================================== #
    # DEAD-LETTER QUEUE (Step 3.5) — operator surface for exhausted failures
    # ===================================================================== #
    @app.get("/dlq")
    async def list_dlq(
        limit: int = 100,
        _auth: None = Depends(_operator_auth),  # FIX C
    ):
        rows = await _db(deps.fq.list_dead, limit)
        return [serialize.failure_row(r) for r in rows]

    @app.post("/dlq/{failure_id}/replay")
    async def replay_dlq(
        failure_id: int,
        _auth: None = Depends(_operator_auth),  # FIX C
    ):
        """Reset a dead (or failed) row to pending so the drainer re-picks it."""
        try:
            row = await _db(deps.fq.replay_failure, failure_id)
        except NotReplayable as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        if row is None:
            raise HTTPException(status_code=404, detail="failure not found")
        deps.hub.broadcast({"type": "failure_replayed", "data": {"id": failure_id}})
        return serialize.failure_row(row)

    # ===================================================================== #
    # READ SURFACE (§7) — Modules, events, proposals
    # ===================================================================== #
    @app.get("/modules")
    async def list_modules(archived: bool = False):
        """Active Modules (default) or, with ?archived=true, the archived ones.

        Archived Modules never carry a live agent (the registry excludes them),
        so their agent_loaded is always False and status derives as offline.
        """
        def _fleet() -> list[tuple[dict, bool, bool]]:
            # One unit of work for the whole board: the listing and every row's
            # pending-proposal probe share a connection and a snapshot, rather
            # than a connection for the list plus one more per Module.
            board = []
            with deps.db.transaction() as s:
                rows = (
                    deps.db.list_archived_modules(session=s)
                    if archived
                    else deps.db.list_modules(session=s)
                )
                for row in rows:
                    loaded = deps.registry.get_by_module_id(row["id"]) is not None
                    # Only probe when the row alone does not already decide.
                    has_pending = _row_decided_status(row, loaded) is None and bool(
                        deps.db.list_proposals(row["id"], "pending", 1, session=s)
                    )
                    board.append((row, loaded, has_pending))
            return board

        return [
            serialize.module_summary(
                row,
                agent_loaded=loaded,
                status=_derive_status(row, loaded, has_pending),
            )
            for row, loaded, has_pending in await _db(_fleet)
        ]

    @app.get("/modules/{module_id}")
    async def get_module(module_id: int):
        row = await _db(deps.db.get_module, module_id)
        if row is None:
            raise HTTPException(status_code=404, detail="module not found")
        agent = deps.registry.get_by_module_id(module_id)
        status = await _module_status(row, agent is not None)
        summary = serialize.module_summary(row, agent_loaded=agent is not None, status=status)
        events = await _db(deps.db.list_events, module_id, None, 10)
        proposals = await _db(deps.db.list_proposals, module_id, None, 10)
        summary["recent_events"] = [serialize.event_row(e) for e in events]
        summary["recent_proposals"] = [
            serialize.proposal_row(p, module_apply_zone=row.get("apply_zone"))
            for p in proposals
        ]
        return summary

    @app.get("/modules/{module_id}/events")
    async def list_module_events(module_id: int, kind: str | None = None, limit: int = 50):
        rows = await _db(deps.db.list_events, module_id, kind, limit)
        return [serialize.event_row(r) for r in rows]

    @app.get("/modules/{module_id}/proposals")
    async def list_module_proposals(module_id: int, status: str | None = None, limit: int = 20):
        rows = await _db(deps.db.list_proposals, module_id, status, limit)
        # One module fetch for the whole page — every row shares the ceiling.
        module = await _db(deps.db.get_module, module_id)
        zone = module.get("apply_zone") if module else None
        return [serialize.proposal_row(r, module_apply_zone=zone) for r in rows]

    @app.get("/modules/{module_id}/memory")
    async def list_module_memory(module_id: int, query: str | None = None, limit: int = 20):
        """Per-Module memory read surface (U-14).

        No `query` -> the most recent items; with `query` -> semantic search
        (degrading to full-text search when the embedding backend is down, so
        the panel still works with Ollama offline). Isolation lives in the db
        helpers: every one is scoped `WHERE module_id = %s`, so this can never
        surface another Module's memory. Read-only by design — it does NOT
        bump recall stats; an operator browsing the panel must not distort the
        agent's own recall signal (`memory_touch_recall` stays agent-only).
        """
        limit = max(1, min(limit, 100))
        q = (query or "").strip()
        if not q:
            rows = await _db(deps.db.memory_recent, module_id=module_id, limit=limit)
            return [serialize.memory_row(r) for r in rows]
        if len(q) > 2000:
            # This is the one open read that does real compute (an embedding
            # call per request) — bound the input so it can't be driven with
            # arbitrarily large payloads.
            raise HTTPException(status_code=422, detail="query too long (max 2000 chars)")
        embed = deps.memory_embed
        if embed is None:
            from orchestrator.agents.module_agent import _default_embed as embed
        try:
            vec = await asyncio.to_thread(embed, q, "query")
        except Exception as exc:  # noqa: BLE001 — embedder down ≠ endpoint down
            # Scoped to the embed call ONLY: a memory_search/db fault must
            # surface as an error, not silently degrade to FTS under a log
            # line blaming the embedder. §4.3: type name only — embedding
            # errors can wrap backend URLs.
            log.info(
                "[host] memory embed unavailable (%s) — falling back to FTS",
                type(exc).__name__,
            )
            rows = await _db(deps.db.memory_fts, module_id=module_id, query=q, k=limit)
        else:
            rows = await _db(deps.db.memory_search, module_id=module_id, embedding=vec, k=limit)
        return [serialize.memory_row(r) for r in rows]

    @app.get("/proposals/{proposal_id}")
    async def get_proposal(proposal_id: int):
        row = await _db(deps.db.get_proposal, proposal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="proposal not found")
        module = await _db(deps.db.get_module, row["module_id"])
        out = serialize.proposal_row(
            row, module_apply_zone=module.get("apply_zone") if module else None,
        )
        out["new_content"] = row.get("new_content")  # full source on single-get only
        return out

    # ===================================================================== #
    # APPROVAL ROUND-TRIP (§7) — THE GATE at the boundary
    # ===================================================================== #
    @app.post("/proposals/{proposal_id}/approve")
    async def approve_proposal(
        proposal_id: int,
        _auth: None = Depends(_operator_auth),  # engine-write endpoint — operator-gated
    ):
        """Approve a proposal -> Apply it. THE GATE (DESIGN.md §5).

        This is the ONLY host path that may trigger an engine write, and it does
        so by passing `approved=True` into the apply lifecycle. Nothing else in
        the host applies with approval. Yellow is never auto-applied; only an
        explicit human approve routes here.

        The route holds no part of the lifecycle: `ApplyLifecycle.apply` owns
        the whole round-trip (load, reconstruct, gate, write, record), so there
        is no status to stamp here and nothing to reconcile afterwards. What is
        left is transport — map the result to HTTP and broadcast it.
        """
        try:
            outcome = await _apply_lifecycle.apply(proposal_id, approved=True)
        except apply_lifecycle.ProposalNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except apply_lifecycle.ApplyRefused as e:
            # Already decided, or no live agent — the Apply never ran.
            raise HTTPException(status_code=409, detail=str(e)) from e

        out = serialize.apply_outcome_out(outcome)
        deps.hub.broadcast({"type": "proposal_applied", "data": out})
        # Reflect the real outcome to the caller (HTTP 200 with the true status;
        # the body's `status` field distinguishes applied vs blocked/conflict/failed).
        return out

    @app.post("/proposals/{proposal_id}/reject")
    async def reject_proposal(
        proposal_id: int,
        _auth: None = Depends(_operator_auth),  # operator-gated state transition
    ):
        """Reject a proposal — mark rejected, write NOTHING to the engine.

        Guard: only a still-open proposal can be rejected. Rejecting one that is
        already applied/rejected/etc. is an invalid transition -> 409 (not a
        silent no-op, not a 500).
        """
        row = await _db(deps.db.get_proposal, proposal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="proposal not found")
        current = row.get("status")
        if current not in ("pending", "approved"):
            raise HTTPException(
                status_code=409,
                detail=f"proposal is {current} — only pending/approved can be rejected",
            )
        await _db(deps.db.update_proposal_status, proposal_id, "rejected")
        deps.hub.broadcast({"type": "proposal_rejected", "data": {"proposal_id": proposal_id}})
        return {"proposal_id": proposal_id, "status": "rejected"}

    @app.post("/proposals/{proposal_id}/reopen")
    async def reopen_proposal(
        proposal_id: int,
        _auth: None = Depends(_operator_auth),  # operator-gated state transition
    ):
        """Reopen a REJECTED proposal back to pending (U-15 undo-reject).

        Design principle: nothing an agent proposes is ever destroyed — reject
        parks a proposal in a durable ledger, and this walks it back. Only the
        rejected->pending transition is valid; anything else is a 409. Writes
        NOTHING to the engine — a revived stale proposal still has to clear
        the Apply gate, whose `base_version` anchor makes the engine refuse a
        drifted write, so reopening can never smuggle in a stale write.
        """
        row = await _db(deps.db.get_proposal, proposal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="proposal not found")
        current = row.get("status")
        if current != "rejected":
            raise HTTPException(
                status_code=409,
                detail=f"proposal is {current} — only a rejected proposal can be reopened",
            )
        await _db(deps.db.update_proposal_status, proposal_id, "pending")
        deps.hub.broadcast({"type": "proposal_reopened", "data": {"proposal_id": proposal_id}})
        return {"proposal_id": proposal_id, "status": "pending"}

    @app.post("/proposals/{proposal_id}/rollback")
    async def rollback_proposal(
        proposal_id: int,
        force: bool = False,
        confirm: int | None = None,
        _auth: None = Depends(_operator_auth),  # engine-write endpoint — operator-gated
    ):
        """One-action rollback of an applied proposal (DESIGN.md §6).

        The reverse of `/approve`, and the same division of labour:
        `ApplyLifecycle.rollback` owns the whole round-trip (load, guard,
        drift-check, restore, record) and this route is transport — it maps
        the refusals to status codes and broadcasts the outcome.

        `force=True` (query-param) overrides the drift-detection conflict
        guard: use when you know a third-party change appeared after our Apply
        and you want to clobber it anyway. A forced rollback still snapshots
        the current live state first so it is itself reversible. The lifecycle
        returns status="conflict" for a detected drift when force is absent;
        callers should inspect the reason and confirm intent before retrying
        with force. `force` is the most destructive primitive in the system:
        it is behind operator auth, and a `forced` audit event is recorded.

        `force=True` additionally requires `confirm=<proposal_id>` — an explicit
        confirmation echo that must match this proposal's id exactly. This adds
        friction against a mis-clicked or scripted `force=true` firing blind: the
        caller must (re-)state which proposal they mean to clobber. `confirm` is
        ignored when `force` is absent/false.
        """
        try:
            outcome = await _apply_lifecycle.rollback(
                proposal_id, force=force, confirm=confirm
            )
        except apply_lifecycle.ProposalNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except apply_lifecycle.RollbackNotConfirmed as e:
            # Malformed intent, not an invalid state — the caller can fix it
            # by re-sending with the echo.
            raise HTTPException(status_code=400, detail=str(e)) from e
        except apply_lifecycle.ApplyRefused as e:
            # Never applied, or no live agent — the rollback never ran.
            raise HTTPException(status_code=409, detail=str(e)) from e

        out = serialize.apply_outcome_out(outcome)
        if outcome.status == "conflict":
            return JSONResponse(status_code=409, content=out)
        # Only broadcast an actual rollback. A "no_op" (live already matched the
        # snapshot) wrote nothing and left status=applied — emitting
        # proposal_rolled_back would mislead WS consumers into showing a revert
        # that never happened.
        if outcome.status != "no_op":
            deps.hub.broadcast({"type": "proposal_rolled_back", "data": out})
        return out

    # ===================================================================== #
    # CONVERSE (§7) — natural-language entry to a Module
    # ===================================================================== #
    @app.post("/modules/{module_id}/converse")
    async def converse(
        module_id: int,
        body: ConverseBody,
        _auth: None = Depends(_operator_auth),  # invokes LLM compute — operator-gated
    ):
        agent = deps.registry.get_by_module_id(module_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="no loaded agent for this Module")
        return await agent.converse(body.message, allow_invoke=body.allow_invoke)

    # ===================================================================== #
    # CONTROL PLANE (U-13a) — runnable discovery + Module creation/config
    # ===================================================================== #
    def _discovery_adapter(engine: str, workspace: str | None):
        """Build a caller-owned adapter for an arbitrary engine+workspace.

        Synthesizes a pseudo-module dict for the factory (`secret_handle=None`
        falls back to the engine's default token env var). Built UNCACHED
        (`cache=False`) because the workspace comes straight from an untrusted
        query param — caching those would grow the factory cache (and its open
        httpx pools) without bound. The caller MUST close it (`_close_adapter`).
        §4.3: on failure, log/return only the exception TYPE — adapter errors
        can embed credentials/URLs.
        """
        if deps.adapter_factory is None:
            raise HTTPException(
                status_code=503,
                detail="module control plane unavailable — no adapter factory wired",
            )
        pseudo = {
            "engine_adapter": engine,
            "engine_workspace": workspace,
            "secret_handle": None,
            "name": f"<discovery:{engine}>",
        }
        try:
            return deps.adapter_factory.for_module(pseudo, cache=False)
        except UnknownEngine:
            raise HTTPException(status_code=422, detail=f"unknown engine {engine!r}") from None
        except Exception as exc:  # noqa: BLE001 — e.g. unresolved token env var
            log.warning("[host] could not build discovery adapter: %s", type(exc).__name__)
            raise HTTPException(
                status_code=502,
                detail=f"could not build adapter for engine {engine!r} ({type(exc).__name__})",
            ) from None

    async def _close_adapter(adapter) -> None:
        """Best-effort close of a caller-owned (uncached) discovery adapter."""
        close = getattr(adapter, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception as exc:  # noqa: BLE001 — cleanup must never mask the response
            log.warning("[host] discovery adapter close failed: %s", type(exc).__name__)

    async def _engine_runnables(adapter, engine: str) -> list:
        """List live runnables, mapping ANY engine/parse failure to a clean 502.

        Deliberately catch-all (not just httpx errors): a proxy or gateway can
        hand back non-JSON, whose JSONDecodeError embeds the response body —
        propagating that to the catch-all 500 path would log engine bytes
        (§4.3). Only the exception TYPE is ever surfaced.
        """
        try:
            return await adapter.list_runnables()
        except Exception as exc:  # noqa: BLE001 — see docstring
            log.warning("[host] runnable discovery failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=502,
                detail=f"engine {engine!r} unreachable ({type(exc).__name__})",
            ) from None

    @app.get("/runnables")
    async def list_runnables(
        engine: str = "windmill",
        workspace: str | None = None,
        _auth: None = Depends(_operator_auth),  # engine credential in play — operator-gated
    ):
        """List discoverable runnables in an engine workspace (onboarding, U-13b)."""
        engine = engine.lower()
        adapter = _discovery_adapter(engine, workspace)
        try:
            runnables = await _engine_runnables(adapter, engine)
        finally:
            await _close_adapter(adapter)
        return [serialize.runnable_row(r) for r in runnables]

    @app.post("/modules", status_code=201)
    async def create_module(
        body: CreateModuleBody,
        _auth: None = Depends(_operator_auth),  # creates an agent — operator-gated
    ):
        """Create a Module + register its agent live (no restart).

        The runnable ref is validated against LIVE discovery for the requested
        workspace (covers both scripts and flows) — a ref the engine doesn't
        have is a 422 before anything is inserted.
        """
        engine = body.engine.lower()
        adapter = _discovery_adapter(engine, body.engine_workspace)
        try:
            live_refs = {r.ref for r in await _engine_runnables(adapter, engine)}
        finally:
            await _close_adapter(adapter)
        if body.runnable_ref not in live_refs:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"runnable {body.runnable_ref!r} not found in "
                    f"workspace {body.engine_workspace or '<default>'}"
                ),
            )

        # Module name defaults to the ref's last path segment.
        name = body.name or body.runnable_ref.rsplit("/", 1)[-1]
        if await _db(deps.db.get_module_by_name, name):
            raise HTTPException(
                status_code=409,
                detail=f"module name {name!r} already exists — pass an explicit name",
            )

        # Composer auto-assign: first unused pool name, else "Composer #N".
        composer = body.composer_name
        if not composer:
            # Reserve ARCHIVED personas too — an archived module keeps its
            # composer name, so auto-assign must skip it or unarchiving would
            # produce two live agents with the same name (registry by_name
            # collision). include_archived=True keeps the pool honest.
            rows = await _db(deps.db.list_modules, include_archived=True)
            used = {r.get("composer_name") for r in rows}
            composer = next(
                (c for c in _COMPOSER_POOL if c not in used),
                f"Composer #{len(rows) + 1}",
            )

        row = await _db(
            deps.db.create_module,
            name=name,
            engine_adapter=engine,
            runnable_ref=body.runnable_ref,
            composer_name=composer,
            compute_config=body.compute_config,
            apply_zone=body.apply_zone,
            secret_handle=body.secret_handle,
            engine_workspace=body.engine_workspace,
        )
        # create_module is idempotent on name — if a same-named row landed in
        # the race window since our check, we got THAT row back, not ours.
        if row.get("runnable_ref") != body.runnable_ref or row.get("engine_adapter") != engine:
            raise HTTPException(
                status_code=409,
                detail=f"module name {name!r} already exists — pass an explicit name",
            )

        # Register the agent live via the reload path (same as POST /admin/reload).
        count = await asyncio.to_thread(deps.registry.reload)
        deps.hub.broadcast({"type": "registry_reloaded", "data": {"agents": count}})

        agent = deps.registry.get_by_module_id(row["id"])
        status = await _module_status(row, agent is not None)
        return serialize.module_summary(row, agent_loaded=agent is not None, status=status)

    @app.patch("/modules/{module_id}")
    async def patch_module(
        module_id: int,
        body: PatchModuleBody,
        _auth: None = Depends(_operator_auth),  # reconfigures an agent — operator-gated
    ):
        """Partial config update (compute/governance/composer/secret/workspace).

        Reloads the registry after the write so the change affects the agent's
        NEXT action (a new workspace/secret/compute builds a fresh agent).
        """
        fields = body.model_dump(exclude_unset=True)
        if not fields:
            raise HTTPException(status_code=422, detail="no updatable fields in body")
        # exclude_unset keeps an EXPLICIT null. That's the intended way to clear
        # the nullable columns (engine_workspace, secret_handle) back to their
        # defaults — but the other three map to NOT NULL columns, where a null
        # would surface as a DB error (500). Reject it here as a clean 422.
        null_violations = sorted(
            k for k in ("composer_name", "compute_config", "apply_zone")
            if k in fields and fields[k] is None
        )
        if null_violations:
            raise HTTPException(
                status_code=422,
                detail=f"field(s) {null_violations} cannot be null",
            )
        row = await _db(deps.db.get_module, module_id)
        if row is None:
            raise HTTPException(status_code=404, detail="module not found")

        updated = await _db(deps.db.update_module, module_id, **fields)
        if updated is None:  # deleted between the read and the write
            raise HTTPException(status_code=404, detail="module not found")

        count = await asyncio.to_thread(deps.registry.reload)
        deps.hub.broadcast({"type": "registry_reloaded", "data": {"agents": count}})

        agent = deps.registry.get_by_module_id(module_id)
        status = await _module_status(updated, agent is not None)
        return serialize.module_summary(updated, agent_loaded=agent is not None, status=status)

    async def _set_archived(module_id: int, archived: bool) -> dict:
        """Shared archive/unarchive body: flip the flag, reload the registry so
        the agent disappears (archive) or reappears (unarchive) live, return the
        updated summary.

        Note: archiving does NOT interrupt an in-flight diagnosis. A drain
        worker that already resolved this module's agent before the reload
        finishes its Watch->Diagnose->Propose; the resulting proposal is
        harmless (Apply is still gated and the module is off the board), it just
        materializes against an archived module. New failures are never routed
        to an archived agent (it is absent from every registry index)."""
        row = await _db(deps.db.get_module, module_id)
        if row is None:
            raise HTTPException(status_code=404, detail="module not found")
        updated = await _db(deps.db.set_module_archived, module_id, archived)
        if updated is None:  # deleted between the read and the write
            raise HTTPException(status_code=404, detail="module not found")
        count = await asyncio.to_thread(deps.registry.reload)
        deps.hub.broadcast({"type": "registry_reloaded", "data": {"agents": count}})
        agent = deps.registry.get_by_module_id(module_id)
        status = await _module_status(updated, agent is not None)
        return serialize.module_summary(updated, agent_loaded=agent is not None, status=status)

    @app.post("/modules/{module_id}/archive")
    async def archive_module(
        module_id: int,
        _auth: None = Depends(_operator_auth),  # shelves an agent — operator-gated
    ):
        """Archive a Module: it leaves the fleet board and its operator agent
        goes DORMANT (the registry reload drops it — no watching, no failure
        processing, no LLM cost). Events/proposals/memory/snapshots are
        preserved; reversible via /unarchive. Idempotent."""
        return await _set_archived(module_id, True)

    @app.post("/modules/{module_id}/unarchive")
    async def unarchive_module(
        module_id: int,
        _auth: None = Depends(_operator_auth),  # revives an agent — operator-gated
    ):
        """Restore an archived Module: it returns to the board and its agent
        reloads live. Idempotent — unarchiving an active Module is a no-op."""
        return await _set_archived(module_id, False)

    # ===================================================================== #
    # GLOBAL OPERATOR CONTEXT (U-20b) — one authored seed for the fleet
    # ===================================================================== #
    @app.get("/global-context")
    async def get_global_context():
        """The operator-authored fleet-wide context blob (open read, like the
        other cockpit reads). Agents read it per LLM call; this endpoint feeds
        the settings editor."""
        content = await _db(deps.db.get_global_context)
        return {"content": content or "", "max_chars": GLOBAL_CONTEXT_MAX_CHARS}

    @app.put("/global-context")
    async def put_global_context(
        body: GlobalContextBody,
        _auth: None = Depends(_operator_auth),  # authored into every prompt — operator-gated
    ):
        """Replace the global context (whole-blob PUT — it IS one blob).

        The length cap (422 past it, enforced by the body model) exists because
        this text rides EVERY diagnose/propose/converse call: cost/latency on
        hosted providers and the local qwen num_ctx=8192 window.
        """
        content = await _db(deps.db.set_global_context, body.content)
        return {"content": content, "max_chars": GLOBAL_CONTEXT_MAX_CHARS}

    # ===================================================================== #
    # CONTROL PLANE — registry reload (Module added/removed)
    # ===================================================================== #
    @app.post("/admin/reload")
    async def reload_registry(
        _auth: None = Depends(_operator_auth),  # FIX C
    ):
        count = await asyncio.to_thread(deps.registry.reload)
        deps.hub.broadcast({"type": "registry_reloaded", "data": {"agents": count}})
        return {"agents": count}

    # ===================================================================== #
    # LIVE STREAM (§7) — WebSocket deltas
    # ===================================================================== #
    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        q = deps.hub.subscribe()
        try:
            await websocket.send_json({"type": "hello", "data": {"agents": len(deps.registry)}})
            while True:
                envelope = await q.get()
                await websocket.send_json(envelope)
        except WebSocketDisconnect:
            pass
        finally:
            deps.hub.unsubscribe(q)

    # ----- internal helpers (closures over deps) ------------------------- #
    async def _module_status(row: dict, agent_loaded: bool) -> str:
        """The status of ONE Module, probing for a pending proposal if needed.

        The fleet listing derives the same status from a batch probe it runs
        inside its own unit of work; both go through `_derive_status`, so the
        rules live in one place.
        """
        decided = _row_decided_status(row, agent_loaded)
        if decided is not None:
            return decided
        pending = await _db(deps.db.list_proposals, row["id"], "pending", 1)
        return _derive_status(row, agent_loaded, bool(pending))

    return app


def _row_decided_status(row: dict, agent_loaded: bool) -> str | None:
    """The status the Module row alone decides, or None when it does not.

    offline  — no agent loaded (e.g. unknown engine / unresolved secret).
    red      — apply_zone red.

    None means the answer turns on whether a proposal is pending, so the caller
    has to ask; for the two above, that query's answer would be thrown away.
    """
    if not agent_loaded:
        return "offline"
    if (row.get("apply_zone") or "") == "red":
        return "red"
    return None


def _derive_status(row: dict, agent_loaded: bool, has_pending: bool) -> str:
    """The coarse status for a Module card (§7): offline / red / yellow / green.

    yellow — a pending proposal awaiting approval.
    green  — healthy / nothing pending.
    """
    decided = _row_decided_status(row, agent_loaded)
    if decided is not None:
        return decided
    return "yellow" if has_pending else "green"
