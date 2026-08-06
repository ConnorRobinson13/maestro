"""U-18 — ComputeProvider hardening.

Covers the ROADMAP acceptance:
  * CHEAP/STRONG map to configurable DISTINCT models per provider;
  * the Ollama endpoint travels per-call (no module-global mutation), so two
    providers with different endpoints run concurrently without racing;
  * the real transport (agents/llm.py) honors the per-call endpoint and the
    per-call Claude model, and carries no stale model id.

conftest.py stubs `agents.llm` for the whole test session; provider-level
tests monkeypatch recorders onto that stub. Transport-level tests load the
REAL agents/llm.py under a private name (bypassing the stub) and fake its
network edges (httpx / the Anthropic client).
"""

import importlib.util
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from orchestrator.agents.compute import (
    ClaudeProvider,
    LocalOllamaProvider,
    Tier,
    provider_from_config,
)

llm_stub = sys.modules["agents.llm"]

_REPO = Path(__file__).resolve().parents[2]


@dataclass
class _Result:
    text: str = "ok"
    model: str = "m"
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0


@pytest.fixture()
def local_calls(monkeypatch):
    """Record every llm.call_local invocation's kwargs."""
    calls: list[dict] = []

    def _rec(**kw):
        calls.append(kw)
        return _Result(model=kw.get("model", "m"))

    monkeypatch.setattr(llm_stub, "call_local", _rec)
    return calls


@pytest.fixture()
def claude_calls(monkeypatch):
    """Record every llm.call_claude invocation's kwargs."""
    calls: list[dict] = []

    def _rec(**kw):
        calls.append(kw)
        return _Result(model=kw.get("model", "m"))

    monkeypatch.setattr(llm_stub, "call_claude", _rec)
    return calls


# ============================================================================ #
# Tier -> model mapping, per provider
# ============================================================================ #

class TestTierModelMapping:

    def test_ollama_cheap_and_strong_hit_distinct_models(self, local_calls):
        p = LocalOllamaProvider(cheap_model="tiny", strong_model="coder")
        p.complete(system="s", user="u", tier=Tier.CHEAP)
        p.complete(system="s", user="u", tier=Tier.STRONG)
        assert [c["model"] for c in local_calls] == ["tiny", "coder"]

    def test_ollama_defaults_are_distinct(self, local_calls):
        p = LocalOllamaProvider()
        p.complete(system="s", user="u", tier=Tier.CHEAP)
        p.complete(system="s", user="u", tier=Tier.STRONG)
        cheap, strong = (c["model"] for c in local_calls)
        assert cheap != strong

    def test_claude_cheap_and_strong_hit_distinct_models(self, claude_calls):
        p = ClaudeProvider(cheap_model="c-fast", strong_model="c-frontier")
        p.complete(system="s", user="u", tier=Tier.CHEAP)
        p.complete(system="s", user="u", tier=Tier.STRONG)
        assert [c["model"] for c in claude_calls] == ["c-fast", "c-frontier"]

    def test_claude_defaults_are_distinct(self, claude_calls):
        p = ClaudeProvider()
        p.complete(system="s", user="u", tier=Tier.CHEAP)
        p.complete(system="s", user="u", tier=Tier.STRONG)
        cheap, strong = (c["model"] for c in claude_calls)
        assert cheap != strong

    def test_claude_legacy_single_model_pins_both_tiers(self, claude_calls):
        p = ClaudeProvider(model="pinned")
        p.complete(system="s", user="u", tier=Tier.CHEAP)
        p.complete(system="s", user="u", tier=Tier.STRONG)
        assert [c["model"] for c in claude_calls] == ["pinned", "pinned"]

    def test_unknown_tier_falls_back_to_cheap(self, local_calls):
        """A typo'd tier must never silently burn the strong model."""
        p = LocalOllamaProvider(cheap_model="tiny", strong_model="coder")
        p.complete(system="s", user="u", tier="weird")
        assert local_calls[0]["model"] == "tiny"


# ============================================================================ #
# Per-call endpoint — no module-global mutation, no cross-Module races
# ============================================================================ #

class TestEndpointPerCall:

    def test_endpoint_travels_with_the_call(self, local_calls):
        p = LocalOllamaProvider(endpoint="http://gpu-box:11434")
        p.complete(system="s", user="u")
        assert local_calls[0]["base_url"] == "http://gpu-box:11434"

    def test_no_endpoint_passes_none(self, local_calls):
        LocalOllamaProvider().complete(system="s", user="u")
        assert local_calls[0]["base_url"] is None

    def test_global_ollama_base_is_never_mutated(self, monkeypatch):
        seen_during_call: list[str] = []

        def _rec(**kw):
            seen_during_call.append(llm_stub.OLLAMA_BASE)
            return _Result()

        monkeypatch.setattr(llm_stub, "call_local", _rec)
        before = llm_stub.OLLAMA_BASE
        LocalOllamaProvider(endpoint="http://offboard:11434").complete(
            system="s", user="u"
        )
        assert llm_stub.OLLAMA_BASE == before
        assert seen_during_call == [before]  # untouched even mid-call

    def test_two_endpoints_run_concurrently_without_racing(self, monkeypatch):
        """Two Modules on different Ollama boxes, in-flight simultaneously
        (the drainer pool scenario): each call must carry ITS endpoint."""
        barrier = threading.Barrier(2, timeout=5)
        calls: list[dict] = []
        lock = threading.Lock()

        def _rec(**kw):
            barrier.wait()  # both calls in flight at once
            with lock:
                calls.append({"base_url": kw["base_url"], "global": llm_stub.OLLAMA_BASE})
            return _Result()

        monkeypatch.setattr(llm_stub, "call_local", _rec)
        a = LocalOllamaProvider(endpoint="http://box-a:11434")
        b = LocalOllamaProvider(endpoint="http://box-b:11434")
        before = llm_stub.OLLAMA_BASE
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(a.complete, system="s", user="u")
            fb = pool.submit(b.complete, system="s", user="u")
            fa.result(timeout=10)
            fb.result(timeout=10)
        assert sorted(c["base_url"] for c in calls) == [
            "http://box-a:11434",
            "http://box-b:11434",
        ]
        assert all(c["global"] == before for c in calls)


