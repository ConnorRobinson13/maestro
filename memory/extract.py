"""Distil a session transcript into durable memory items via the local LLM.

This is the quality gate: it is what stops conversational noise ("commit this") from
ever being stored. Only durable, reusable knowledge survives.

Long sessions are chunked on message boundaries and extracted per-chunk (then merged +
deduped), so early decisions in a long session are never silently dropped.
"""

import json
import re

from .ollama import chat

VALID_KINDS = {"fact", "decision", "preference", "gotcha", "episode"}

# Per-chunk transcript budget (chars). ~12K chars ≈ 3K tokens, leaving room under
# num_ctx=8192 for the system+few-shot prompt and the ~1200-token JSON output.
CHUNK_CHARS = 12000
NUM_CTX = 8192
# Bound worst-case cost on a pathologically huge session (silent contract → bound, not error).
MAX_CHUNKS = 40

# Ollama structured-output schema. Constrains generation to a JSON object wrapping the
# array (object-root is the most broadly-compatible shape for Ollama's `format`).
SCHEMA = {
    "type": "object",
    "properties": {
        "memories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
                    "content": {"type": "string"},
                },
                "required": ["kind", "content"],
            },
        }
    },
    "required": ["memories"],
}

SYSTEM = """You are the memory extractor for a developer's personal AI operating system.
You read a Claude Code coding session and extract ONLY durable, reusable knowledge that
would help in a FUTURE session. You are ruthless: most chunks yield 0-5 items.

Output a JSON object: {"memories": [ {"kind": <kind>, "content": <one self-contained sentence>}, ... ]}.

kinds:
- "decision"  : an architectural/technical choice made, with the gist of why.
- "fact"      : a durable truth about the project/architecture/infra now established.
- "preference": how the user wants things done (style, tools, workflow).
- "gotcha"    : a non-obvious pitfall discovered, and how to avoid it.
- "episode"   : ONE short sentence summarizing what this session accomplished.

Each "content" must be self-contained (understandable with no other context) and written
as a standalone statement, not a reference to "we" or "the above".

NEVER extract:
- conversational turns, approvals, or instructions ("commit this", "go ahead", "push it")
- transient debugging steps or anything already obvious from reading the code
- restatements of the user's prompt
- anything that won't matter next week

If there is nothing durable worth remembering, output exactly: {"memories": []}

Example input:
USER: let's drop the per-service regex router and route events by module identity instead
ASSISTANT: Good call — I'll make routing data-driven off which module the event belongs to.
Example output:
{"memories": [{"kind": "decision", "content": "Event routing is data-driven by Module identity rather than static regex rules, so events resolve to an agent by which runnable they belong to."}]}"""

USER_TMPL = """Extract durable memory from this session transcript chunk:

<transcript>
{transcript}
</transcript>

JSON object:"""


def _coerce_list(data) -> list:
    """Accept a top-level array, or an object whose first list value is the items array."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


def _parse_items(raw: str) -> list[dict]:
    """Best-effort parse of the model's structured output into {kind, content} items."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    # Carve out the outermost JSON value, object- or array-rooted.
    candidates = []
    ob, cb = raw.find("{"), raw.rfind("}")
    if ob != -1 and cb != -1:
        candidates.append(raw[ob : cb + 1])
    sb, eb = raw.find("["), raw.rfind("]")
    if sb != -1 and eb != -1:
        candidates.append(raw[sb : eb + 1])
    data = None
    for c in candidates:
        try:
            data = json.loads(c)
            break
        except json.JSONDecodeError:
            continue
    if data is None:
        return []
    items = []
    for it in _coerce_list(data):
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind", "")).strip().lower()
        content = str(it.get("content", "")).strip()
        if kind in VALID_KINDS and len(content) >= 8:
            items.append({"kind": kind, "content": content})
    return items


def _chunks(transcript_text: str) -> list[str]:
    """Split on message boundaries ('\\n\\n') into chunks <= CHUNK_CHARS (never mid-message)."""
    messages = transcript_text.split("\n\n")
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for msg in messages:
        # A single oversized message becomes its own (over-budget) chunk rather than being dropped.
        if size and size + len(msg) > CHUNK_CHARS:
            chunks.append("\n\n".join(buf))
            buf, size = [], 0
        buf.append(msg)
        size += len(msg) + 2
    if buf:
        chunks.append("\n\n".join(buf))
    return chunks[:MAX_CHUNKS]


def extract(transcript_text: str) -> list[dict]:
    """Return a list of {kind, content} durable memory items (possibly empty).

    Chunks long transcripts, extracts per chunk with forced structured output, then
    merges and dedups (exact, normalized) across chunks. The DB near-duplicate guard
    remains the semantic backstop at insert time.
    """
    transcript_text = transcript_text.strip()
    if len(transcript_text) < 40:
        return []

    merged: list[dict] = []
    seen: set[str] = set()
    for chunk in _chunks(transcript_text):
        if len(chunk.strip()) < 40:
            continue
        try:
            raw = chat(
                SYSTEM,
                USER_TMPL.format(transcript=chunk),
                max_tokens=1200,
                fmt=SCHEMA,
                num_ctx=NUM_CTX,
            )
        except Exception:
            continue  # one bad chunk never sinks the rest (silent contract)
        for item in _parse_items(raw):
            key = re.sub(r"\s+", " ", item["content"]).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged
