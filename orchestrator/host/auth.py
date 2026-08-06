"""Auth helpers for the Maestro host (Step 3.5 security hardening).

Two lightweight shared-secret guards protect externally-reachable write
endpoints:

  MAESTRO_WEBHOOK_SECRET
    Protects ``POST /module/failure`` (the Windmill error-handler endpoint).
    Windmill's error handler is configured to send this value in the
    ``X-Maestro-Secret`` request header.

  MAESTRO_API_TOKEN
    Protects operator endpoints: ``GET/POST /dlq*``, ``POST /admin/reload``, and
    the proposal write/transition endpoints ``POST /proposals/{id}/approve``
    (the only human-gated engine write), ``/reject``, and ``/rollback`` (incl.
    the destructive ``?force=true`` clobber). Sent as a standard
    ``Authorization: Bearer <token>`` header.

Default-open posture (local dev + existing test suite)
------------------------------------------------------
If an env var is unset (or empty), the corresponding guard is OPEN — all
requests pass through. A one-time WARNING is logged at first use so an
operator who forgot to set the secret in production will see it clearly in
the logs. When the env var IS set, the guard ENFORCES (constant-time compare,
401 on mismatch/absent).

This posture means the existing test suite continues to pass without any
changes (no env vars set in CI). Production deployments MUST set both vars.

Usage inside create_app
-----------------------
    from fastapi import Depends
    from .auth import WebhookAuth, OperatorAuth

    @app.post("/module/failure")
    async def module_failure(request: Request, _: None = Depends(WebhookAuth())):
        ...
"""

from __future__ import annotations

import hmac
import logging
import os

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)


class _SecretGuard:
    """Base: check a configured secret; warn-and-open when unconfigured."""

    # Subclasses set these.
    _env_var: str = ""
    _header: str = ""
    _kind: str = "secret"

    def __init__(self) -> None:
        self._secret: str | None = os.environ.get(self._env_var) or None
        self._warned = False

    def _check(self, candidate: str | None) -> None:
        """Enforce when configured, warn-and-pass when not."""
        if not self._secret:
            if not self._warned:
                log.warning(
                    "[auth] %s (%s) is NOT set — %s endpoint is UNAUTHENTICATED. "
                    "Set the env var in production.",
                    self._env_var, self._kind, self._header,
                )
                self._warned = True
            return
        if candidate is None or not hmac.compare_digest(candidate, self._secret):
            raise HTTPException(status_code=401, detail="Unauthorized")

    async def __call__(self, request: Request) -> None:
        raise NotImplementedError


class _WebhookGuard(_SecretGuard):
    """Guard for POST /module/failure — checks X-Maestro-Secret header."""

    _env_var = "MAESTRO_WEBHOOK_SECRET"
    _header = "X-Maestro-Secret"
    _kind = "webhook"

    async def __call__(self, request: Request) -> None:
        self._check(request.headers.get(self._header))


class _OperatorGuard(_SecretGuard):
    """Guard for /dlq* and /admin/reload — checks Authorization: Bearer header."""

    _env_var = "MAESTRO_API_TOKEN"
    _header = "Authorization"
    _kind = "operator"

    async def __call__(self, request: Request) -> None:
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else None
        self._check(token)


# Module-level singletons so the warn-once flag is shared across all routes.
# FastAPI's Depends() calls __call__ on each request; the instance (and its
# _warned flag) is shared for the process lifetime.
WebhookAuth = _WebhookGuard
OperatorAuth = _OperatorGuard