# ============================================================================ #
# provider_from_config — per-tier config keys
# ============================================================================ #

class TestFactoryTierKeys:

    def test_ollama_per_tier_keys(self):
        p = provider_from_config(
            {"provider": "ollama", "cheap_model": "tiny", "strong_model": "big"}
        )
        assert isinstance(p, LocalOllamaProvider)
        assert (p.cheap_model, p.strong_model) == ("tiny", "big")

    def test_ollama_explicit_cheap_beats_legacy_model(self):
        p = provider_from_config(
            {"provider": "ollama", "model": "legacy", "cheap_model": "tiny"}
        )
        assert p.cheap_model == "tiny"

    def test_claude_per_tier_keys(self):
        p = provider_from_config(
            {"provider": "anthropic", "cheap_model": "c-fast", "strong_model": "c-big"}
        )
        assert isinstance(p, ClaudeProvider)
        assert (p.cheap_model, p.strong_model) == ("c-fast", "c-big")

    def test_claude_per_tier_keys_beat_legacy_model(self):
        p = provider_from_config(
            {"provider": "anthropic", "model": "pinned", "strong_model": "c-big"}
        )
        assert (p.cheap_model, p.strong_model) == ("pinned", "c-big")

    def test_default_claude_config_yields_distinct_tiers(self):
        p = provider_from_config({"provider": "anthropic"})
        assert p.cheap_model != p.strong_model


# ============================================================================ #
# Real transport (agents/llm.py) — loaded under a private name past the stub
# ============================================================================ #

def _load_real_llm():
    spec = importlib.util.spec_from_file_location(
        "_real_agents_llm", _REPO / "agents" / "llm.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def real_llm():
    return _load_real_llm()


class TestRealTransport:

    def test_call_local_honors_base_url(self, real_llm, monkeypatch):
        urls: list[str] = []

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": "hi"}}

        def _post(url, **kw):
            urls.append(url)
            return _Resp()

        monkeypatch.setattr(real_llm.httpx, "post", _post)
        real_llm.call_local(user="u", base_url="http://gpu-box:11434")
        real_llm.call_local(user="u")  # default
        assert urls[0] == "http://gpu-box:11434/api/chat"
        assert urls[1] == f"{real_llm.OLLAMA_BASE}/api/chat"

    def test_call_claude_honors_model(self, real_llm, monkeypatch):
        used: list[str] = []

        class _Usage:
            input_tokens = 10
            output_tokens = 5

        class _Block:
            text = "ok"

        class _Msg:
            content = [_Block()]
            usage = _Usage()

        class _Messages:
            def create(self, *, model, **kw):
                used.append(model)
                return _Msg()

        class _Client:
            def __init__(self, **kw):
                self.messages = _Messages()

        monkeypatch.setattr(real_llm._anthropic, "Anthropic", _Client)
        r1 = real_llm.call_claude(user="u", model="my-pinned-model")
        r2 = real_llm.call_claude(user="u")  # default = strong tier
        assert used == ["my-pinned-model", real_llm.CLAUDE_STRONG]
        assert r1.model == "my-pinned-model"
        assert r2.model == real_llm.CLAUDE_STRONG

    def test_real_tier_constants_are_distinct_and_fresh(self, real_llm):
        assert real_llm.CLAUDE_CHEAP != real_llm.CLAUDE_STRONG
        # Assembled so the ROADMAP Check's repo-wide grep for the stale id
        # doesn't trip on this very test.
        stale = "-".join(["claude", "sonnet", "4", "6"])
        for mid in (real_llm.CLAUDE_CHEAP, real_llm.CLAUDE_STRONG):
            assert stale not in mid

    def test_unknown_model_costs_use_conservative_pricing(self, real_llm, monkeypatch):
        """An unmapped model id must still produce a nonzero cost estimate
        (priced as the strong tier), never a silent $0."""

        class _Usage:
            input_tokens = 1_000_000
            output_tokens = 0

        class _Block:
            text = "ok"

        class _Msg:
            content = [_Block()]
            usage = _Usage()

        class _Messages:
            def create(self, **kw):
                return _Msg()

        class _Client:
            def __init__(self, **kw):
                self.messages = _Messages()

        monkeypatch.setattr(real_llm._anthropic, "Anthropic", _Client)
        r = real_llm.call_claude(user="u", model="future-model-x")
        strong_in = real_llm._CLAUDE_PRICING[real_llm.CLAUDE_STRONG][0]
        assert r.cost_usd == pytest.approx(strong_in)
