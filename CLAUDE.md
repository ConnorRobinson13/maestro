# Maestro

A self-hosted **agent layer over orchestration engines** — every workflow (a "Module") gets a 1:1 operator agent that watches, diagnoses, converses, proposes, and applies fixes. Engines (Windmill first) plug in behind an adapter. **`DESIGN.md` is the source of truth for the architecture.**

Approval model: green (autonomous) / yellow (propose + wait) / red (stop + flag).

**Where are we / what's next: see [`STATUS.md`](./STATUS.md)** — keep it updated when you finish a build step.

**Project management: use Claude directly (gh CLI + memory). The Mahler PM agent was removed in the pivot (prior-version artifact) — there is no `/mahler` flow.**

---

## Rules

- Commit messages are single-line only — no body, no Co-Authored-By. Format: `type: description`
- **Launch `claude` from this repo root**, not `~` — otherwise the project's subagents, hooks, and permissions stay dormant.

---

## Dev workflow

- `main` is protected — every change goes through a PR with passing CI (test + lint + validate). No direct pushes.
- **One roadmap unit = one branch = one PR = one squash-merge.** Each [`ROADMAP.md`](./ROADMAP.md) unit ships as its own PR (a unit spanning backend + frontend is still a single PR). Never batch multiple units into one PR; never merge without green CI + the `reviewer` gate.
- **Parallelize what logically can be.** Units whose dependencies are satisfied and that don't touch overlapping files should be built concurrently (separate branches/worktrees, one PR each); serialize only on real dependencies or file conflicts (e.g. several UI units editing `MaestroConsole.tsx`). Rebase + re-run the `Check` before merge so parallel branches stay honest against a moving `main`.
- Branch (`feat/…`, `fix/…`, `chore/…`) → dispatch the relevant build subagent (`agent-core`, `adapter-builder`, `schema-keeper`) → `test-writer` → **`reviewer` (required gate: Opus, read-only correctness/security/design pass — address 🔴 must-fix before opening the PR)** → run the unit's **`Check:`** command → `gh pr create --fill` → `gh pr merge --squash --delete-branch` once CI is green → flip the unit's box in `ROADMAP.md` + note it in `STATUS.md`.
- Forward plan of record = [`ROADMAP.md`](./ROADMAP.md) (dependency-ordered, acceptance-tested units to v1). Current step history lives in `STATUS.md`; architecture in `DESIGN.md`.

---

## Key Dev Commands

```bash
# stack
docker compose -f infra/docker-compose.yml up -d
docker exec infra-postgres-1 psql -U maestro -d maestro -c "\dt maestro.*"

# tests (whole suite; add -m "not integration" to skip live-DB tests)
pytest

# orchestrator host — the FastAPI agent host; Steps 3–5 live here
uvicorn orchestrator.host.main:app --port 8002

# windmill UI: http://localhost:8000  |  host: http://localhost:8002
```

---

## Layout

`adapters/` engine adapters · `maestro/` data layer · `orchestrator/` the FastAPI agent **host** (`host/` app + `core/` + per-Module `agents/`) · `memory/` pgvector memory · `frontend/` the cockpit · `automations/` the author's personal Windmill flows (examples, not product)

---

## GitHub

https://github.com/ConnorRobinson13/maestro

---

## Agent skills

### Issue tracker

Issues and PRDs live as GitHub issues on `ConnorRobinson13/maestro`, driven via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles, using the default label strings. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context — `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
