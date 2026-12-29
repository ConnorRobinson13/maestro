# Maestro

**A self-hosted agent layer over orchestration engines.** Every workflow gets its own operator agent — one that watches it, diagnoses failures, proposes and applies fixes, and is a natural-language way to talk to it.

[![CI](https://img.shields.io/github/actions/workflow/status/ConnorRobinson13/maestro/ci.yml?branch=main)](https://github.com/ConnorRobinson13/maestro/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Latest release](https://img.shields.io/github/v/release/ConnorRobinson13/maestro)](https://github.com/ConnorRobinson13/maestro/releases)

![The Maestro cockpit](docs/screenshot.png)

> **The product is the agent layer, not the engine.** Orchestration engines (Windmill first, then n8n / Temporal / …) are commodity dependencies that plug in behind an adapter — so Maestro stays engine-agnostic and the differentiated part is the part you own. See [`DESIGN.md`](./DESIGN.md) for the full architecture and rationale.

---

## Why / What

Orchestration engines have error handlers but no agents that *own* a workflow. AI chat harnesses have agents but no orchestration substrate. **Nobody ships "the workflow comes with an operator."** Maestro is that operator layer.

- **One agent per workflow (1:1)** — not a super-agent watching everything. Each agent knows only its own runnable (schema, history, deps, failures): tight context, small blast radius, scales by addition.
- **Watches and diagnoses failures automatically** — failures arrive by webhook, with polling as a backstop, and wait in a durable queue. The agent root-causes each one against its own memory of past incidents.
- **Proposes fixes as reviewable diffs** — every change is a diff + rationale + confidence + an impact classification, surfaced in the cockpit for approval.
- **Applies changes under a governance rail you set** — green (autonomous within limits) / yellow (propose-then-wait) / red (stop and flag). Every apply takes a snapshot first and can be rolled back.
- **Talks back** — a per-Module chat is a natural-language entry point to each workflow ("why did the last run fail?"). Turn on **Allow invoke** and your next message runs the script.
- **Runs entirely on your own machine** — Postgres + your choice of compute (local Ollama, or hosted Claude, per agent and per verb-tier). With local compute, your workflows and data stay on the host.

## Core concept — the Module

A **Module** is the atom: a **runnable** (a script in some engine) **+** a 1:1 **operator agent** (auto-named after a composer, e.g. *Bach*) **+** its **config and memory**. Every capability in Maestro is a behavior of that pair, and each agent does five governance-gated things:

| Verb | What it does |
|------|--------------|
| **Watch** | Receive failure/health events for its runnable |
| **Diagnose** | Root-cause a failure (sharpened by recall of past episodes) |
| **Converse** | Answer questions about the runnable, and run it when you allow it |
| **Propose** | Draft a fix/feature as a reviewable diff with an impact classification |
| **Apply** | Execute the change — gated, snapshot-first, always reversible |

## Governance model

Every change to a runnable is gated by `effective_zone = the stricter of (the Module's autonomy ceiling, the change's impact)`:

- 🟢 **Green** — the agent may auto-apply changes whose impact stays green. Green is a deliberate, per-Module opt-in: it's the trust boundary.
- 🟡 **Yellow** (default) — the agent proposes and waits for a human approve in the cockpit.
- 🔴 **Red** — stop and flag; changes that touch network egress, exec or env are always red.

There is no silent autonomous apply outside an explicitly green Module, and every apply can be rolled back. The impact check is a set of rules over the diff, not a proof of safety, so make a Module green only when you would trust it to edit that script alone.

## Architecture

```
maestro/
├── adapters/      # EngineAdapter interface + WindmillAdapter (REST) — engines plug in here
├── agents/        # the LLM transport: Ollama and Claude
├── maestro/       # data layer: queries, connection pool, migration runner
├── orchestrator/  # the agent host — one FastAPI process, one operator agent per Module,
│                  #   the failure queue + drainer, the approval/apply gate, /ws
├── memory/        # embeddings (Ollama) for each Module's memory
├── frontend/      # the cockpit — a Next.js operator console
├── scripts/       # demo data, the live green-loop proof, a memory eval
├── docs/          # deploy runbook, decision records, proofs
└── infra/         # Docker Compose, SQL migrations, Prometheus/Grafana, systemd, backup
```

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

You need:

- Docker with Compose v2
- an NVIDIA GPU with the container toolkit, because the Ollama service asks for one. Without a GPU, remove the `deploy:` block from `ollama` in `infra/docker-compose.yml`. Local models will be slow.
- Node 22 for the cockpit

```bash
git clone https://github.com/ConnorRobinson13/maestro.git
cd maestro

# 1. Configure. POSTGRES_PASSWORD is the only value you need to start.
cp infra/.env.example infra/.env

# 2. Start the stack. Migrations run on every `up`.
docker compose -f infra/docker-compose.yml up -d --build

# 3. Download the default local models (about 18 GB).
docker exec infra-ollama-1 ollama pull qwen2.5:14b-instruct-q4_K_M
docker exec infra-ollama-1 ollama pull qwen2.5-coder:14b-instruct-q4_K_M
docker exec infra-ollama-1 ollama pull nomic-embed-text

# 4. Start the cockpit.
cd frontend && npm install && npm run dev   # http://localhost:3000
```

Then connect Windmill:

1. Open http://localhost:8000, create a workspace and put its name in `infra/.env` as `WINDMILL_WORKSPACE`.
2. Create a token under User settings → Tokens and set it as `WINDMILL_TOKEN`.
3. Run the `up` command again so the host picks both up.
4. In the cockpit, choose **New module**, browse the workspace and pick a script.

Before you rely on it:

- **Auth is off until you set it.** Set `MAESTRO_API_TOKEN` and `MAESTRO_WEBHOOK_SECRET` before anyone else can reach the host, then paste the API token into the cockpit's Settings. The read endpoints stay open either way, so keep the host on a private network.
- **The bundled Windmill cannot run Python by default.** Its workers start in native mode, which is enough to read and fix scripts. Set `WINDMILL_NATIVE_MODE=false` to run them.
- **To use Claude instead of local models,** set `CLAUDE_API_KEY` and choose Hosted Claude in a Module's settings.

The full runbook covers the error-handler webhook, private access, systemd and backups: [`docs/DEPLOY.md`](./docs/DEPLOY.md).

To upgrade, pull and run the `up` command again. The host will not start on a database that is behind its migrations.

## How it fits vs. the alternatives

| | What it is | Owns the workflow? |
|---|---|---|
| Engine error handlers (Windmill, n8n) | Retry/alert hooks on failure | No — they notify, they don't diagnose or fix |
| AI chat harnesses / agent frameworks | Agents with tools, no orchestration substrate | No — no workflow to own |
| **Maestro** | A 1:1 operator agent per workflow that watches, diagnoses, proposes, and applies fixes under a governance rail | **Yes** |

## Project status

**The latest release is [v1.0.0](https://github.com/ConnorRobinson13/maestro/releases/tag/v1.0.0).** `main` is ahead of it: see [Unreleased](./CHANGELOG.md#unreleased).

The whole loop works against a live Windmill: a failure arrives, the agent diagnoses it, drafts a fix, and applies it on a green Module or waits for you on a yellow one. The recorded run is in [`docs/U06_PROOF.md`](./docs/U06_PROOF.md). The attended test of the full deployed stack ([`docs/V1_ACCEPTANCE.md`](./docs/V1_ACCEPTANCE.md)) has not been run yet.

**Current limits**

- Windmill is the only engine, and only its scripts. Flows are not supported.
- One host process. Running several is not supported.
- Chat runs wait 30 seconds for a result. A longer script keeps going in Windmill.
- No notifications yet. The stack includes ntfy, but nothing sends to it.

This is **personal-first** — built for the author to run their own workflows — but it's MIT-licensed and self-hostable, so if the same "my orchestrator has no operator" gap has been bugging you, it might fit you too. More engines (n8n, Temporal), notifications and hosted secrets backends are on the roadmap.

See [`ROADMAP.md`](./ROADMAP.md) for the forward plan and [`STATUS.md`](./STATUS.md) for where things stand.

## Documentation

- [`DESIGN.md`](./DESIGN.md) — architecture and design decisions (the source of truth)
- [`docs/DEPLOY.md`](./docs/DEPLOY.md) — self-hosting runbook
- [`orchestrator/host/CONTRACT.md`](./orchestrator/host/CONTRACT.md) — the host API
- [`docs/adr/`](./docs/adr) — decision records
- [`ROADMAP.md`](./ROADMAP.md) · [`STATUS.md`](./STATUS.md) — plan and current state
- [`CONTRIBUTING.md`](./CONTRIBUTING.md) · [`CHANGELOG.md`](./CHANGELOG.md) · [`SECURITY.md`](./SECURITY.md)

## Contributing

Contributions and issues are welcome — see [`CONTRIBUTING.md`](./CONTRIBUTING.md). Please read [`DESIGN.md`](./DESIGN.md) first; it's the source of truth for the architecture.

## Security

Please report vulnerabilities privately — see [`SECURITY.md`](./SECURITY.md). Do not open a public issue for security reports.

## License

MIT © 2026 Connor Robinson — see [`LICENSE`](./LICENSE).
