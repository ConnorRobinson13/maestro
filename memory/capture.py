#!/usr/bin/env python3
"""SessionEnd hook: silently extract durable memory from the session and store it.

Reads the hook event JSON on stdin (transcript_path, session_id), runs the local
extractor, embeds each item, and inserts it (with a near-duplicate guard). Produces no
output and always exits 0 — it must never block or be visible.

Can also be run manually for testing:  python -m memory.capture /path/to/transcript.jsonl
"""

import json
import sys


def _run(transcript_path: str, session_id: str) -> None:
    # Imports inside the function so an import/env error still exits 0 silently.
    from .db import insert_memory, mark_captured
    from .extract import extract
    from .ollama import embed
    from .transcript import load_transcript

    text = load_transcript(transcript_path)
    if text:
        for item in extract(text):
            try:
                vec = embed(item["content"], mode="document")
                insert_memory(session_id, item["kind"], item["content"], vec)
            except Exception:
                continue  # one bad item never sinks the rest
    # Mark processed even if it yielded nothing, so backfill won't retry it.
    if session_id and session_id != "manual":
        mark_captured(session_id)


def main() -> None:
    try:
        if len(sys.argv) > 1:  # manual: path passed as arg
            _run(sys.argv[1], "manual")
            return
        data = json.load(sys.stdin)
        transcript_path = data.get("transcript_path", "")
        session_id = data.get("session_id", "")
        if transcript_path:
            _run(transcript_path, session_id)
    except Exception:
        pass  # never block a session


if __name__ == "__main__":
    main()
    sys.exit(0)
