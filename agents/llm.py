#!/usr/bin/env python3
"""Shared LLM toolbox — any agent can call local Ollama or Claude API."""

import os
import time
from dataclasses import dataclass

import anthropic as _anthropic
import httpx

# Local models
LOCAL_GENERAL = 'qwen2.5:14b-instruct-q4_K_M'        # reasoning, summarization, Q&A
LOCAL_CODER   = 'qwen2.5-coder:14b-instruct-q4_K_M'  # code generation, diffs, refactors

# Cloud models — tier-aware (DESIGN §4.2). Ids verified against the platform
# docs 2026-07-12; 4.6+-generation dateless ids are pinned snapshots, older
# models pin the dated snapshot (docs/en/about-claude/models/model-ids-and-versions).
CLAUDE_CHEAP  = 'claude-haiku-4-5-20251001'  # hot/low-stakes: Watch triage, Converse
CLAUDE_STRONG = 'claude-fable-5'             # expensive-if-wrong: Diagnose, Apply drafting

# Env-overridable: inside the compose stack the host reaches Ollama by service
# name (OLLAMA_BASE=http://ollama:11434); bare-metal dev keeps localhost.
OLLAMA_BASE = os.environ.get('OLLAMA_BASE', 'http://localhost:11434')

# $ per million tokens: (input, output). Unknown ids price as the strong tier —
# a conservative over-estimate beats silently reporting $0.
_CLAUDE_PRICING = {
    CLAUDE_CHEAP:  (1.0, 5.0),
    CLAUDE_STRONG: (10.0, 50.0),
}


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    duration_ms: int


def call_local(
    user: str,
    model: str = LOCAL_GENERAL,
    max_tokens: int = 800,
    system: str = '',
    messages: list[dict] | None = None,
    base_url: str | None = None,
) -> LLMResult:
    """Call a local Ollama model. Pass model=LOCAL_CODER for code tasks.

    If `messages` is provided it is used as-is (multi-turn); `user` is ignored.
    Otherwise a single-turn exchange is built from `system` + `user`.

    `base_url` targets a specific Ollama endpoint (offboard GPU box) for THIS
    call only — callers must never mutate OLLAMA_BASE, which is shared state
    across concurrently-running Modules.
    """
    if messages is not None:
        # Multi-turn: prepend system message if given
        full_messages = []
        if system:
            full_messages.append({'role': 'system', 'content': system})
        full_messages.extend(messages)
    else:
        full_messages = []
        if system:
            full_messages.append({'role': 'system', 'content': system})
        full_messages.append({'role': 'user', 'content': user})

    t0 = time.monotonic()
    resp = httpx.post(
        f'{base_url or OLLAMA_BASE}/api/chat',
        json={
            'model': model,
            'messages': full_messages,
            'stream': False,
            'options': {'num_predict': max_tokens},
        },
        timeout=120.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return LLMResult(
        text=data['message']['content'].strip(),
        model=model,
        input_tokens=data.get('prompt_eval_count', 0),
        output_tokens=data.get('eval_count', 0),
        cost_usd=0.0,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


def call_claude(
    user: str,
    max_tokens: int = 256,
    system: str = '',
    model: str | None = None,
) -> LLMResult:
    """Call Claude API. Use for reasoning, yellow/red decisions, structured JSON output.

    `model` selects the Claude for THIS call; defaults to the strong tier.
    """
    model = model or CLAUDE_STRONG
    client = _anthropic.Anthropic(
        api_key=os.environ.get('CLAUDE_API_KEY') or os.environ.get('ANTHROPIC_API_KEY')
    )
    kwargs = {}
    if system:
        kwargs['system'] = [{'type': 'text', 'text': system, 'cache_control': {'type': 'ephemeral'}}]

    t0 = time.monotonic()
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{'role': 'user', 'content': user}],
        **kwargs,
    )
    text = next((b.text for b in resp.content if hasattr(b, 'text')), '')
    in_cost, out_cost = _CLAUDE_PRICING.get(model, _CLAUDE_PRICING[CLAUDE_STRONG])
    cost_usd = (
        resp.usage.input_tokens * in_cost
        + resp.usage.output_tokens * out_cost
    ) / 1_000_000
    return LLMResult(
        text=text.strip(),
        model=model,
        input_tokens=resp.usage.input_tokens,
        output_tokens=resp.usage.output_tokens,
        cost_usd=cost_usd,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )
