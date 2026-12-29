"""The metered model call — the only way an agent reaches a model.

`MeteredModel.ask(verb, ...)` does the three things every call needs: it picks the
verb's tier, it keeps the event loop free while the model thinks, and it writes
down what the call cost. A verb gets text back and cannot forget any of them.

Each call appends one telemetry event carrying `payload['llm']`. `/costs` and
`/metrics` sum those, so one event per call is what makes the totals right.
`llm_call` marks it as bookkeeping, which keeps it off the operator's timeline.

This sends prompts and never writes them. Every input that comes from a Module is
fenced in `prompts.py` before it gets here (ADR-0001).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from orchestrator.agents.compute import ComputeProvider, ComputeResult, Tier
from orchestrator.agents.prompts import Prompt

log = logging.getLogger(__name__)

# DESIGN.md §4.2: strong where a wrong answer is expensive, cheap on the hot path.
# `compute_config.tiers` overrides these per Module.
DEFAULT_TIERS: dict[str, str] = {
    "diagnose": Tier.STRONG,
    "propose": Tier.STRONG,
    "converse": Tier.CHEAP,
}


class MeteredModel:
    """One Module's model. `compute` is its provider, `db` is maestro.db."""

    def __init__(
        self,
        *,
        compute: ComputeProvider,
        db: Any,
        module_id: int,
        persona: str,
        tiers: dict[str, str] | None = None,
    ):
        self.compute = compute
        self._db = db
        self._module_id = module_id
        self._persona = persona
        self._tiers = tiers or {}

    def tier(self, verb: str) -> str:
        """The operator's override if it names a real tier, else the default."""
        override = self._tiers.get(verb)
        return override if override in (Tier.CHEAP, Tier.STRONG) else DEFAULT_TIERS[verb]

    async def ask(
        self, verb: str, prompt: Prompt, *, max_tokens: int, json_mode: bool = False
    ) -> str:
        """Send a rendered prompt for `verb`; return the model's text."""
        tier = self.tier(verb)
        result = await asyncio.to_thread(
            self.compute.complete,
            system=self._persona,
            user=prompt.text,
            tier=tier,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        await asyncio.to_thread(self._record, verb, tier, result)
        return result.text

    def _record(self, verb: str, tier: str, result: ComputeResult) -> None:
        """Best-effort: the answer is already paid for, so a database fault here
        must not throw it away."""
        try:
            self._db.append_event(
                module_id=self._module_id,
                kind="health",
                payload={"llm": usage(result, verb, tier), "llm_call": True},
                summary=f"{verb} llm call · ${float(result.cost_usd or 0.0):.4f}",
            )
        except Exception as exc:  # noqa: BLE001 — telemetry must never crash a verb
            log.warning(
                "[module %s] llm cost recording failed: %s",
                self._module_id, type(exc).__name__,
            )


def usage(result: ComputeResult, verb: str, tier: str) -> dict:
    """What one call used, as plain JSON types whatever the provider returned."""
    return {
        "verb": verb,
        "tier": tier,
        "model": result.model,
        "input_tokens": int(result.input_tokens or 0),
        "output_tokens": int(result.output_tokens or 0),
        "cost_usd": float(result.cost_usd or 0.0),
        "duration_ms": int(result.duration_ms or 0),
    }
