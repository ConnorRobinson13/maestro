#!/usr/bin/env python3
"""SubagentStart hook: ground every spawning subagent.

Two layers:
  1. BASELINE — always injected, even if the DB/Ollama stack is down. Points the
     subagent at DESIGN.md and the real code, and flags the dumped prior-version agents.
  2. MEMORY  — best-effort hybrid recall (pgvector + FTS) via the existing recall.py
     fusion. Silent on any failure (stack down, no match, import error).

Never blocks: SubagentStart is context-only, and we always exit 0 with at least the
baseline. Hook input schema varies, so we build the recall query from whatever task/
agent fields are present on stdin.

Manual test:
  echo '{"agent_type":"adapter-builder","prompt":"build the windmill adapter"}' \
    | python -m memory.subagent_context
"""

import json
import sys

BASELINE = (
    "You are working on **Maestro**. Before acting, ground yourself:\n"
    "1. Read `DESIGN.md` at the repo root — it is the design contract and source of truth.\n"
    "2. Read the actual existing code you will touch; do not assume behavior from names.\n"
    "3. Mahler and the music-radar agent are dumped prior-version artifacts — ignore them."
)


def _query_from(data: dict) -> str:
    parts: list[str] = []
    for key in ("prompt", "task", "description", "agent_type", "agent_name"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    parts.append("Maestro design decisions architecture")
    return " ".join(parts)


def _memory(query: str) -> str:
    try:
        from .recall import _format, _fuse  # reuse existing fusion + formatting
        items = _fuse(query)
        if not items:
            return ""
        return "\n\n" + _format(items)
    except Exception:
        return ""  # stack down / no match / import error -> silent


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}

    extra = ""
    try:
        extra = _memory(_query_from(data))
    except Exception:
        extra = ""

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": BASELINE + extra,
        }
    }))


if __name__ == "__main__":
    main()
    sys.exit(0)
