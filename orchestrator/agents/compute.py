"""ComputeProvider — the per-Module LLM seam (DESIGN.md §4.2).

The agent NEVER calls a model directly. It routes every LLM call through a
`ComputeProvider`, selected per-Module from `modules.compute_config`
(`{provider, model, endpoint}`). Local vs offboard vs hosted-API is just a
config/endpoint difference behind this one interface.

Two tiers map to verb cost (DESIGN.md §4.2): a cheap model for the hot,
low-stakes paths (Watch triage, Converse) and a stronger model for the paths
where a wrong answer is expensive (Diagnose, Apply drafting).

This is a thin wrapper over the existing `agents/llm.py` toolbox — it does not
reinvent transport, only adds the per-Module routing seam the runner needs.
"""

from __future__ import annotations

import pathlib

# agents/llm.py is the shared transport (Ollama + Claude). We reuse it wholesale.
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from agents import llm  # noqa: E402


@dataclass
class ComputeResult:
    """Engine-neutral LLM result (mirrors llm.LLMResult, decoupled from it)."""

    text: str
    model: str
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0


class Tier(str):
    """Compute tier hints. The verb decides the tier; the provider maps it to a
    concrete model. CHEAP = hot/low-stakes (Watch, Converse); STRONG =
    expensive-if-wrong (Diagnose, Apply drafting)."""

    CHEAP = "cheap"
    STRONG = "strong"


class ComputeProvider(ABC):
    """Per-Module LLM gateway. One verb call -> one `complete()`."""

    @abstractmethod
    def complete(
        self,
        *,
        system: str,
        user: str,
        tier: str = Tier.CHEAP,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> ComputeResult:
        ...


class LocalOllamaProvider(ComputeProvider):
    """Ollama-backed provider (local hardware OR a remote GPU box — same code,
    different `endpoint`). CHEAP -> general model, STRONG -> coder model, since
    diagnosis/fixes are code work.

    `endpoint` overrides the module-level Ollama base (offboard compute = same
    provider pointed at a remote URL, per §4.2)."""

    def __init__(
        self,
        *,
        cheap_model: str = llm.LOCAL_GENERAL,
        strong_model: str = llm.LOCAL_CODER,
        endpoint: str | None = None,
    ):
        self.cheap_model = cheap_model
        self.strong_model = strong_model
        self.endpoint = endpoint

    def complete(
        self,
        *,
        system: str,
        user: str,
        tier: str = Tier.CHEAP,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> ComputeResult:
        model = self.strong_model if tier == Tier.STRONG else self.cheap_model
        # The endpoint travels WITH the call — never via module-global mutation,
        # which would race between Modules under the drainer's worker pool.
        r = llm.call_local(
            user=user,
            model=model,
            max_tokens=max_tokens,
            system=system,
            base_url=self.endpoint,
        )
        return ComputeResult(
            text=r.text,
            model=r.model,
            cost_usd=r.cost_usd,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            duration_ms=r.duration_ms,
        )


class ClaudeProvider(ComputeProvider):
    """Hosted-API provider (Anthropic). Tier-aware like the Ollama path:
    CHEAP -> a fast/cost-efficient Claude, STRONG -> the frontier model. A
    single legacy `model` pins BOTH tiers (old `compute_config` rows keep
    working). Use when a Module's `compute_config` selects
    `provider: anthropic` (e.g. for high-stakes Diagnose/Apply)."""

    def __init__(
        self,
        *,
        model: str | None = None,
        cheap_model: str | None = None,
        strong_model: str | None = None,
    ):
        self.cheap_model = cheap_model or model or llm.CLAUDE_CHEAP
        self.strong_model = strong_model or model or llm.CLAUDE_STRONG

    def complete(
        self,
        *,
        system: str,
        user: str,
        tier: str = Tier.CHEAP,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> ComputeResult:
        model = self.strong_model if tier == Tier.STRONG else self.cheap_model
        # Claude returns prose; json_mode is honored by the caller's prompt.
        r = llm.call_claude(
            user=user, max_tokens=max_tokens, system=system, model=model
        )
        return ComputeResult(
            text=r.text,
            model=r.model,
            cost_usd=r.cost_usd,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            duration_ms=r.duration_ms,
        )


def provider_from_config(compute_config: dict | None) -> ComputeProvider:
    """Build the per-Module provider from `modules.compute_config`.

    Shape: {"provider": "ollama"|"anthropic", "model": "...",
    "cheap_model": "...", "strong_model": "...", "endpoint": "..."}.
    Explicit per-tier keys win over the legacy single `model` (which pins the
    cheap tier for Ollama, both tiers for Claude). Defaults to local Ollama
    (the personal-first default, DESIGN.md §4.2). The host calls this once per
    Module when it instantiates the agent.
    """
    cfg = compute_config or {}
    provider = (cfg.get("provider") or "ollama").lower()
    if provider in ("anthropic", "claude"):
        return ClaudeProvider(
            model=cfg.get("model") or None,
            cheap_model=cfg.get("cheap_model") or None,
            strong_model=cfg.get("strong_model") or None,
        )
    # ollama / vllm / local / offboard all share the Ollama-compatible path.
    kwargs: dict = {}
    if cfg.get("model"):
        # A single configured model becomes the cheap tier; coder stays strong.
        kwargs["cheap_model"] = cfg["model"]
    if cfg.get("cheap_model"):
        kwargs["cheap_model"] = cfg["cheap_model"]
    if cfg.get("strong_model"):
        kwargs["strong_model"] = cfg["strong_model"]
    if cfg.get("endpoint"):
        kwargs["endpoint"] = cfg["endpoint"]
    return LocalOllamaProvider(**kwargs)
