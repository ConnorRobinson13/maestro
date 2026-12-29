# Contributing to Maestro

Thanks for your interest! Maestro is a self-hosted agent layer over orchestration
engines. **Read [`DESIGN.md`](./DESIGN.md) first — it is the source of truth for
the architecture and decisions.**

## Setup

```bash
cp infra/.env.example infra/.env          # fill in secrets
docker compose -f infra/docker-compose.yml up -d
docker exec infra-postgres-1 psql -U maestro -d maestro -c "\dt maestro.*"

# cockpit
cd frontend && npm install && npm run dev  # http://localhost:3000
```

Migrations apply automatically on every `up`; to run them by hand use
`python -m maestro.migrate` (`--status` to inspect without applying).

## Workflow

1. Branch off `main` (`feat/…`, `fix/…`, `chore/…`).
2. Make the change. Keep it scoped and aligned with `DESIGN.md`.
3. Run the checks below.
4. Open a PR using the template; link the issue.

`main` is protected — every change merges via a PR with green CI. Keep one
logical change per PR (a change spanning backend + cockpit is still one PR).

## Checks (these gate CI)

**Python:**

```bash
pytest -m "not integration"   # unit tests; integration tests need a live Postgres
pytest -m integration         # with DATABASE_URL set, after python -m maestro.migrate
ruff check .                  # lint — blocking
```

**Cockpit (`frontend/`):**

```bash
cd frontend
npm run build
npm run lint
npm test                      # vitest
```

**Infra:**

```bash
docker compose -f infra/docker-compose.yml config --quiet   # compose stays valid
```

## Conventions

- **Commit messages: single-line only**, format `type: description` (no body, no
  `Co-Authored-By`). Example: `fix: exclude archived modules from fleet spend`.
- Engine / compute / secrets access always goes through their interfaces — never
  hardcode an engine into the core (see `DESIGN.md` §4).
- **No silent autonomous `Apply`.** Changes to a runnable default to the yellow
  gate (propose-then-wait) and must be reversible.
- Never commit secrets. `infra/.env` is gitignored; only `infra/.env.example`
  (with placeholders) belongs in the repo. CI fails if a `.env` is committed.

## Reporting issues

Use the issue forms (Bug report / Feature request). For security issues, follow
[`SECURITY.md`](./SECURITY.md) instead of opening a public issue.
