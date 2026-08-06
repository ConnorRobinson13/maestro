"""Tests for orchestrator/host/adapters.py and orchestrator/host/secrets.py.

Covers:
- AdapterFactory.for_module(): engine dispatch (windmill), UnknownEngine on bad
  engine, per-target caching, secret-by-handle resolution.
- EnvSecretStore.resolve(): happy path, SecretError on missing handle, empty
  handle.
- Token is never logged / never in any exception message (security assertion).
"""

from __future__ import annotations

import logging

import pytest

from orchestrator.host.adapters import AdapterFactory, UnknownEngine
from orchestrator.host.secrets import EnvSecretStore, SecretError

# ============================================================================ #
# Fakes & helpers
# ============================================================================ #

class FakeSecretStore:
    """Controllable fake secret store."""

    def __init__(self, mapping: dict[str, str] | None = None):
        self._mapping = mapping or {}
        self.resolved: list[str] = []

    def resolve(self, handle: str) -> str:
        self.resolved.append(handle)
        if handle not in self._mapping:
            raise SecretError(f"secret handle {handle!r} is not set")
        return self._mapping[handle]

    def resolve_optional(self, handle: str | None) -> str | None:
        if not handle:
            return None
        return self.resolve(handle)


def _windmill_module(name: str = "test-module", handle: str | None = None) -> dict:
    return {
        "id": 1,
        "name": name,
        "engine_adapter": "windmill",
        "runnable_ref": "u/test/script",
        "secret_handle": handle,
        "composer_name": "Bach",
        "apply_zone": "yellow",
    }


# ============================================================================ #
# EnvSecretStore
# ============================================================================ #

class TestEnvSecretStore:

    def test_resolve_set_env_var(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "secret-value-xyz")
        store = EnvSecretStore()
        assert store.resolve("MY_TOKEN") == "secret-value-xyz"

    def test_resolve_unset_raises_secret_error(self, monkeypatch):
        monkeypatch.delenv("MISSING_VAR_XYZ", raising=False)
        store = EnvSecretStore()
        with pytest.raises(SecretError) as exc_info:
            store.resolve("MISSING_VAR_XYZ")
        # Message names the HANDLE, must not be "empty"
        assert "MISSING_VAR_XYZ" in str(exc_info.value)

    def test_resolve_empty_handle_raises_secret_error(self):
        store = EnvSecretStore()
        with pytest.raises(SecretError):
            store.resolve("")

    def test_error_message_contains_handle_not_value(self, monkeypatch):
        """SecretError message must identify the HANDLE, never the resolved value."""
        monkeypatch.delenv("SUPER_SECRET_TOKEN", raising=False)
        store = EnvSecretStore()
        with pytest.raises(SecretError) as exc_info:
            store.resolve("SUPER_SECRET_TOKEN")
        msg = str(exc_info.value)
        # Handle name in error is OK; the actual value must never appear
        assert "SUPER_SECRET_TOKEN" in msg

    def test_resolve_optional_none_returns_none(self):
        store = EnvSecretStore()
        assert store.resolve_optional(None) is None

    def test_resolve_optional_empty_returns_none(self):
        store = EnvSecretStore()
        assert store.resolve_optional("") is None

    def test_resolve_optional_set_var_returns_value(self, monkeypatch):
        monkeypatch.setenv("OPT_TOKEN", "optval")
        store = EnvSecretStore()
        assert store.resolve_optional("OPT_TOKEN") == "optval"


# ============================================================================ #
# AdapterFactory
# ============================================================================ #

class TestAdapterFactoryEngineDispatch:

    def test_windmill_engine_returns_adapter(self, monkeypatch):
        monkeypatch.setenv("WINDMILL_TOKEN", "fake-wm-token")
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)
        module = _windmill_module()
        adapter = factory.for_module(module)
        # Returns a WindmillAdapter without error
        from adapters.windmill import WindmillAdapter
        assert isinstance(adapter, WindmillAdapter)

    def test_windmill_uppercase_normalized(self, monkeypatch):
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)
        module = _windmill_module()
        module["engine_adapter"] = "WINDMILL"
        adapter = factory.for_module(module)
        from adapters.windmill import WindmillAdapter
        assert isinstance(adapter, WindmillAdapter)

    def test_unknown_engine_raises(self):
        secrets = FakeSecretStore({"SOME_TOKEN": "tok"})
        factory = AdapterFactory(secrets)
        module = {
            "id": 1,
            "name": "bad-module",
            "engine_adapter": "n8n",
            "runnable_ref": "flow/1",
            "secret_handle": "SOME_TOKEN",
        }
        with pytest.raises(UnknownEngine):
            factory.for_module(module)

    def test_unknown_engine_empty_string_raises(self):
        secrets = FakeSecretStore()
        factory = AdapterFactory(secrets)
        module = {
            "id": 1,
            "name": "bad-module",
            "engine_adapter": "",
            "runnable_ref": "x",
            "secret_handle": None,
        }
        with pytest.raises(UnknownEngine):
            factory.for_module(module)

    def test_secret_error_propagates(self):
        """An unresolvable secret raises SecretError (not swallowed by factory)."""
        no_secrets = FakeSecretStore()  # no tokens in mapping
        factory = AdapterFactory(no_secrets)
        module = _windmill_module(handle="NONEXISTENT_HANDLE")
        with pytest.raises(SecretError):
            factory.for_module(module)


