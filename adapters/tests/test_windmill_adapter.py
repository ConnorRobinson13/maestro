"""Mocked-HTTP unit tests for WindmillAdapter + the EngineAdapter contract.

No live Windmill: every HTTP call is intercepted by httpx.MockTransport. Covers
all five methods + discovery (happy path + key error/degradation paths) and the
capabilities/degradation mechanism on the abstract interface.

Run:
    python3 -m pytest adapters/tests/ -v
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from adapters import (
    Capability,
    EngineAdapter,
    EngineConflict,
    NotSupported,
    Proposal,
    Runnable,
    RunnableNotFound,
    WindmillAdapter,
    WindmillConfig,
)

pytestmark = pytest.mark.asyncio

WS = "test-ws"
TOKEN = "secret-token-should-never-leak"


def make_adapter(handler: Callable[[httpx.Request], httpx.Response]) -> WindmillAdapter:
    """Build a WindmillAdapter whose client routes through a mock transport."""
    cfg = WindmillConfig(base_url="http://wm.test", workspace=WS, token=TOKEN)
    client = httpx.AsyncClient(
        base_url=f"{cfg.base_url}/api",
        headers={"Authorization": f"Bearer {cfg.token}"},
        transport=httpx.MockTransport(handler),
    )
    return WindmillAdapter(cfg, client=client)


def _json(req: httpx.Request) -> dict:
    return json.loads(req.content.decode()) if req.content else {}


# --------------------------------------------------------------------------- #
# get_run_history (Diagnose / Converse)
# --------------------------------------------------------------------------- #
async def test_get_run_history_happy_path():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == f"/api/w/{WS}/jobs/completed/list"
        captured["params"] = dict(req.url.params)
        return httpx.Response(
            200,
            json=[
                {
                    "id": "job-1",
                    "script_path": "f/demo/hello",
                    "success": True,
                    "started_at": "2026-06-07T10:00:00Z",
                    "duration_ms": 120,
                    "result": {"ok": 1},
                    "script_hash": "abc",
                },
                {
                    "id": "job-2",
                    "script_path": "f/demo/hello",
                    "success": False,
                    "started_at": "2026-06-07T09:00:00Z",
                    "result": {"error": {"message": "boom"}},
                },
            ],
        )

    adapter = make_adapter(handler)
    records = await adapter.get_run_history(Runnable(ref="f/demo/hello"), limit=5)

    assert captured["params"]["script_path_exact"] == "f/demo/hello"
    assert captured["params"]["per_page"] == "5"
    assert len(records) == 2
    assert records[0].success is True and records[0].result == {"ok": 1}
    assert records[1].success is False and records[1].error == "boom"
    await adapter.aclose()


async def test_get_run_history_failures_only_sets_success_false():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["params"] = dict(req.url.params)
        return httpx.Response(200, json=[])

    adapter = make_adapter(handler)
    await adapter.get_run_history(Runnable(ref="f/demo/hello"), failures_only=True)
    assert captured["params"]["success"] == "false"
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# get_source (Diagnose / Propose)  — snapshot anchor
# --------------------------------------------------------------------------- #
async def test_get_source_happy_path_carries_version():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == f"/api/w/{WS}/scripts/get/p/f/demo/hello"
        return httpx.Response(
            200,
            json={
                "content": "def main():\n    return 1\n",
                "language": "python3",
                "hash": 123456,
                "summary": "demo",
                "description": "d",
                "schema": {"type": "object"},
                "kind": "script",
            },
        )

    adapter = make_adapter(handler)
    src = await adapter.get_source(Runnable(ref="f/demo/hello"))
    assert src.content.startswith("def main")
    assert src.language == "python3"
    assert src.version == "123456"  # snapshot anchor used by Apply
    assert src.schema == {"type": "object"}
    await adapter.aclose()


async def test_get_source_404_raises_runnable_not_found():
    """A deleted runnable -> Windmill 404 -> translated into the seam's
    `RunnableNotFound`, so the runtime learns the read failed *permanently*
    without reading a status code."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    adapter = make_adapter(handler)
    with pytest.raises(RunnableNotFound) as excinfo:
        await adapter.get_source(Runnable(ref="f/demo/missing"))
    exc = excinfo.value
    assert exc.runnable_ref == "f/demo/missing"
    assert exc.engine == "windmill"
    await adapter.aclose()


