"""Tests for orchestrator/host/auth.py — shared-secret guards.

Covers (Step 3.5 security hardening):
- WebhookAuth (MAESTRO_WEBHOOK_SECRET / X-Maestro-Secret):
    * env var SET: missing header → 401; wrong header value → 401; correct → 2xx
    * env var UNSET: all requests pass through (default-open posture for dev/CI)
- OperatorAuth (MAESTRO_API_TOKEN / Authorization: Bearer):
    * env var SET: missing header → 401; wrong token → 401; correct → 2xx
    * env var UNSET: default-open, 2xx
    * malformed Authorization header (not 'Bearer ...') → 401
- Protected endpoints:
    * POST /module/failure (WebhookAuth)
    * GET /dlq (OperatorAuth)
    * POST /dlq/{id}/replay (OperatorAuth)
    * POST /admin/reload (OperatorAuth)
- Env var state isolation: monkeypatch ensures no test leaks state into another.

Implementation detail: create_app() instantiates _WebhookGuard() and
_OperatorGuard() eagerly at build time (not per-request). Each TestClient
builds a fresh app with fresh guard instances, so the warn-once flag is
reset and env-var reads happen at construction time. Tests therefore monkeypatch
BEFORE building the app.
"""

from __future__ import annotations

import contextlib

from fastapi.testclient import TestClient

from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EventHub

# ============================================================================ #
# Minimal fakes (reuse pattern from test_host_app.py without importing it)
# ============================================================================ #

class _FakeFq:
    """Tiny fq fake — only enqueue_failure and list_dead + replay needed."""

    def __init__(self):
        self.enqueue_calls: list[dict] = []
        self._ctr = 0

    def enqueue_failure(self, engine, module_id, runnable_ref, job_id,
                        raw_payload, occurred_at=None):
        self._ctr += 1
        self.enqueue_calls.append(dict(job_id=job_id))
        return {"id": self._ctr, "engine": engine, "job_id": job_id}

    def list_dead(self, limit=100):
        return []

    def replay_failure(self, id):
        return {"id": id, "module_id": None, "engine": "windmill", "runnable_ref": "u/x/y",
                "job_id": "j", "status": "pending", "attempts": 0, "last_error": None,
                "next_attempt_at": None, "created_at": None, "updated_at": None}

    def max_stored_occurred_at(self, engine, *, workspace=None):
        return None


class _FakeDb:
    @contextlib.contextmanager
    def transaction(self):
        """The unit-of-work seam the read routes open (U-133)."""
        yield "session"

    def list_modules(self, include_archived=False, *, session=None): return []
    def list_archived_modules(self, *, session=None): return []
    def list_proposals(self, *a, **kw): return []
    def reload(self): return 0
    def get_global_context(self): return ""
    def set_global_context(self, content): return content

    def get_module(self, mid):
        return {
            "id": mid, "name": "m", "composer_name": "Bach",
            "engine_adapter": "windmill", "runnable_ref": "u/x",
            "engine_workspace": None, "apply_zone": "yellow",
            "compute_config": None, "created_at": None, "updated_at": None,
            "archived_at": None,
        }

    def set_module_archived(self, mid, archived):
        row = self.get_module(mid)
        row["archived_at"] = "2026-07-19T00:00:00+00:00" if archived else None
        return row


class _FakeAgent:
    """Tiny agent fake — only converse() is needed for the /converse auth tests."""

    async def converse(self, message: str, *, allow_invoke: bool = False) -> dict:
        return {"verb": "converse", "reply": f"echo: {message}"}


class _FakeRegistry:
    def __init__(self, converse_agent=None):
        # Module id 1 resolves to `converse_agent` (when provided) so the
        # /converse auth tests can observe a real 200 past the auth guard;
        # every other test in this file constructs `_FakeRegistry()` with no
        # agent, preserving the existing "no loaded agent" behaviour.
        self._converse_agent = converse_agent

    def load(self): return 0
    def reload(self): return 0
    def all(self): return []
    def get_by_module_id(self, mid): return self._converse_agent if mid == 1 else None
    def get_by_runnable(self, e, r, workspace=None): return None
    def get_by_name(self, n): return None
    def __len__(self): return 0


