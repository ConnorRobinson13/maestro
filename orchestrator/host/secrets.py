"""Secret resolution — handle -> token, never inlined or logged (DESIGN.md §4.3).

A Module row carries a `secret_handle` (TEXT) — never a raw token. The host
resolves that handle to the engine credential through this one seam. For the
MVP the "store" is the process environment: a handle names an env var that
holds the token (default: a per-engine fallback var). Future backends (AWS
Secrets Manager, Vault, the engine's own secret store) implement the same
`SecretStore` interface and the host swaps them in without touching callers.

Hard rule: a resolved secret is returned to the immediate caller (the adapter
factory) and never written to a log line, an event row, or an error string.
The `SecretStore` interface deliberately exposes no "list/dump" surface.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod


class SecretError(Exception):
    """A required secret handle could not be resolved.

    The message names the HANDLE, never the value — safe to log/surface.
    """


class SecretStore(ABC):
    """Resolve a secret handle to its value. No bulk/list surface by design."""

    @abstractmethod
    def resolve(self, handle: str) -> str:
        """Return the secret value for `handle`, or raise `SecretError`."""

    def resolve_optional(self, handle: str | None) -> str | None:
        """Resolve a handle that may be absent; returns None for a falsy handle."""
        if not handle:
            return None
        return self.resolve(handle)


class EnvSecretStore(SecretStore):
    """MVP store: a handle is the NAME of an environment variable.

    Example: a Module with `secret_handle = "WINDMILL_TOKEN_PROD"` resolves to
    `os.environ["WINDMILL_TOKEN_PROD"]`. A Module with no handle falls back to
    the engine default var the host was started with (see `adapters.py`).
    The value is never echoed; only the handle name appears in errors.
    """

    def resolve(self, handle: str) -> str:
        if not handle:
            raise SecretError("empty secret handle")
        val = os.environ.get(handle)
        if not val:
            raise SecretError(f"secret handle {handle!r} is not set in the environment")
        return val
