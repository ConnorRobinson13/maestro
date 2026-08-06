#!/usr/bin/env python3
"""UserPromptSubmit hook: silently inject relevant past memory into context.

Embeds the prompt, runs hybrid search (vector + full-text), fuses with RRF, and gates on
semantic similarity. If nothing clears the gate it prints nothing (truly silent). Always
exits 0 so it can never block a prompt.

Manual test:  echo '{"prompt":"how do I turn off gamer mode"}' | python -m memory.recall
"""

import json
import sys

# Tunables
GATE_SIM = 0.5     # min cosine similarity for an item to be eligible at all
RRF_K = 60         # reciprocal-rank-fusion constant
TOP_N = 5          # max items injected
POOL = 20          # candidates pulled from each search


def _fuse(prompt: str) -> list[dict]:
    from .db import fts_search, vector_search
    from .ollama import embed

    qvec = embed(prompt, mode="query")
    vec_results = vector_search(qvec, POOL)
    fts_results = fts_search(prompt, POOL)
    fts_rank = {r["id"]: i for i, r in enumerate(fts_results, start=1)}

    fused = []
    for vrank, r in enumerate(vec_results, start=1):
        if r["sim"] < GATE_SIM:
            continue  # semantic gate — keeps recall silent unless clearly relevant
        score = 1.0 / (RRF_K + vrank)
        if r["id"] in fts_rank:
            score += 1.0 / (RRF_K + fts_rank[r["id"]])  # keyword agreement boost
        fused.append({**r, "score": score})

    fused.sort(key=lambda x: x["score"], reverse=True)
    return fused[:TOP_N]


def _format(items: list[dict]) -> str:
    lines = ["Relevant context from past sessions (memory):"]
    for it in items:
        lines.append(f"- [{it['kind']}] {it['content']}")
    return "\n".join(lines)


def main() -> None:
    try:
        data = json.load(sys.stdin)
        prompt = (data.get("prompt") or "").strip()
        if not prompt:
            return
        items = _fuse(prompt)
        if not items:
            return  # silent — no strong match

        from .db import touch_recall
        try:
            touch_recall([it["id"] for it in items])
        except Exception:
            pass

        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": _format(items),
            }
        }))
    except Exception:
        pass  # never block a prompt


if __name__ == "__main__":
    main()
    sys.exit(0)