async def _direct_run_db(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _build_fresh_app(
    monkeypatch, *, webhook_secret=None, api_token=None, converse_agent=None,
):
    """Build a TestClient with fresh auth guard instances after patching env vars.

    monkeypatch ensures env changes are scoped to the test; the guard instances
    are created inside create_app() so they read the patched values.
    """
    # Patch or delete the env vars BEFORE create_app() so the guards read them.
    if webhook_secret is not None:
        monkeypatch.setenv("MAESTRO_WEBHOOK_SECRET", webhook_secret)
    else:
        monkeypatch.delenv("MAESTRO_WEBHOOK_SECRET", raising=False)

    if api_token is not None:
        monkeypatch.setenv("MAESTRO_API_TOKEN", api_token)
    else:
        monkeypatch.delenv("MAESTRO_API_TOKEN", raising=False)

    deps = HostDeps(
        db=_FakeDb(),
        registry=_FakeRegistry(converse_agent=converse_agent),
        hub=EventHub(),
        fq=_FakeFq(),
        run_db=_direct_run_db,
    )
    app = create_app(deps)
    return TestClient(app, raise_server_exceptions=False)


# Minimal valid webhook body — passes normalize.from_webhook without 422.
_WEBHOOK_BODY = {"path": "u/test/script", "job_id": "j-auth-test", "error": "boom"}


# ============================================================================ #
# WebhookAuth — POST /module/failure
# ============================================================================ #

class TestWebhookAuth:

    def test_correct_secret_returns_202(self, monkeypatch):
        """Correct X-Maestro-Secret → webhook accepted (202)."""
        client = _build_fresh_app(monkeypatch, webhook_secret="super-secret")
        r = client.post(
            "/module/failure",
            json=_WEBHOOK_BODY,
            headers={"X-Maestro-Secret": "super-secret"},
        )
        assert r.status_code == 202, f"Expected 202, got {r.status_code}: {r.text}"

    def test_missing_secret_header_returns_401(self, monkeypatch):
        """No X-Maestro-Secret header when secret is configured → 401."""
        client = _build_fresh_app(monkeypatch, webhook_secret="super-secret")
        r = client.post("/module/failure", json=_WEBHOOK_BODY)
        assert r.status_code == 401, f"Expected 401, got {r.status_code}"

    def test_wrong_secret_returns_401(self, monkeypatch):
        """Wrong X-Maestro-Secret value → 401."""
        client = _build_fresh_app(monkeypatch, webhook_secret="super-secret")
        r = client.post(
            "/module/failure",
            json=_WEBHOOK_BODY,
            headers={"X-Maestro-Secret": "not-the-secret"},
        )
        assert r.status_code == 401

    def test_empty_secret_header_returns_401(self, monkeypatch):
        """Empty X-Maestro-Secret header → 401 (not the same as the secret)."""
        client = _build_fresh_app(monkeypatch, webhook_secret="super-secret")
        r = client.post(
            "/module/failure",
            json=_WEBHOOK_BODY,
            headers={"X-Maestro-Secret": ""},
        )
        assert r.status_code == 401

    def test_unset_webhook_secret_allows_all_requests(self, monkeypatch):
        """Default-open: MAESTRO_WEBHOOK_SECRET unset → webhook passes through."""
        client = _build_fresh_app(monkeypatch, webhook_secret=None)
        r = client.post("/module/failure", json=_WEBHOOK_BODY)
        # Must be a webhook-level 2xx (202) or a payload-level 4xx, NOT 401.
        assert r.status_code != 401, (
            "Default-open posture: no webhook secret configured → must not return 401"
        )
        assert r.status_code in (202, 422), f"Unexpected status {r.status_code}"

    def test_unset_webhook_secret_with_any_header_still_passes(self, monkeypatch):
        """Default-open: any (or no) header value is accepted when secret unconfigured."""
        client = _build_fresh_app(monkeypatch, webhook_secret=None)
        r = client.post(
            "/module/failure",
            json=_WEBHOOK_BODY,
            headers={"X-Maestro-Secret": "anything"},
        )
        assert r.status_code != 401


# ============================================================================ #
# OperatorAuth — GET /dlq
# ============================================================================ #

class TestOperatorAuthDlqGet:

    def test_correct_token_returns_200(self, monkeypatch):
        """Correct Authorization: Bearer token → GET /dlq returns 200."""
        client = _build_fresh_app(monkeypatch, api_token="operator-token-abc")
        r = client.get("/dlq", headers={"Authorization": "Bearer operator-token-abc"})
        assert r.status_code == 200, f"Expected 200, got {r.status_code}"

    def test_missing_auth_header_returns_401(self, monkeypatch):
        """No Authorization header when token is configured → 401."""
        client = _build_fresh_app(monkeypatch, api_token="operator-token-abc")
        r = client.get("/dlq")
        assert r.status_code == 401

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="operator-token-abc")
        r = client.get("/dlq", headers={"Authorization": "Bearer wrong-token"})
        assert r.status_code == 401

    def test_malformed_bearer_prefix_returns_401(self, monkeypatch):
        """'Token abc' (not 'Bearer abc') → 401 (only Bearer scheme is accepted)."""
        client = _build_fresh_app(monkeypatch, api_token="operator-token-abc")
        r = client.get("/dlq", headers={"Authorization": "Token operator-token-abc"})
        assert r.status_code == 401

    def test_unset_api_token_allows_all_requests(self, monkeypatch):
        """Default-open: MAESTRO_API_TOKEN unset → GET /dlq passes through."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.get("/dlq")
        assert r.status_code != 401, (
            "Default-open posture: no API token configured → must not return 401"
        )
        assert r.status_code == 200


# ============================================================================ #
# OperatorAuth — POST /dlq/{id}/replay
# ============================================================================ #

class TestOperatorAuthDlqReplay:

    def test_correct_token_returns_200(self, monkeypatch):
        """Correct token → POST /dlq/1/replay returns 200."""
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.post("/dlq/1/replay", headers={"Authorization": "Bearer tok"})
        assert r.status_code == 200, f"Expected 200, got {r.status_code}"

    def test_missing_token_returns_401(self, monkeypatch):
        """No token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.post("/dlq/1/replay")
        assert r.status_code == 401

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.post("/dlq/1/replay", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401

    def test_unset_token_allows_replay(self, monkeypatch):
        """Default-open: unset token → replay endpoint accessible."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post("/dlq/1/replay")
        assert r.status_code != 401
        assert r.status_code == 200


# ============================================================================ #
# OperatorAuth — POST /admin/reload
# ============================================================================ #

class TestOperatorAuthAdminReload:

    def test_correct_token_returns_200(self, monkeypatch):
        """Correct token → POST /admin/reload returns 200."""
        client = _build_fresh_app(monkeypatch, api_token="admin-tok")
        r = client.post("/admin/reload", headers={"Authorization": "Bearer admin-tok"})
        assert r.status_code == 200

    def test_missing_token_returns_401(self, monkeypatch):
        """No token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="admin-tok")
        r = client.post("/admin/reload")
        assert r.status_code == 401

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="admin-tok")
        r = client.post("/admin/reload", headers={"Authorization": "Bearer bad"})
        assert r.status_code == 401

    def test_unset_token_allows_reload(self, monkeypatch):
        """Default-open: unset token → admin reload accessible."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post("/admin/reload")
        assert r.status_code != 401
        assert r.status_code == 200

    def test_archive_endpoints_are_operator_gated(self, monkeypatch):
        """POST /modules/{id}/archive and /unarchive are OperatorAuth (they shelve
        or revive an agent) — correct token 200, missing/wrong 401, unset open."""
        client = _build_fresh_app(monkeypatch, api_token="tok")
        for path in ("/modules/1/archive", "/modules/1/unarchive"):
            assert client.post(path, headers={"Authorization": "Bearer tok"}).status_code == 200, path
            assert client.post(path).status_code == 401, path
            assert client.post(path, headers={"Authorization": "Bearer wrong"}).status_code == 401, path
        open_client = _build_fresh_app(monkeypatch, api_token=None)
        for path in ("/modules/1/archive", "/modules/1/unarchive"):
            assert open_client.post(path).status_code != 401, path

    def test_both_secrets_set_independently(self, monkeypatch):
        """Webhook secret and API token are independent — one does not protect the other."""
        client = _build_fresh_app(
            monkeypatch,
            webhook_secret="ws",
            api_token="at",
        )
        # Correct webhook secret does NOT unlock operator endpoints.
        r = client.post("/admin/reload", headers={"X-Maestro-Secret": "ws"})
        assert r.status_code == 401, (
            "Webhook secret must not grant access to operator endpoints"
        )
        # Correct API token does NOT unlock the webhook.
        r2 = client.post(
            "/module/failure",
            json=_WEBHOOK_BODY,
            headers={"Authorization": "Bearer at"},
        )
        assert r2.status_code == 401, (
            "API token must not grant access to the webhook endpoint"
        )

class TestOperatorAuthGlobalContext:
    """PUT /global-context is operator-gated (U-20b) — it is authored into
    EVERY agent prompt, so writing it is an operator action. The GET stays
    open like the other cockpit reads."""

    def test_global_context_put_correct_token_passes(self, monkeypatch):
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.put(
            "/global-context",
            json={"content": "x"},
            headers={"Authorization": "Bearer tok"},
        )
        assert r.status_code == 200

    def test_global_context_put_missing_token_returns_401(self, monkeypatch):
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.put("/global-context", json={"content": "x"})
        assert r.status_code == 401

    def test_global_context_put_wrong_token_returns_401(self, monkeypatch):
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.put(
            "/global-context",
            json={"content": "x"},
            headers={"Authorization": "Bearer bad"},
        )
        assert r.status_code == 401

    def test_global_context_put_unset_token_is_open(self, monkeypatch):
        """Default-open dev posture, same as every other operator endpoint."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.put("/global-context", json={"content": "x"})
        assert r.status_code == 200

    def test_global_context_get_is_open_with_token_set(self, monkeypatch):
        client = _build_fresh_app(monkeypatch, api_token="tok")
        r = client.get("/global-context")
        assert r.status_code == 200