async def test_get_source_not_found_does_not_echo_engine_body():
    """§4.3: the 404 body can echo request context (including a token) back —
    it must never ride along on the exception the runtime logs and persists."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": f"token={TOKEN} not found"})

    adapter = make_adapter(handler)
    with pytest.raises(RunnableNotFound) as excinfo:
        await adapter.get_source(Runnable(ref="f/demo/missing"))
    assert TOKEN not in str(excinfo.value)
    await adapter.aclose()


async def test_get_source_transient_error_is_not_runnable_not_found():
    """A bad-day engine (5xx) must NOT masquerade as a deleted runnable: one is
    permanent and means re-onboard, the other wants a retry."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    adapter = make_adapter(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.get_source(Runnable(ref="f/demo/hello"))
    await adapter.aclose()


async def test_get_source_auth_error_is_not_runnable_not_found():
    """A bad token (401) is an engine/credential problem, not a missing
    runnable — the operator's next action differs, so the seam must not
    conflate them."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    adapter = make_adapter(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.get_source(Runnable(ref="f/demo/hello"))
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# invoke (Converse)
# --------------------------------------------------------------------------- #
async def test_invoke_happy_path_returns_result():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == f"/api/w/{WS}/jobs/run_wait_result/p/f/demo/hello"
        captured["body"] = _json(req)
        return httpx.Response(
            200,
            json={"greeting": "hi"},
            headers={"x-windmill-job-id": "job-xyz"},
        )

    adapter = make_adapter(handler)
    rec = await adapter.invoke(Runnable(ref="f/demo/hello"), {"name": "ada"})
    assert captured["body"] == {"name": "ada"}
    assert rec.success is True
    assert rec.result == {"greeting": "hi"}
    assert rec.id == "job-xyz"
    await adapter.aclose()


async def test_invoke_engine_error_becomes_failed_record():
    """A non-2xx from the run endpoint surfaces as a failed record, not a raise,
    so Converse can report the failure to the user."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad args")

    adapter = make_adapter(handler)
    rec = await adapter.invoke(Runnable(ref="f/demo/hello"), {})
    assert rec.success is False
    # Status code is surfaced, but the raw response body ("bad args") is NOT
    # echoed into the persisted error string — it could carry secrets/tokens
    # and the agent stores this error to events/memory (§4.3 secret scrubbing).
    assert "400" in rec.error
    assert "bad args" not in rec.error
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# write_source (Apply)  — native versioning via parent_hash
# --------------------------------------------------------------------------- #
async def test_write_source_passes_parent_hash_and_returns_new_version():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == f"/api/w/{WS}/scripts/create"
        captured["body"] = _json(req)
        return httpx.Response(201, text="newhash999")

    adapter = make_adapter(handler)
    result = await adapter.write_source(
        Proposal(
            runnable_ref="f/demo/hello",
            content="def main():\n    return 2\n",
            base_version="123456",
            language="python3",
            summary="fix",
            deployment_message="apply by agent Bach",
        )
    )
    body = captured["body"]
    assert body["path"] == "f/demo/hello"
    assert body["parent_hash"] == "123456"  # chains off snapshot for versioning
    assert body["content"].endswith("return 2\n")
    assert body["deployment_message"] == "apply by agent Bach"
    assert result.new_version == "newhash999"
    await adapter.aclose()


async def test_write_source_first_version_omits_parent_hash():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _json(req)
        return httpx.Response(201, text="firsthash")

    adapter = make_adapter(handler)
    await adapter.write_source(
        Proposal(runnable_ref="f/demo/new", content="x=1", language="python3")
    )
    assert "parent_hash" not in captured["body"]
    await adapter.aclose()


async def test_write_source_stale_parent_raises_engine_conflict():
    """Applying against a stale base_version -> Windmill 409 -> translated into
    the seam's `EngineConflict`, so the runtime learns a lost update was
    prevented without reading a status code."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": "parent_hash mismatch"})

    adapter = make_adapter(handler)
    with pytest.raises(EngineConflict) as excinfo:
        await adapter.write_source(
            Proposal(runnable_ref="f/demo/hello", content="x", base_version="old")
        )
    exc = excinfo.value
    assert exc.runnable_ref == "f/demo/hello"
    assert exc.base_version == "old"       # the rejected anchor, for the audit trail
    assert exc.engine == "windmill"
    await adapter.aclose()


async def test_write_source_conflict_does_not_echo_engine_body():
    """§4.3: the 409 body may echo request content back — it must never ride
    along on the exception the runtime logs and persists."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": f"token={TOKEN} parent mismatch"})

    adapter = make_adapter(handler)
    with pytest.raises(EngineConflict) as excinfo:
        await adapter.write_source(
            Proposal(runnable_ref="f/demo/hello", content="x", base_version="old")
        )
    assert TOKEN not in str(excinfo.value)
    await adapter.aclose()


