"""H-01 — the host must serve CORS headers to a browser origin, INCLUDING on
error/500 responses.

Why this exists: curl and the FastAPI TestClient ignore CORS, so the missing
middleware only ever bit a real browser — every cross-origin fetch from the
console (:3000 -> :8002) surfaced as an opaque "NetworkError". The subtle half
is the 500 case: Starlette's ServerErrorMiddleware sits outside user middleware,
so an unhandled-exception 500 is emitted beyond CORSMiddleware's reach and
carries no `Access-Control-Allow-Origin` — the browser then reports the real
error as a NetworkError too. app.py nests a catch-all middleware inside CORS so
even a 500 is CORS-decorated.

These tests assert ACAO on (1) a browser-origin GET, (2) a mutating-route
preflight, (3) a 500 error response, and (4) that the allowlist is
env-configurable via MAESTRO_CORS_ORIGINS.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EventHub

ORIGIN = "http://localhost:3000"


class _FakeRegistry:
    """Minimal AgentRegistry stand-in — /health only needs load() + len()."""

    def load(self) -> None:  # called once in lifespan startup
        return None

    def __len__(self) -> int:
        return 0

    def get(self, module_id):  # pragma: no cover — unused by these routes
        return None


def _build_client(env_origins: str | None = None, monkeypatch=None) -> TestClient:
    if env_origins is not None:
        monkeypatch.setenv("MAESTRO_CORS_ORIGINS", env_origins)
    elif monkeypatch is not None:
        monkeypatch.delenv("MAESTRO_CORS_ORIGINS", raising=False)

    deps = HostDeps(db=object(), registry=_FakeRegistry(), hub=EventHub())
    app = create_app(deps)

    # A route that raises so we can exercise the unhandled-500 path. Added on the
    # real app (inside the middleware stack) rather than mocked.
    async def _boom():
        raise RuntimeError("kaboom")

    app.add_api_route("/_cors_boom", _boom, methods=["GET"])

    return TestClient(app, raise_server_exceptions=False)


def test_cors_header_on_browser_origin_get(monkeypatch):
    client = _build_client(monkeypatch=monkeypatch)
    resp = client.get("/health", headers={"Origin": ORIGIN})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == ORIGIN


def test_cors_header_on_mutating_preflight(monkeypatch):
    client = _build_client(monkeypatch=monkeypatch)
    # A CORS preflight for a mutating route (approve is a POST). CORSMiddleware
    # answers the preflight directly; the route itself need not run.
    resp = client.options(
        "/proposals/1/approve",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == ORIGIN
    allowed = resp.headers.get("access-control-allow-methods", "")
    assert "POST" in allowed or "*" in allowed


def test_cors_header_rides_a_500_error(monkeypatch):
    """The critical case — a header-less 500 reads as a NetworkError in-browser."""
    client = _build_client(monkeypatch=monkeypatch)
    resp = client.get("/_cors_boom", headers={"Origin": ORIGIN})
    assert resp.status_code == 500
    assert resp.headers.get("access-control-allow-origin") == ORIGIN


def test_empty_origins_disables_cors_with_warning(monkeypatch, caplog):
    """A blank MAESTRO_CORS_ORIGINS fails closed (no ACAO) but logs a warning so
    the misconfiguration is discoverable rather than a silent NetworkError."""
    import logging

    with caplog.at_level(logging.WARNING):
        client = _build_client(env_origins="   ,  ,", monkeypatch=monkeypatch)

    resp = client.get("/health", headers={"Origin": ORIGIN})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") is None
    assert any("MAESTRO_CORS_ORIGINS is empty" in r.message for r in caplog.records)


def test_origin_allowlist_is_env_configurable(monkeypatch):
    other = "https://console.example.com"
    client = _build_client(env_origins=other, monkeypatch=monkeypatch)

    # The configured origin is allowed...
    ok = client.get("/health", headers={"Origin": other})
    assert ok.headers.get("access-control-allow-origin") == other

    # ...and the default localhost origin, no longer in the list, is not echoed.
    denied = client.get("/health", headers={"Origin": ORIGIN})
    assert denied.headers.get("access-control-allow-origin") != ORIGIN
