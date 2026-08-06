"""Read a Claude Code transcript (JSONL) into plain conversation text for extraction."""

import json
import pathlib

# Hard cap purely to guard against a pathologically huge transcript blowing up memory —
# NOT a content filter. The extractor chunks whatever it gets (see extract.py), so we keep
# the full session rather than tail-trimming away the early decisions.
MAX_CHARS = 400000


def _text_from_content(content) -> str:
    """Pull human-readable text out of a message 'content' (string or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)
    return ""


def load_transcript(path: str) -> str:
    """Return the full 'USER: ... / ASSISTANT: ...' text (capped at MAX_CHARS)."""
    p = pathlib.Path(path)
    if not p.exists():
        return ""
    lines = []
    for raw in p.read_text(errors="ignore").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        etype = entry.get("type")
        if etype not in ("user", "assistant"):
            continue
        msg = entry.get("message") or {}
        text = _text_from_content(msg.get("content", "")).strip()
        if text:
            lines.append(f"{etype.upper()}: {text}")
    text = "\n\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[-MAX_CHARS:]
    return text
