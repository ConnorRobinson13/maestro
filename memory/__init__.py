"""Local Claude Code session memory: silent capture + semantic recall.

Layers (see CLAUDE.md / file-memory for the curated layer):
  - capture.py  — SessionEnd hook: extract durable knowledge from a transcript and store it.
  - recall.py   — UserPromptSubmit hook: hybrid-search memory, inject relevant items silently.
  - extract.py  — local LLM pass that distils a transcript into durable memory items.
  - ollama.py   — embeddings + chat against the local Ollama instance.
  - db.py        — Postgres (pgvector) storage + hybrid search.

Design goals: invisible (no status lines/counters), free (local Ollama), and never blocks
a session — every hook fails silent (exit 0) if Postgres or Ollama is unavailable.
"""