async def test_write_source_409_without_an_anchor_is_not_a_conflict():
    """A write that sent no parent_hash had no anchor to lose a race against, so
    its 409 is something else (e.g. a path clash on a first write). Calling it a
    conflict would tell the operator a lost update was prevented when nothing
    was at stake."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": "path already exists"})

    adapter = make_adapter(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.write_source(
            Proposal(runnable_ref="f/demo/new", content="x")   # no base_version
        )
    await adapter.aclose()


async def test_write_source_non_conflict_error_is_not_a_conflict():
    """A plain write failure (5xx) must NOT masquerade as a prevented lost
    update — only staleness maps to EngineConflict."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    adapter = make_adapter(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.write_source(
            Proposal(runnable_ref="f/demo/hello", content="x", base_version="old")
        )
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# poll_failures (Watch)  — polling + cursor advance
# --------------------------------------------------------------------------- #
async def test_poll_failures_emits_and_advances_cursor():
    calls = {"n": 0, "params": []}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        calls["params"].append(dict(req.url.params))
        if calls["n"] == 1:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "f1",
                        "script_path": "f/demo/hello",
                        "success": False,
                        "started_at": "2026-06-07T10:00:00Z",
                        "result": {"error": {"message": "kaboom"}},
                    }
                ],
            )
        return httpx.Response(200, json=[])  # nothing new on 2nd poll

    adapter = make_adapter(handler)

    first = await adapter.poll_failures()
    assert len(first) == 1
    assert first[0].runnable_ref == "f/demo/hello"
    assert first[0].error == "kaboom"
    assert first[0].workspace == adapter.workspace
    assert calls["params"][0]["success"] == "false"

    # Second poll uses the advanced cursor (last seen started_at) and gets none.
    second = await adapter.poll_failures()
    assert second == []
    assert calls["params"][1]["started_after"] == "2026-06-07T10:00:00Z"
    await adapter.aclose()


async def test_poll_failures_normalises_a_plain_string_error():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": "f1",
                    "script_path": "f/demo/hello",
                    "success": False,
                    "started_at": "2026-06-07T10:00:00Z",
                    "result": {"error": "plain string error"},
                }
            ],
        )

    adapter = make_adapter(handler)
    events = await adapter.poll_failures()
    assert len(events) == 1
    assert events[0].error == "plain string error"
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# The poll cursor contract (issue #129) — ISO-8601, monotonic, never rewound
# --------------------------------------------------------------------------- #
async def test_watch_cursor_starts_unset_and_advances_on_poll():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": "f1",
                    "script_path": "f/demo/hello",
                    "success": False,
                    "started_at": "2026-06-07T10:00:00Z",
                    "result": {"error": "kaboom"},
                }
            ],
        )

    adapter = make_adapter(handler)
    assert adapter.watch_cursor is None, "an adapter that has never polled has no cursor"
    await adapter.poll_failures()
    assert adapter.watch_cursor == "2026-06-07T10:00:00Z"
    await adapter.aclose()


async def test_seed_cursor_is_monotonic():
    """Seeding only ever advances the cursor — a stale seed can never rewind it.

    The cursors are ISO-8601 strings that compare lexicographically in
    chronological order, which is what makes the `>` comparison correct.
    """
    adapter = make_adapter(lambda r: httpx.Response(200, json=[]))

    adapter.seed_cursor(None)
    assert adapter.watch_cursor is None, "seeding None must leave the cursor unset"

    adapter.seed_cursor("2026-06-07T10:00:00Z")
    assert adapter.watch_cursor == "2026-06-07T10:00:00Z"

    adapter.seed_cursor("2026-06-01T00:00:00Z")  # older
    assert adapter.watch_cursor == "2026-06-07T10:00:00Z", "a stale seed must not rewind"

    adapter.seed_cursor("2026-06-09T00:00:00Z")  # newer
    assert adapter.watch_cursor == "2026-06-09T00:00:00Z"
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# The Watch poll protocol is DECLARED on the interface (issue #129)
# --------------------------------------------------------------------------- #
async def test_interface_declares_the_poll_protocol():
    """poll_failures / seed_cursor / watch_cursor live on EngineAdapter itself.

    They used to exist only on WindmillAdapter and were reached by attribute
    lookup from the poller; the protocol is now part of the seam.
    """
    assert hasattr(EngineAdapter, "poll_failures")
    assert hasattr(EngineAdapter, "seed_cursor")
    assert isinstance(EngineAdapter.watch_cursor, property)
    # The failure-subscription method nothing ever called is gone.
    assert not hasattr(EngineAdapter, "subscribe_failures")