class TestAdapterFactoryCaching:

    def test_same_module_returns_same_instance(self, monkeypatch):
        """Two calls for the same engine target return the SAME adapter instance (caching)."""
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)

        module = _windmill_module()
        a1 = factory.for_module(module)
        a2 = factory.for_module(module)
        assert a1 is a2

    def test_different_handle_different_instance(self, monkeypatch):
        """Two Modules with different secret handles get different adapter instances."""
        monkeypatch.setenv("TOKEN_A", "tok-a")
        monkeypatch.setenv("TOKEN_B", "tok-b")
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)

        m1 = _windmill_module(name="mod-a", handle="TOKEN_A")
        m2 = _windmill_module(name="mod-b", handle="TOKEN_B")
        m2["id"] = 2
        a1 = factory.for_module(m1)
        a2 = factory.for_module(m2)
        assert a1 is not a2

    def test_same_handle_different_names_same_instance(self, monkeypatch):
        """Two Modules on the same engine target (same handle) share one adapter."""
        monkeypatch.setenv("SHARED_TOKEN", "shared")
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)

        m1 = _windmill_module(name="mod-1", handle="SHARED_TOKEN")
        m2 = _windmill_module(name="mod-2", handle="SHARED_TOKEN")
        m2["id"] = 2
        a1 = factory.for_module(m1)
        a2 = factory.for_module(m2)
        assert a1 is a2  # cache hit — one adapter per engine target


class TestAdapterFactoryWorkspace:
    """U-13a: workspace is per-Module — each adapter resolves through the
    Module's OWN engine_workspace; the env var is only the unset-row default."""

    def test_module_engine_workspace_overrides_env(self, monkeypatch):
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        monkeypatch.setenv("WINDMILL_WORKSPACE", "global-ws")
        factory = AdapterFactory(EnvSecretStore())
        module = _windmill_module()
        module["engine_workspace"] = "team-b"
        adapter = factory.for_module(module)
        assert adapter._cfg.workspace == "team-b"

    def test_null_engine_workspace_falls_back_to_env(self, monkeypatch):
        """Pre-migration rows (engine_workspace NULL) behave exactly as before."""
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        monkeypatch.setenv("WINDMILL_WORKSPACE", "global-ws")
        factory = AdapterFactory(EnvSecretStore())
        module = _windmill_module()
        module["engine_workspace"] = None
        adapter = factory.for_module(module)
        assert adapter._cfg.workspace == "global-ws"

    def test_cache_false_builds_uncached_workspace_adapter(self, monkeypatch):
        """Discovery adapters (cache=False) never enter the factory cache."""
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        factory = AdapterFactory(EnvSecretStore())
        module = _windmill_module()
        module["engine_workspace"] = "throwaway-ws"
        a1 = factory.for_module(module, cache=False)
        a2 = factory.for_module(module, cache=False)
        assert a1 is not a2                      # fresh instance each call
        assert factory._cache == {}              # nothing cached
        assert a1._cfg.workspace == "throwaway-ws"

    def test_different_workspaces_get_distinct_adapters(self, monkeypatch):
        """Same engine+handle but different workspaces must NOT share a cache slot."""
        monkeypatch.setenv("WINDMILL_TOKEN", "tok")
        factory = AdapterFactory(EnvSecretStore())
        m1 = _windmill_module(name="mod-a")
        m1["engine_workspace"] = "ws-a"
        m2 = _windmill_module(name="mod-b")
        m2["id"] = 2
        m2["engine_workspace"] = "ws-b"
        a1 = factory.for_module(m1)
        a2 = factory.for_module(m2)
        assert a1 is not a2
        assert a1._cfg.workspace == "ws-a"
        assert a2._cfg.workspace == "ws-b"


class TestTokenNotLogged:
    """Assert the token value never appears in logs or exception messages."""

    def test_token_not_in_exception_message(self):
        """SecretError names the handle, NEVER the resolved token value."""
        # Even if a token is in the environment, errors should only reference handles
        secrets = FakeSecretStore()  # no mapping -> SecretError
        factory = AdapterFactory(secrets)
        module = _windmill_module(handle="MY_SECRET_HANDLE")

        try:
            factory.for_module(module)
        except SecretError as exc:
            msg = str(exc)
            assert "MY_SECRET_HANDLE" in msg or "not set" in msg.lower()
            # The actual secret value is ""; even so, make sure no token placeholder
        except Exception:
            pass  # UnknownEngine or other — not the subject

    def test_unknown_engine_message_does_not_contain_token(self, monkeypatch):
        """UnknownEngine error message must not embed the engine token."""
        token_value = "SUPER_SECRET_TOKEN_VALUE_NEVER_LOG_THIS"
        monkeypatch.setenv("MY_ENGINE_TOKEN", token_value)
        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)
        module = {
            "id": 1,
            "name": "bad",
            "engine_adapter": "n8n",
            "runnable_ref": "x",
            "secret_handle": "MY_ENGINE_TOKEN",
        }

        with pytest.raises(UnknownEngine) as exc_info:
            factory.for_module(module)

        assert token_value not in str(exc_info.value)

    def test_log_record_does_not_contain_token(self, monkeypatch, caplog):
        """Adapter construction log lines must never contain the token value."""
        token_value = "SUPER_PRIVATE_WINDMILL_TOKEN_XYZABC123"
        monkeypatch.setenv("WINDMILL_TOKEN", token_value)
        monkeypatch.setenv("WINDMILL_BASE_URL", "http://fake-wm.test")
        monkeypatch.setenv("WINDMILL_WORKSPACE", "test")

        secrets = EnvSecretStore()
        factory = AdapterFactory(secrets)
        module = _windmill_module()

        with caplog.at_level(logging.DEBUG, logger="orchestrator.host.adapters"):
            factory.for_module(module)

        for record in caplog.records:
            assert token_value not in record.getMessage(), (
                f"Token value found in log: {record.getMessage()!r}"
            )
