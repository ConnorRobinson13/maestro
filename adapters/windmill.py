"""WindmillAdapter — adapter #1, the flagship full-loop engine (DESIGN.md §6).

Backs all five verbs over the Windmill REST API (preferred over the `wmill` CLI
for a long-running daemon). Confirmed against Windmill CE v1.693.3.

REST endpoints used (all workspace-scoped under /api/w/{workspace}):
  Watch        polls   GET  jobs/completed/list?success=false&started_after=...
  History      GET  jobs/completed/list?script_path_exact={path}
  ReadSource   GET  scripts/get/p/{path}
  Invoke       POST jobs/run_wait_result/p/{path}   (sync) +
               POST jobs/run/p/{path}               (async fallback)
  WriteSource  POST scripts/create   (parent_hash = native versioning)
  Discover     GET  scripts/list  +  flows/list

Auth: bearer token + workspace, taken from `WindmillConfig` (resolved from a
secret handle / env upstream). The token is never logged or echoed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from .base import (
    ApplyResult,
    EngineAdapter,
    EngineConflict,
    FailureEvent,
    Proposal,
    Runnable,
    RunnableNotFound,
    RunRecord,
    Source,
)


@dataclass
class WindmillConfig:
    """Connection config for a Windmill instance.

    Resolve `token` from the secrets store by handle upstream (§4.3) — do not
    inline tokens in the modules table or logs. `from_env` is a dev convenience.
    """

    base_url: str
    workspace: str
    # `repr=False` so the auto-generated __repr__ can never leak the token into
    # logs / tracebacks / error strings (§4.3 — secrets referenced, never echoed).
    token: str = field(repr=False)
    # Default page size for history/discovery calls.
    page_size: int = 50
    # How long Watch's poll window looks back on first poll, in seconds.
    watch_lookback_s: int = 300
    request_timeout_s: float = 30.0
    # httpx connection-pool sizing for the adapter-owned client. Step 3.5's
    # drainer runs many failure-handling coroutines concurrently, all funnelling
    # engine calls through the single shared client per workspace; size the pool
    # as a deliberate, tuned ceiling that comfortably exceeds the MVP drainer
    # pool (~6 workers) rather than inheriting httpx's silent defaults.
    max_connections: int = 20
    max_keepalive_connections: int = 10

    @classmethod
    def from_env(cls) -> WindmillConfig:
        """Build config from env vars (dev/local only)."""
        base = os.environ.get("WINDMILL_BASE_URL", "http://localhost:8000")
        ws = os.environ.get("WINDMILL_WORKSPACE", "")
        token = os.environ.get("WINDMILL_TOKEN", "")
        if not ws or not token:
            raise ValueError(
                "WINDMILL_WORKSPACE and WINDMILL_TOKEN must be set "
                "(token resolved from the secrets store in production)"
            )
        return cls(base_url=base.rstrip("/"), workspace=ws, token=token)


class WindmillAdapter(EngineAdapter):
    """Full five-verb adapter over the Windmill REST API."""

    engine_name = "windmill"
    # Windmill exposes a workspace/script error handler that can POST to the
    # host's `/module/failure` webhook -> push-primary (DESIGN.md §4.1). The
    # poll path (poll_failures) stays on as the reconciliation backstop.
    supports_push = True

    def __init__(
        self,
        config: WindmillConfig,
        client: httpx.AsyncClient | None = None,
    ):
        self._cfg = config
        # Allow injecting a client (tests pass a mock-transport client). The
        # Authorization header carries the token; it is never logged.
        self._client = client or httpx.AsyncClient(
            base_url=f"{config.base_url}/api",
            headers={"Authorization": f"Bearer {config.token}"},
            timeout=config.request_timeout_s,
            # Explicit, configurable pool sized to the drainer worker pool so the
            # connection ceiling is a deliberate choice, not an httpx default.
            # Only applied to the adapter-owned client; an injected (test) client
            # keeps whatever limits/transport the caller configured.
            limits=httpx.Limits(
                max_connections=config.max_connections,
                max_keepalive_connections=config.max_keepalive_connections,
            ),
        )
        self._owns_client = client is None
        self._watch_cursor: str | None = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> WindmillAdapter:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    # ----------------------------------------------------------------------- #
    # Durable cursor accessors (Step 3.5 — host persists/restores poll position)
    # ----------------------------------------------------------------------- #
    @property
    def watch_cursor(self) -> str | None:
        """Current poll cursor — Windmill's last seen `started_at`, or None.

        Windmill reports `started_at` as an ISO-8601 UTC string, so the seam's
        cursor contract holds without translation (see `adapters.base`).
        """
        return self._watch_cursor

    def seed_cursor(self, cursor: str | None) -> None:
        """Seed the poll cursor from durable storage without moving it backwards.

        On startup the host seeds this from the max stored failure timestamp so
        polling resumes where it left off. The seam requires monotonicity: this
        only advances the cursor (sets it when currently unset, or when
        `cursor` is strictly newer than the in-memory value). A stale or
        out-of-order re-seed is ignored so it can never rewind the position and
        re-emit old failures.

        Cursors are ISO-8601 timestamp strings, which compare lexicographically
        in chronological order, so a plain `>` comparison is correct here.
        """
        if cursor is None:
            return
        if self._watch_cursor is None or cursor > self._watch_cursor:
            self._watch_cursor = cursor

    # ----------------------------------------------------------------------- #
    # internal helpers
    # ----------------------------------------------------------------------- #
    @property
    def workspace(self) -> str:
        return self._cfg.workspace

    @property
    def _w(self) -> str:
        return f"/w/{self._cfg.workspace}"

    async def _get(self, path: str, **kwargs: Any) -> httpx.Response:
        resp = await self._client.get(f"{self._w}{path}", **kwargs)
        resp.raise_for_status()
        return resp

    async def _post(self, path: str, **kwargs: Any) -> httpx.Response:
        resp = await self._client.post(f"{self._w}{path}", **kwargs)
        resp.raise_for_status()
        return resp

    @staticmethod
    def _job_error(job: dict[str, Any]) -> str | None:
        """Extract an error string from a completed-job result, if it failed."""
        result = job.get("result")
        if isinstance(result, dict) and "error" in result:
            err = result["error"]
            if isinstance(err, dict):
                return err.get("message") or str(err)
            return str(err)
        return None

    def _record_from_job(self, job: dict[str, Any]) -> RunRecord:
        success = bool(job.get("success", False))
        error = None if success else (self._job_error(job) or "job failed")
        return RunRecord(
            id=str(job.get("id", "")),
            runnable_ref=job.get("script_path") or job.get("path") or "",
            success=success,
            started_at=job.get("started_at"),
            duration_ms=job.get("duration_ms"),
            error=error,
            result=job.get("result") if success else None,
            engine_meta={
                "job_kind": job.get("job_kind"),
                "created_by": job.get("created_by"),
                "script_hash": job.get("script_hash"),
            },
        )

    # ----------------------------------------------------------------------- #
    # Watch — poll_failures
    # ----------------------------------------------------------------------- #
    async def poll_failures(self) -> list[FailureEvent]:
        """One poll pass: return failures newer than the internal cursor.

        Windmill's poll path reads `jobs/completed/list` with `success=false`,
        windowed by `started_after` = the cursor, so each failure is emitted
        exactly once. The host owns the cadence (`Poller`).

        Windmill reports `started_at` as an ISO-8601 UTC string, which is the
        cursor form the seam requires (see `adapters.base`), so it is carried
        through verbatim as both the cursor and `FailureEvent.occurred_at`.
        """
        if self._watch_cursor is None:
            lookback = datetime.now(UTC).timestamp() - self._cfg.watch_lookback_s
            after = datetime.fromtimestamp(lookback, tz=UTC).isoformat()
        else:
            after = self._watch_cursor

        resp = await self._get(
            "/jobs/completed/list",
            params={
                "success": "false",
                "started_after": after,
                "order_desc": "false",
                "per_page": self._cfg.page_size,
            },
        )
        jobs = resp.json()
        events: list[FailureEvent] = []
        for job in jobs:
            events.append(
                FailureEvent(
                    runnable_ref=job.get("script_path") or job.get("path") or "",
                    job_id=str(job.get("id", "")),
                    error=self._job_error(job) or "job failed",
                    occurred_at=job.get("started_at"),
                    engine_meta={"job_kind": job.get("job_kind")},
                    workspace=self._cfg.workspace,
                )
            )
            started = job.get("started_at")
            if started:
                self._watch_cursor = started
        return events

    # ----------------------------------------------------------------------- #
    # Diagnose / Converse — get_run_history
    # ----------------------------------------------------------------------- #
    async def get_run_history(
        self, runnable: Runnable, *, limit: int = 20, failures_only: bool = False
    ) -> list[RunRecord]:
        params: dict[str, Any] = {
            "script_path_exact": runnable.ref,
            "per_page": limit,
            "order_desc": "true",
        }
        if failures_only:
            params["success"] = "false"
        resp = await self._get("/jobs/completed/list", params=params)
        return [self._record_from_job(j) for j in resp.json()]

    # ----------------------------------------------------------------------- #
    # Diagnose / Propose — get_source
    # ----------------------------------------------------------------------- #
    async def get_source(self, runnable: Runnable) -> Source:
        """Read a script's source + its hash (the snapshot anchor).

        Windmill answers a read for a script it does not have with HTTP 404.
        That status is Windmill's dialect, not the core's: we translate it here
        into `RunnableNotFound` so the runtime learns "this Module's runnable is
        gone" from the seam rather than by reading a status code. Every other
        non-2xx — an unreachable engine, an expired token, a 500 — stays an
        `httpx.HTTPStatusError`, a transient read failure the runtime degrades
        on generically and an operator may retry.

        Unlike the 409 on the write path there is no request-side discriminator
        to qualify this with (that one only counts as staleness when the write
        actually carried an anchor): a 404 on *this* endpoint is the only thing
        Windmill says about a script it does not have. The residual is that a
        404 produced by something other than Windmill — a `base_url` pointing at
        the wrong host, a reverse proxy in front of it, a wrong `workspace` —
        also reads as absence. That is a misconfiguration of the connection, not
        of one Module: it fails every call this adapter makes, for every Module
        on the instance, at once, which is a different shape on the board than
        one Module reporting its runnable gone.
        """
        try:
            resp = await self._get(f"/scripts/get/p/{runnable.ref}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                # §4.3: `detail` is our own words. The Windmill 404 body can
                # echo request context back, so it never travels with the
                # exception the runtime logs and stores.
                raise RunnableNotFound(
                    runnable.ref,
                    engine=self.engine_name,
                    detail="the engine has no script at this path",
                ) from exc
            raise
        script = resp.json()
        return Source(
            runnable_ref=runnable.ref,
            content=script.get("content", ""),
            language=script.get("language", ""),
            version=str(script["hash"]) if script.get("hash") is not None else None,
            summary=script.get("summary", ""),
            description=script.get("description", ""),
            schema=script.get("schema"),
            engine_meta={"kind": script.get("kind")},
        )

    # ----------------------------------------------------------------------- #
    # Converse — invoke
    # ----------------------------------------------------------------------- #
    async def invoke(self, runnable: Runnable, args: dict[str, Any]) -> RunRecord:
        """Run synchronously via run_wait_result; return the resulting record.

        On the engine's own failure (non-2xx with a body) we surface the error
        as a failed `RunRecord` rather than raising, so Converse can report it.
        """
        try:
            resp = await self._post(
                f"/jobs/run_wait_result/p/{runnable.ref}",
                json=args,
            )
        except httpx.HTTPStatusError as exc:
            # Persist only the status code + a generic message — never the raw
            # Windmill response body, which can contain secrets/tokens echoed
            # back in error payloads (§4.3). This error string is stored to
            # events/memory by the agent, so it must be scrubbed at the source.
            return RunRecord(
                id="",
                runnable_ref=runnable.ref,
                success=False,
                error=f"invoke failed: HTTP {exc.response.status_code}",
            )
        result = resp.json()
        job_id = resp.headers.get("x-windmill-job-id", "")
        return RunRecord(
            id=job_id,
            runnable_ref=runnable.ref,
            success=True,
            result=result,
        )

    # ----------------------------------------------------------------------- #
    # Apply — write_source
    # ----------------------------------------------------------------------- #
    async def write_source(self, proposal: Proposal) -> ApplyResult:
        """Create a new script version via scripts/create.

        `parent_hash` (from `proposal.base_version`) hooks Windmill's native
        versioning: the new version chains off the snapshot the proposal was
        built against. Omitting it on a fresh path creates the first version.
        The runtime has already snapshotted `base_version` for rollback (§6).

        Windmill rejects a `parent_hash` that is no longer the head with HTTP
        409. That status is Windmill's dialect, not the core's: we translate it
        here into `EngineConflict` so the runtime learns "the newer revision
        was not overwritten" from the seam rather than by reading a status
        code. Every other non-2xx stays an `httpx.HTTPStatusError` — a plain
        write failure, which the runtime degrades on generically.
        """
        body: dict[str, Any] = {
            "path": proposal.runnable_ref,
            "content": proposal.content,
            "language": proposal.language or "python3",
            "summary": proposal.summary,
            "description": proposal.description,
        }
        if proposal.base_version:
            body["parent_hash"] = proposal.base_version
        if proposal.schema is not None:
            body["schema"] = proposal.schema
        if proposal.deployment_message:
            body["deployment_message"] = proposal.deployment_message

        try:
            resp = await self._post("/scripts/create", json=body)
        except httpx.HTTPStatusError as exc:
            # Only a write that actually carried a `parent_hash` can be refused
            # as stale. Without one there is no anchor to lose a race against,
            # so a 409 means something else (a path conflict on a first write) —
            # calling that a prevented lost update would tell the operator a
            # newer revision survived when none was ever at stake.
            if exc.response.status_code == 409 and proposal.base_version:
                # §4.3: `detail` is our own words. The Windmill 409 body can
                # echo request content back, so it never travels with the
                # exception the runtime logs and stores.
                raise EngineConflict(
                    proposal.runnable_ref,
                    base_version=proposal.base_version,
                    engine=self.engine_name,
                    detail="parent_hash is no longer the head",
                ) from exc
            raise
        # scripts/create returns the new hash as a plain-text body.
        new_hash = resp.text.strip().strip('"')
        return ApplyResult(
            runnable_ref=proposal.runnable_ref,
            new_version=new_hash,
            engine_meta={"parent_hash": proposal.base_version},
        )

    # ----------------------------------------------------------------------- #
    # Discovery — list_runnables
    # ----------------------------------------------------------------------- #
    async def list_runnables(self) -> list[Runnable]:
        """List all scripts and flows the workspace exposes (onboarding).

        Discovery only; Module-ification stays opt-in (§4.1).
        """
        runnables: list[Runnable] = []

        scripts = (
            await self._get(
                "/scripts/list", params={"per_page": self._cfg.page_size}
            )
        ).json()
        for s in scripts:
            runnables.append(
                Runnable(
                    ref=s.get("path", ""),
                    kind="script",
                    name=s.get("path", ""),
                    summary=s.get("summary", ""),
                    engine_meta={"hash": s.get("hash"), "language": s.get("language")},
                )
            )

        # Flows are best-effort; an engine/version without the endpoint should
        # not break script discovery.
        try:
            flows = (
                await self._get(
                    "/flows/list", params={"per_page": self._cfg.page_size}
                )
            ).json()
            for f in flows:
                runnables.append(
                    Runnable(
                        ref=f.get("path", ""),
                        kind="flow",
                        name=f.get("path", ""),
                        summary=f.get("summary", ""),
                    )
                )
        except httpx.HTTPStatusError:
            pass

        return runnables
