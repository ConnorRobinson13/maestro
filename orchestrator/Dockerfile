# Maestro orchestrator host (DESIGN.md §9 — the consolidated runner).
#
# IMPORTANT: this image must be built with the REPO ROOT as the build context
# (not orchestrator/), because the host imports across top-level packages:
#   adapters.*  maestro.db  agents.llm  memory.ollama  orchestrator.*
# The compose service sets `context: ..` accordingly.
#
# Entrypoint changed from the legacy `main:app` to the consolidated
# `orchestrator.host.main:app`.
FROM python:3.12-slim

WORKDIR /app

# Install deps first for layer caching.
COPY orchestrator/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy only the packages the host imports (keeps the image lean and avoids
# pulling the frontend / windmill scripts / dumped agents into the image).
COPY orchestrator/ ./orchestrator/
COPY adapters/ ./adapters/
COPY maestro/ ./maestro/
COPY agents/ ./agents/
COPY memory/ ./memory/
# SQL migrations — the compose `migrate` one-shot runs `python -m
# maestro.migrate` from this same image, and the runner resolves its default
# directory relative to the repo root (= /app here).
COPY infra/postgres/migrations/ ./infra/postgres/migrations/

# Make the repo root importable as top-level packages.
ENV PYTHONPATH=/app

CMD ["uvicorn", "orchestrator.host.main:app", "--host", "0.0.0.0", "--port", "8002"]
