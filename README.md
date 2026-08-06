# Maestro

**A self-hosted agent layer over orchestration engines.** Every workflow gets its own operator agent — one that watches it, diagnoses failures, proposes and applies fixes, and is a natural-language way to talk to it.

[![CI](https://img.shields.io/github/actions/workflow/status/ConnorRobinson13/maestro/ci.yml?branch=main)](https://github.com/ConnorRobinson13/maestro/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Latest release](https://img.shields.io/github/v/release/ConnorRobinson13/maestro)](https://github.com/ConnorRobinson13/maestro/releases)

<!-- TODO before going public: drop a cockpit screenshot at docs/screenshot.png and uncomment the line below. -->
<!-- ![The Maestro cockpit](docs/screenshot.png) -->

> **The product is the agent layer, not the engine.** Orchestration engines (Windmill first, then n8n / Temporal / …) are commodity dependencies that plug in behind an adapter — so Maestro stays engine-agnostic and the differentiated part is the part you own. See [`DESIGN.md`](./DESIGN.md) for the full architecture and rationale.

---

## Why / What

Orchestration engines have error handlers but no agents that *own* a workflow. AI chat harnesses have agents but no orchestration substrate. **Nobody ships "the workflow comes with an operator."** Maestro is that operator layer.

- **One agent per workflow (1:1)** — not a super-agent watching everything. Each agent knows only its own runnable (schema, history, deps, failures): tight context, small blast radius, scales by addition.
- **Watches and diagnoses failures automatically** — a durable failure queue ingests every failure event (webhook + poll backstop, nothing lost), and the agent root-causes it against its own memory of past incidents.
- **Proposes fixes as reviewable diffs** — every change is a diff + rationale + confidence + an impact classification, surfaced in the cockpit for approval.
- **Applies changes under a governance rail you set** — green (autonomous within limits) / yellow (propose-then-wait) / red (stop and flag). Every apply is snapshot-first and reversible with one click.
- **Talks back** — a per-Module chat is a natural-language entry point to each workflow ("why did the last run fail?", "draft a guard for the timeout").
- **Runs entirely on your own machine** — Postgres + your choice of compute (local Ollama, or hosted Claude, per agent and per verb-tier). Your workflows and data never have to leave the host.

## Core concept — the Module

A **Module** is the atom: a **runnable** (a script/flow in some engine) **+** a 1:1 **operator agent** (auto-named after a composer, e.g. *Bach*) **+** its **config and memory**. Every capability in Maestro is a behavior of that pair, and each agent does five governance-gated things:

| Verb | What it does |
|------|--------------|
| **Watch** | Receive failure/health events for its runnable |
| **Diagnose** | Root-cause a failure (sharpened by recall of past episodes) |
| **Converse** | Answer questions about the runnable in natural language |
| **Propose** | Draft a fix/feature as a reviewable diff with an impact classification |
| **Apply** | Execute the change — gated, snapshot-first, always reversible |

## Governance model

Every change to a runnable is gated by `effective_zone = the stricter of (the Module's autonomy ceiling, the change's impact)`:

- 🟢 **Green** — the agent may auto-apply changes whose impact stays green. Green is a deliberate, per-Module opt-in: it's the trust boundary.
- 🟡 **Yellow** (default) — the agent proposes and waits for a human approve in the cockpit.
- 🔴 **Red** — stop and flag; egress / exec / env-touching changes are red-railed.

There is no silent autonomous apply outside an explicitly green Module, and every apply is reversible.

## Architecture

```
maestro/
├── adapters/      # EngineAdapter interface + WindmillAdapter (REST) — engines plug in here
├── maestro/       # data layer: the Postgres `maestro` schema + the migration runner
├── orchestrator/  # the agent host — one FastAPI process, one operator agent per Module,
│                  #   the durable failure queue + drainer, the approval/apply gate, /ws
├── memory/        # per-Module hybrid memory (pgvector + Ollama), with FTS fallback
├── frontend/      # the cockpit — a Next.js operator console (fleet, module, DLQ, cost)
├── automations/   # the author's personal Windmill flows (real-world examples, synced via wmill)
└── infra/         # Docker Compose, Postgres, Prometheus/Grafana, env, backup
```

The Windmill *engine integration* lives in `adapters/` (the `WindmillAdapter`); `automations/` just holds the author's own flows kept as examples — see [`automations/README.md`](./automations/README.md).

| Layer | Tool |
|-------|------|
| Agent host | Python 3.12 + FastAPI |
| Adapter HTTP | httpx |
| Data + memory | PostgreSQL + pgvector |
| Compute | Ollama (local) or Claude (Anthropic), per agent and per verb-tier |
| First engine | Windmill (REST API) |
| Cockpit | Next.js + React |
| Observability | Prometheus + Grafana (`GET /metrics`, `GET /costs`) |

## Quickstart

Requires Docker + Docker Compose, and Node 20+ for the cockpit.

```bash
git clone https://github.com/ConnorRobinson13/maestro.git
cd maestro

# 1. Configure — fill in your Windmill URL/token and set an operator token.
cp infra/.env.example infra/.env

# 2. Bring up the stack. Migrations apply automatically on every `up`.
docker compose -f infra/docker-compose.yml up -d
#    Postgres + host + (optional) Windmill/Prometheus/Grafana come up healthy.

# 3. Run the cockpit.
cd frontend && npm install && npm run dev   # http://localhost:3000
```

From the cockpit you can onboard a runnable as a Module, watch failures flow in, and approve fixes. For a production deployment (systemd, Tailscale/Cloudflare tunnel, backups) and the local-Windmill execution caveat, see the runbook in [`docs/DEPLOY.md`](./docs/DEPLOY.md).

## How it fits vs. the alternatives

| | What it is | Owns the workflow? |
|---|---|---|
| Engine error handlers (Windmill, n8n) | Retry/alert hooks on failure | No — they notify, they don't diagnose or fix |
| AI chat harnesses / agent frameworks | Agents with tools, no orchestration substrate | No — no workflow to own |
| **Maestro** | A 1:1 operator agent per workflow that watches, diagnoses, proposes, and applies fixes under a governance rail | **Yes** |

## Project status

**v0.1.0 — the end-to-end thesis is proven.** A real failure flows: webhook → durable queue → the Module's agent diagnoses it → drafts a fix as an impact-classified diff → (for a green Module) auto-applies it to the live engine → verifies → is one click from rollback. The cockpit fully operates the live host. Windmill is the first (and currently only) engine adapter.

This is **personal-first** — built for the author to run their own workflows — but it's MIT-licensed and self-hostable, so if the same "my orchestrator has no operator" gap has been bugging you, it might fit you too. Additional engines (n8n/Temporal), notification channels, and hosted secrets backends are on the roadmap, not yet built.

See [`ROADMAP.md`](./ROADMAP.md) for the forward plan and [`STATUS.md`](./STATUS.md) for where things stand.

## Documentation

- [`DESIGN.md`](./DESIGN.md) — architecture and design decisions (the source of truth)
- [`docs/DEPLOY.md`](./docs/DEPLOY.md) — self-hosting runbook
- [`orchestrator/host/CONTRACT.md`](./orchestrator/host/CONTRACT.md) — the frozen host API contract
- [`ROADMAP.md`](./ROADMAP.md) · [`STATUS.md`](./STATUS.md) — plan and current state
- [`CONTRIBUTING.md`](./CONTRIBUTING.md) · [`CHANGELOG.md`](./CHANGELOG.md) · [`SECURITY.md`](./SECURITY.md)

## Contributing

Contributions and issues are welcome — see [`CONTRIBUTING.md`](./CONTRIBUTING.md). Please read [`DESIGN.md`](./DESIGN.md) first; it's the source of truth for the architecture.

## Security

Please report vulnerabilities privately — see [`SECURITY.md`](./SECURITY.md). Do not open a public issue for security reports.

## License

MIT © 2026 Connor Robinson — see [`LICENSE`](./LICENSE).