# ============================================================================ #
# OperatorAuth — Step 5 H1 fix: proposal write/transition endpoints
#
# Auth fires as a FastAPI Depends() before any db/registry calls.  The _FakeDb
# above returns None for get_proposal, so a correct-token request reaches the
# business-logic guard and gets 404 (not found).  That 404 is the proof that
# auth passed — the test asserts "not 401" rather than a specific 2xx so it
# remains correct even if the stub response code changes.
#
# Specifically:
#   - MAESTRO_API_TOKEN SET + wrong/missing token  → 401  (auth guard fires)
#   - MAESTRO_API_TOKEN SET + correct token        → non-401 (auth guard passes,
#                                                     business logic responds)
#   - MAESTRO_API_TOKEN UNSET                      → non-401 regardless of header
#                                                     (default-open posture)
# ============================================================================ #

class TestOperatorAuthApproveProposal:
    """POST /proposals/{id}/approve is now operator-gated (Step 5 H1)."""

    def test_correct_token_passes_auth(self, monkeypatch):
        """Correct Bearer token → auth guard passes; endpoint responds (non-401)."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/approve",
            headers={"Authorization": "Bearer op-tok"},
        )
        # Auth passed. Business logic returns 404 (no such proposal in stub).
        assert r.status_code != 401, (
            f"Correct token must not be rejected by auth. Got {r.status_code}"
        )

    def test_missing_token_returns_401(self, monkeypatch):
        """No Authorization header when token is configured → 401 before any db call."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post("/proposals/1/approve")
        assert r.status_code == 401, f"Expected 401, got {r.status_code}"

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/approve",
            headers={"Authorization": "Bearer wrong-tok"},
        )
        assert r.status_code == 401

    def test_malformed_bearer_returns_401(self, monkeypatch):
        """'Token op-tok' (not Bearer scheme) → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/approve",
            headers={"Authorization": "Token op-tok"},
        )
        assert r.status_code == 401

    def test_unset_token_allows_request(self, monkeypatch):
        """Default-open: MAESTRO_API_TOKEN unset → approve endpoint accessible (not 401)."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post("/proposals/1/approve")
        assert r.status_code != 401, (
            "Default-open posture: no token configured → must not return 401"
        )

    def test_unset_token_with_arbitrary_header_still_passes(self, monkeypatch):
        """Default-open: any Authorization value is accepted when token unconfigured."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post(
            "/proposals/1/approve",
            headers={"Authorization": "Bearer anything"},
        )
        assert r.status_code != 401


class TestOperatorAuthRejectProposal:
    """POST /proposals/{id}/reject is now operator-gated (Step 5 H1)."""

    def test_correct_token_passes_auth(self, monkeypatch):
        """Correct Bearer token → auth guard passes; endpoint responds (non-401)."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/reject",
            headers={"Authorization": "Bearer op-tok"},
        )
        assert r.status_code != 401, (
            f"Correct token must not be rejected by auth. Got {r.status_code}"
        )

    def test_missing_token_returns_401(self, monkeypatch):
        """No Authorization header when token is configured → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post("/proposals/1/reject")
        assert r.status_code == 401

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/reject",
            headers={"Authorization": "Bearer wrong-tok"},
        )
        assert r.status_code == 401

    def test_malformed_bearer_returns_401(self, monkeypatch):
        """Non-Bearer scheme → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/reject",
            headers={"Authorization": "Token op-tok"},
        )
        assert r.status_code == 401

    def test_unset_token_allows_request(self, monkeypatch):
        """Default-open: MAESTRO_API_TOKEN unset → reject endpoint accessible (not 401)."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post("/proposals/1/reject")
        assert r.status_code != 401, (
            "Default-open posture: no token configured → must not return 401"
        )

    def test_unset_token_with_arbitrary_header_still_passes(self, monkeypatch):
        """Default-open: any Authorization value accepted when token unconfigured."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post(
            "/proposals/1/reject",
            headers={"Authorization": "Bearer anything"},
        )
        assert r.status_code != 401


