# Infra — the Maestro compose stack

Everything runs from `infra/docker-compose.yml`. Secrets come from `infra/.env`
(gitignored); **no secret value ever appears in the compose file** — see
`.env.example` for every variable and how to generate it.

## First run

```bash
cd infra
cp .env.example .env        # fill in real values (at minimum POSTGRES_PASSWORD)
docker compose up -d --build
curl -s localhost:8002/health   # → {"ok": true, "agents": N}
```

On every `up`, the one-shot **`migrate`** service applies any pending
`infra/postgres/migrations/*.sql` via `python -m maestro.migrate` before the
host starts (re-run = no-op). Inspect it with:

```bash
docker compose logs migrate     # "applied NNN_x.sql" / "up to date — N applied"
python -m maestro.migrate --status   # from the repo root, read-only
```

## Services

| Service | Port | Description |
|---------|------|-------------|
| orchestrator | 8002 | Maestro host — FastAPI agent host (`/health`, cockpit API) |
| migrate | — | one-shot migration runner; host waits for it to exit 0 |
| postgres | 5432 | PostgreSQL 16 + pgvector (`maestro` + `windmill` DBs) |
| windmill | 8000 | Windmill engine (UI + API + workers, NATIVE_MODE) |
| ollama | 11434 | Local LLM inference (GPU) |
| ntfy | 2586 | Push notifications (nothing sends to it yet) |
| prometheus | 9090 | Scrapes the host's `/metrics` |
| grafana | 3002 | Dashboards |

The cockpit frontend is not containerized — run it from `frontend/` with
`npm run dev` (dev) and point it at the host on :8002.

`restart: "no"` everywhere is deliberate: systemd timers own the lifecycle
(shutdown 1AM, stack up 9AM) — see `infra/systemd/` and `docs/DEPLOY.md`.
