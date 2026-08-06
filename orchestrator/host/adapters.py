"""Adapter factory — build the right `EngineAdapter` for a Module (DESIGN.md §4.1).

This is the ONLY place in the host that imports a concrete adapter
(`WindmillAdapter`). The agent and the router stay engine-blind: they depend
only on `adapters.base.EngineAdapter`. The factory maps a Module's
`engine_adapter` name -> a concrete adapter instance, resolving the engine
credential from the Module's `secret_handle` via the injected `SecretStore`
(§4.3: token resolved here, passed into the adapter, never logged).

Adapters are cached per (engine, base_url, workspace, token-handle) so many
Modules on the same Windmill workspace share one `httpx.AsyncClient` /
poll cursor instead of each opening its own connection pool.
"""

from __future__ import annotations

import logging
import os
import pathlib
import sys

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import EngineAdapter  # noqa: E402
from adapters.windmill import WindmillAdapter, WindmillConfig  # noqa: E402

from .secrets import SecretStore  # noqa: E402

log = logging.getLogger(__name__)


class UnknownEngine(Exception):
    """A Module references an engine_adapter the host has no factory for."""


# Per-engine default env var for the token when a Module has no secret_handle
# (dev convenience — production Modules should carry an explicit handle).
_DEFAULT_TOKEN_VAR = {
    "windmill": "WINDMILL_TOKEN",
}


class AdapterFactory:
    """Builds + caches engine adapters for Modules.

    Injected with a `SecretStore` so the token-resolution path is testable with
    a fake store and the host never inlines a credential.
    """

    def __init__(self, secrets: SecretStore):
        self._secrets = secrets
        # cache key -> adapter; shared across Modules on the same engine target.
        self._cache: dict[tuple, EngineAdapter] = {}

    def for_module(self, module: dict, *, cache: bool = True) -> EngineAdapter:
        """Return an `EngineAdapter` for `module` (cached per engine target).

        `cache=False` builds a fresh, UNcached adapter the CALLER owns and must
        close. Used by the control plane's discovery path (U-13a), where the
        workspace comes from an arbitrary query param: caching those would let
        every distinct `?workspace=` value grow the cache (and its open httpx
        pool) without bound.
        """
        engine = (module.get("engine_adapter") or "").lower()
        if engine == "windmill":
            return self._windmill(module, cache=cache)
        raise UnknownEngine(
            f"no adapter factory for engine_adapter={engine!r} "
            f"(module {module.get('name')!r})"
        )

    # ----- per-engine builders -------------------------------------------- #
    def _windmill(self, module: dict, *, cache: bool = True) -> EngineAdapter:
        base_url = os.environ.get("WINDMILL_BASE_URL", "http://windmill:8000").rstrip("/")
        # Workspace is a first-class per-Module attribute (migration 010): each
        # Module's adapter resolves through its OWN engine_workspace. The global
        # env var is only the default for rows that never set one (NULL).
        workspace = module.get("engine_workspace") or os.environ.get(
            "WINDMILL_WORKSPACE", "ironman"
        )

        # Token: prefer the Module's explicit handle; else the engine default var.
        handle = module.get("secret_handle") or _DEFAULT_TOKEN_VAR["windmill"]
        token = self._secrets.resolve(handle)

        cfg = WindmillConfig(base_url=base_url, workspace=workspace, token=token)
        if not cache:
            # Caller-owned throwaway (discovery) — never enters the cache.
            return WindmillAdapter(cfg)

        # Cache key intentionally uses the HANDLE, not the token value, so the
        # secret never lands in an in-memory key we might log.
        key = ("windmill", base_url, workspace, handle)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        adapter = WindmillAdapter(cfg)
        self._cache[key] = adapter
        log.info(
            "[adapters] built windmill adapter base=%s workspace=%s (handle=%s)",
            base_url, workspace, handle,
        )
        return adapter

    async def aclose(self) -> None:
        """Close every cached adapter's underlying client on shutdown."""
        for adapter in self._cache.values():
            close = getattr(adapter, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception as e:  # noqa: BLE001 — shutdown best-effort
                    log.warning("[adapters] aclose failed: %s", type(e).__name__)
        self._cache.clear()