async def test_default_poll_failures_raises_not_supported():
    """An adapter that cannot poll fails loudly instead of returning nothing."""

    class NoWatchAdapter(EngineAdapter):
        engine_name = "nowatch"

    adapter = NoWatchAdapter()
    assert not adapter.supports(Capability.WATCH)
    assert adapter.watch_cursor is None

    with pytest.raises(NotSupported) as exc:
        await adapter.poll_failures()
    assert exc.value.capability == Capability.WATCH
    assert exc.value.engine == "nowatch"

    with pytest.raises(NotSupported) as seed_exc:
        adapter.seed_cursor("2026-06-07T10:00:00Z")
    assert seed_exc.value.capability == Capability.WATCH


async def test_watch_capability_follows_poll_failures():
    """Overriding poll_failures is what advertises WATCH."""

    class PollOnlyAdapter(EngineAdapter):
        engine_name = "pollonly"

        async def poll_failures(self):
            return []

    assert PollOnlyAdapter().supports(Capability.WATCH)


# --------------------------------------------------------------------------- #
# list_runnables (Discovery / onboarding)
# --------------------------------------------------------------------------- #
async def test_list_runnables_merges_scripts_and_flows():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/scripts/list"):
            return httpx.Response(
                200,
                json=[{"path": "f/demo/hello", "summary": "h", "hash": "1", "language": "python3"}],
            )
        if req.url.path.endswith("/flows/list"):
            return httpx.Response(200, json=[{"path": "f/demo/pipe", "summary": "p"}])
        return httpx.Response(404)

    adapter = make_adapter(handler)
    runnables = await adapter.list_runnables()
    kinds = {r.ref: r.kind for r in runnables}
    assert kinds == {"f/demo/hello": "script", "f/demo/pipe": "flow"}
    await adapter.aclose()