class TestOperatorAuthRollbackProposal:
    """POST /proposals/{id}/rollback is now operator-gated (Step 5 H1)."""

    def test_correct_token_passes_auth(self, monkeypatch):
        """Correct Bearer token → auth guard passes; endpoint responds (non-401)."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/rollback",
            headers={"Authorization": "Bearer op-tok"},
        )
        assert r.status_code != 401, (
            f"Correct token must not be rejected by auth. Got {r.status_code}"
        )

    def test_missing_token_returns_401(self, monkeypatch):
        """No Authorization header when token is configured → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post("/proposals/1/rollback")
        assert r.status_code == 401

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/rollback",
            headers={"Authorization": "Bearer wrong-tok"},
        )
        assert r.status_code == 401

    def test_malformed_bearer_returns_401(self, monkeypatch):
        """Non-Bearer scheme → 401."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/rollback",
            headers={"Authorization": "Token op-tok"},
        )
        assert r.status_code == 401

    def test_unset_token_allows_request(self, monkeypatch):
        """Default-open: MAESTRO_API_TOKEN unset → rollback endpoint accessible (not 401)."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post("/proposals/1/rollback")
        assert r.status_code != 401, (
            "Default-open posture: no token configured → must not return 401"
        )

    def test_force_param_does_not_bypass_auth(self, monkeypatch):
        """force=True query param must not bypass the operator-auth guard."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post("/proposals/1/rollback?force=true")
        assert r.status_code == 401, (
            "force=True must not grant access — auth guard fires before query params matter"
        )

    def test_force_param_with_correct_token_passes(self, monkeypatch):
        """force=True with correct token → auth passes (force param is not auth)."""
        client = _build_fresh_app(monkeypatch, api_token="op-tok")
        r = client.post(
            "/proposals/1/rollback?force=true",
            headers={"Authorization": "Bearer op-tok"},
        )
        assert r.status_code != 401

    def test_unset_token_with_arbitrary_header_still_passes(self, monkeypatch):
        """Default-open: any Authorization value accepted when token unconfigured."""
        client = _build_fresh_app(monkeypatch, api_token=None)
        r = client.post(
            "/proposals/1/rollback",
            headers={"Authorization": "Bearer anything"},
        )
        assert r.status_code != 401


# ============================================================================ #
# OperatorAuth — U-03: POST /modules/{module_id}/converse
#
# Unlike approve/reject/rollback, converse's registry lookup succeeds for
# module_id=1 (via `_FakeAgent`, injected as `converse_agent`), so a correctly
# authenticated request reaches business logic and returns a real 200 rather
# than only "not 401" — matching this unit's spec.
# ============================================================================ #

_CONVERSE_BODY = {"message": "what happened last time?", "allow_invoke": False}


class TestOperatorAuthConverse:
    """POST /modules/{module_id}/converse is operator-gated (U-03 — invokes LLM compute)."""

    def test_correct_token_returns_200(self, monkeypatch):
        """Correct Bearer token → auth guard passes; converse responds 200."""
        client = _build_fresh_app(
            monkeypatch, api_token="op-tok", converse_agent=_FakeAgent(),
        )
        r = client.post(
            "/modules/1/converse",
            json=_CONVERSE_BODY,
            headers={"Authorization": "Bearer op-tok"},
        )
        assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"

    def test_missing_token_returns_401(self, monkeypatch):
        """No Authorization header when token is configured → 401 before any db/registry call."""
        client = _build_fresh_app(
            monkeypatch, api_token="op-tok", converse_agent=_FakeAgent(),
        )
        r = client.post("/modules/1/converse", json=_CONVERSE_BODY)
        assert r.status_code == 401, f"Expected 401, got {r.status_code}"

    def test_wrong_token_returns_401(self, monkeypatch):
        """Wrong token → 401."""
        client = _build_fresh_app(
            monkeypatch, api_token="op-tok", converse_agent=_FakeAgent(),
        )
        r = client.post(
            "/modules/1/converse",
            json=_CONVERSE_BODY,
            headers={"Authorization": "Bearer wrong-tok"},
        )
        assert r.status_code == 401

    def test_malformed_bearer_returns_401(self, monkeypatch):
        """'Token op-tok' (not Bearer scheme) → 401."""
        client = _build_fresh_app(
            monkeypatch, api_token="op-tok", converse_agent=_FakeAgent(),
        )
        r = client.post(
            "/modules/1/converse",
            json=_CONVERSE_BODY,
            headers={"Authorization": "Token op-tok"},
        )
        assert r.status_code == 401

    def test_unset_token_allows_request(self, monkeypatch):
        """Default-open: MAESTRO_API_TOKEN unset → converse endpoint accessible, 200."""
        client = _build_fresh_app(
            monkeypatch, api_token=None, converse_agent=_FakeAgent(),
        )
        r = client.post("/modules/1/converse", json=_CONVERSE_BODY)
        assert r.status_code == 200, (
            f"Default-open posture: no token configured → must not return 401, got {r.status_code}"
        )

    def test_unset_token_with_arbitrary_header_still_passes(self, monkeypatch):
        """Default-open: any Authorization value is accepted when token unconfigured."""
        client = _build_fresh_app(
            monkeypatch, api_token=None, converse_agent=_FakeAgent(),
        )
        r = client.post(
            "/modules/1/converse",
            json=_CONVERSE_BODY,
            headers={"Authorization": "Bearer anything"},
        )
        assert r.status_code == 200
