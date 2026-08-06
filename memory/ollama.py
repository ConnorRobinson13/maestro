"""Thin Ollama client — embeddings + chat. Mirrors agents/llm.py conventions
(httpx, env-overridable OLLAMA_BASE) but kept self-contained so the hook venv
stays minimal."""

import os

import httpx

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://localhost:11434")

EMBED_MODEL = "nomic-embed-text"   # 768-dim
CHAT_MODEL = "qwen2.5:14b-instruct-q4_K_M"  # matches agents/llm.py LOCAL_GENERAL

EMBED_DIM = 768


def embed(text: str, mode: str = "document") -> list[float]:
    """Embed text with nomic-embed-text. nomic uses asymmetric task prefixes:
    store documents with 'search_document:', query with 'search_query:'."""
    prefix = "search_query: " if mode == "query" else "search_document: "
    resp = httpx.post(
        f"{OLLAMA_BASE}/api/embeddings",
        json={"model": EMBED_MODEL, "prompt": prefix + text},
        timeout=60.0,
    )
    resp.raise_for_status()
    vec = resp.json()["embedding"]
    if len(vec) != EMBED_DIM:
        raise ValueError(f"expected {EMBED_DIM}-dim embedding, got {len(vec)}")
    return vec


def chat(
    system: str,
    user: str,
    max_tokens: int = 1200,
    fmt: dict | str | None = None,
    num_ctx: int = 8192,
) -> str:
    """Single-turn local chat completion.

    fmt: optional JSON schema (dict) or "json" passed as Ollama's `format` field to
         constrain generation to valid structured output.
    num_ctx: context window in tokens. Ollama defaults this to 2048 when unset, which
             silently truncates long prompts — set it explicitly so the model reads the
             whole chunk.
    """
    payload = {
        "model": CHAT_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "options": {"num_predict": max_tokens, "temperature": 0.1, "num_ctx": num_ctx},
    }
    if fmt is not None:
        payload["format"] = fmt
    resp = httpx.post(f"{OLLAMA_BASE}/api/chat", json=payload, timeout=300.0)
    resp.raise_for_status()
    return resp.json()["message"]["content"].strip()


def vec_literal(vec: list[float]) -> str:
    """Format a vector for a pgvector ::vector cast (avoids needing the pgvector adapter)."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"