async def test_list_runnables_survives_missing_flows_endpoint():
    """Flows endpoint failing must not break script discovery."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/scripts/list"):
            return httpx.Response(200, json=[{"path": "f/demo/hello"}])
        return httpx.Response(404, json={"error": "no flows"})

    adapter = make_adapter(handler)
    runnables = await adapter.list_runnables()
    assert [r.ref for r in runnables] == ["f/demo/hello"]
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# Auth: token is sent, never part of a logged/repr surface
# --------------------------------------------------------------------------- #
async def test_token_sent_as_bearer_and_not_in_repr():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(200, json=[])

    adapter = make_adapter(handler)
    await adapter.get_run_history(Runnable(ref="f/x"))
    assert seen["auth"] == f"Bearer {TOKEN}"
    # The token must not leak through the adapter's default repr.
    assert TOKEN not in repr(adapter)
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# Capabilities / graceful degradation (the interface contract)
# --------------------------------------------------------------------------- #
async def test_windmill_advertises_all_capabilities():
    adapter = make_adapter(lambda r: httpx.Response(200, json=[]))
    caps = adapter.capabilities()
    assert caps == {
        Capability.WATCH,
        Capability.WATCH_PUSH,  # Windmill error handler can push to the host webhook
        Capability.HISTORY,
        Capability.READ_SOURCE,
        Capability.INVOKE,
        Capability.WRITE_SOURCE,
        Capability.DISCOVER,
    }
    assert adapter.supports(Capability.WRITE_SOURCE)
    await adapter.aclose()


async def test_propose_only_engine_degrades_cleanly():
    """An adapter that omits write_source loses only Apply — and the runtime can
    detect that via capabilities()/NotSupported without string matching."""

    class ProposeOnlyAdapter(EngineAdapter):
        engine_name = "fake"

        async def get_run_history(self, runnable, *, limit=20, failures_only=False):
            return []

        async def get_source(self, runnable):
            from adapters import Source

            return Source(runnable_ref=runnable.ref, content="x")

    adapter = ProposeOnlyAdapter()
    caps = adapter.capabilities()

    # Has the read verbs...
    assert Capability.HISTORY in caps
    assert Capability.READ_SOURCE in caps
    # ...but not Apply / Watch / Invoke / Discover.
    assert Capability.WRITE_SOURCE not in caps
    assert not adapter.supports(Capability.WRITE_SOURCE)
    assert not adapter.supports(Capability.WATCH)

    # Calling a degraded verb raises NotSupported carrying the capability.
    with pytest.raises(NotSupported) as exc:
        await adapter.write_source(Proposal(runnable_ref="x", content="y"))
    assert exc.value.capability == Capability.WRITE_SOURCE
    assert exc.value.engine == "fake"


async def test_default_adapter_supports_nothing():
    """A bare EngineAdapter subclass overriding nothing advertises no verbs."""

    class Bare(EngineAdapter):
        pass

    assert Bare().capabilities() == set()


# --------------------------------------------------------------------------- #
# [R3a] Token never in repr — WindmillConfig and WindmillAdapter
# --------------------------------------------------------------------------- #

class TestTokenRepr:
    """Token must never surface in a repr (DESIGN.md §4.3 — secrets never in logs).

    These tests do no awaiting but are declared `async def` so the module-level
    `pytestmark = pytest.mark.asyncio` applies cleanly (a sync method under that
    mark raises a PytestWarning at collection)."""

    async def test_windmill_config_token_not_in_repr(self):
        """WindmillConfig.token has repr=False — must never appear in the dataclass repr.

        The dataclass auto-repr omits fields marked repr=False, so the token value
        'secret-xyz' must not be present in the repr output.  This prevents the
        token leaking into logs, tracebacks, or error messages.
        """
        cfg = WindmillConfig(base_url="http://wm.test", workspace="ws", token="secret-xyz")
        cfg_repr = repr(cfg)
        assert "secret-xyz" not in cfg_repr, (
            f"Token leaked into WindmillConfig repr: {cfg_repr!r}"
        )

    async def test_windmill_config_repr_contains_identifying_fields(self):
        """WindmillConfig repr must still include non-secret fields for debuggability."""
        cfg = WindmillConfig(base_url="http://wm.test", workspace="my-workspace", token="secret-xyz")
        cfg_repr = repr(cfg)
        assert "http://wm.test" in cfg_repr
        assert "my-workspace" in cfg_repr


async def test_windmill_adapter_token_not_in_repr():
    """WindmillAdapter repr must not contain the token string.

    The existing test_token_sent_as_bearer_and_not_in_repr already checks this
    for a fully-constructed adapter; this test provides a direct second assertion
    on the constructed adapter repr so the intent is explicit and not accidentally
    removed.
    """
    adapter = make_adapter(lambda r: httpx.Response(200, json=[]))
    adapter_repr = repr(adapter)
    assert TOKEN not in adapter_repr, (
        f"Token leaked into WindmillAdapter repr: {adapter_repr!r}"
    )
    await adapter.aclose()


# --------------------------------------------------------------------------- #
# [R3b] Error body scrubbed from invoke() failure record
# --------------------------------------------------------------------------- #
async def test_invoke_error_body_scrubbed_status_code_present():
    """On a non-2xx invoke response, the error field must contain the HTTP status
    code and must NOT contain the raw response body.

    The raw body can contain secrets/tokens echoed by the engine; storing it
    to events/memory (which the agent does) would leak them (DESIGN.md §4.3).
    """

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable: internal token=abc123")

    adapter = make_adapter(handler)
    rec = await adapter.invoke(Runnable(ref="f/demo/hello"), {})

    assert rec.success is False
    # Status code must be surfaced for diagnosability
    assert "503" in rec.error, (
        f"Status code 503 not found in error: {rec.error!r}"
    )
    # Raw body must NOT appear — it could carry secrets
    assert "Service Unavailable" not in rec.error, (
        f"Raw response body leaked into error string: {rec.error!r}"
    )
    assert "internal token=abc123" not in rec.error, (
        f"Potential secret from response body leaked into error: {rec.error!r}"
    )
    await adapter.aclose()


async def test_invoke_error_400_body_scrubbed():
    """The existing 400 test is the canonical R3b assertion; verify it still holds."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad args")

    adapter = make_adapter(handler)
    rec = await adapter.invoke(Runnable(ref="f/demo/hello"), {})

    assert rec.success is False
    assert "400" in rec.error
    assert "bad args" not in rec.error, (
        "Raw body 'bad args' must not appear in the error — R3b scrubbing regression"
    )
    await adapter.aclose()
