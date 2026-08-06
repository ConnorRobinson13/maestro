# Maestro — Design Document

> **One-liner:** A self-hosted agent layer that gives every orchestration workflow its own operator agent — one that watches it, diagnoses failures, proposes and applies fixes, extends it, and is a natural-language way to talk to it.

---

## 1. Context — why this exists

Maestro began as a personal "AI operating system" — a catch-all orchestration system to run modules and operate the user's computer. That vision was too broad to ship solo, and the personal-AI-workspace space got crowded (OpenWebUI, Dify, LibreChat, AnythingLLM, and PewDiePie's Odysseus).

The pivot narrows to the one genuinely underserved seam: **orchestration engines have error handlers but no agents that *own* a workflow; AI chat harnesses have agents but no orchestration substrate.** Nobody ships "the workflow comes with an operator." Maestro is that operator layer.

**The product is the agent layer, not the engine.** Orchestration engines (Windmill, n8n, Temporal, …) are commodity dependencies that plug in behind an adapter. This keeps Maestro engine-agnostic, dodges single-vendor lock-in (and Windmill's AGPL/commercial-license constraints for any future productization), and means the differentiated, valuable part is the part we own.

This is **personal-first**: built for the author to use. The engine-agnostic boundary keeps the door open to productize later without re-architecting, but selling is not a current commitment.

---

## 2. Core concept

### The Module (the atom)
The core primitive is a **Module** = a **runnable** (a script/flow in some orchestration engine) + its **operator agent** + its **config/memory**. Every feature in Maestro is a behavior of this pair.

### One agent per Module (1:1)
Exactly one operator agent per Module — not one super-agent watching everything. Each agent knows only its own runnable (schema, history, deps, failures). Tight context, small blast radius, scales by addition. A higher-level fleet/cockpit view aggregates them later; the agent itself is always Module-scoped.

### Composer naming
Agents are named after composers (Bach, …). On Module creation an agent is **auto-assigned a composer name** from a curated list (graceful fallback like "Composer #N" when exhausted), and the name can be overridden. The platform name **Maestro** fits exactly: the maestro conducts an orchestra of composer-named agents across the orchestration.

---

## 3. The agent's job — five verbs

Everything an agent does is one of five verbs, in priority order:

1. **Watch** — receive failure/health events for its runnable.
2. **Diagnose** — root-cause a failure (read-only).
3. **Converse** — be the natural-language entry point to the Module.
4. **Propose** — draft a fix or new feature as a reviewable change.
5. **Apply** — execute the change, governance-gated.

**Apply is last and always gated.** No silent autonomous rewrites by default.

---

## 4. Architecture — three pluggable seams

Maestro's core is **headless** (an API/WebSocket contract). Three independent plug points sit behind interfaces, all following the same "default local, adapters for the rest" pattern:

### 4.1 Engine adapter (the keystone)
Each orchestration engine implements one small interface — five methods mapped to the verbs (Watch adds two cursor members alongside `poll_failures()`; see below):

| Method | Purpose | Verb |
|---|---|---|
| `poll_failures()` | failures out, self-deduplicating | Watch |
| `get_run_history(runnable)` | read run/error history | Diagnose / Converse |
| `get_source(runnable)` | read the runnable's definition | Diagnose / Propose |
| `invoke(runnable, args)` | run it | Converse |
| `write_source(runnable, patch)` | apply a change | Apply |

**Graceful degradation:** an engine that can't implement a method loses only that verb. No `write_source` → the agent is Propose-only (it diagnoses and drafts the fix; the human applies by hand).

**Watch is push-primary, poll-secondary.** Failures reach an agent two ways, normalized into the same `FailureEvent` and the same routing:
- **Push (preferred):** engines that can call us configure a native error handler to hit a Maestro webhook (`POST /module/failure`) — failures arrive as events the instant they fire, no latency, no wasted calls. For Windmill this is the **workspace/script error handler**. The webhook receiver lives in the **host** (FastAPI), not the adapter.
- **Poll (fallback, always on):** the adapter's `poll_failures()` polls run history on the host's clock. Kept for two reasons: (a) not every engine can push to us — polling is the lowest-common-denominator; (b) if Maestro is down when a failure fires, the push is lost forever — a periodic poll reconciles what the webhook missed. Push for latency, poll for completeness.
- A `WATCH_PUSH` capability gates this like the verbs: engines that can push run push-primary + poll-backstop; engines that can't run poll-only.
- **The poll path is three declared members, not a convention:** `poll_failures()`, `seed_cursor(cursor)` and the `watch_cursor` property. Dedup is the adapter's job — it advances an internal cursor past everything it returns — and the host seeds that cursor on restart from `MAX(occurred_at)` in the durable failure queue so a restart resumes rather than re-scanning. **A cursor is an ISO-8601 timestamp string whose lexicographic order is its chronological order**; the host and the queue compare cursors as plain strings, so an engine returning an opaque token or a numeric offset would break Watch silently. Adapters normalise. An adapter that does not declare `WATCH` is reported by the poller rather than skipped in silence — with no poll backstop it can only see failures the engine pushes, and if it declares no `WATCH_PUSH` either its Modules are unwatched entirely. An adapter that declares `WATCH` but raises `NotSupported` when polled is reported at ERROR: it is a broken adapter, not a degraded engine.

- **Discovery is automatic, Module-ification is opt-in.** The adapter can list *all* runnables an engine has, so onboarding shows everything available — but the user chooses which become Modules. No auto-spawning agents on every runnable (avoids noise, cost, surprise).

### 4.2 Compute provider (per-agent)
The runner does not provide compute; it routes each agent's LLM calls through a `ComputeProvider` interface. Compute is selectable **per-agent** (e.g. cheap local model for Watch/Converse, stronger API model for Diagnose/Apply).

- **Local hardware** = Ollama/vLLM provider pointed at `localhost`.
- **Offboard compute** = the *same* provider pointed at a remote GPU box's URL. Local vs offboard is just a config/endpoint difference — not a separate feature.
- **Hosted API** = Anthropic / OpenAI / OpenRouter provider.

### 4.3 Secrets store (pluggable)
Secrets (engine tokens, compute keys, channel tokens) live in **one store, referenced by handle, never inlined** in the `modules` table or logs.

- **Default:** local encrypted-at-rest secrets table / `.env`.
- **Stretch:** native adapters for AWS Secrets Manager, HashiCorp Vault, or delegating to the engine's own secret store.

---

## 5. Governance — the gate

Reuse the existing **green / yellow / red** model, mapped to verbs:

| Verb | Default zone | Rationale |
|---|---|---|
| Watch / Diagnose / Converse | **Green** | read-only, no side effects |
| Propose | **Green** | drafting a change is safe |
| Apply | **Yellow** (or **Red**) | waits for human approval; Red = blocked entirely (e.g. destructive ops) |

Per-Module, specific Apply actions can later be promoted to Green (trusted auto-fixes), but the **default for any code/state change is "propose then wait."**

Routing is **data-driven**: events/messages resolve to an agent by **Module identity** (which runnable failed, or which Module the user addressed) — not by hardcoded patterns. (This replaces the old static regex `rules.py`.)

---

## 6. Proposals & Apply

### Proposal = one standard artifact
When the agent drafts a change (verb 4) it produces: **a diff against the runnable's source + a plain-language rationale + a confidence level.** This single artifact is surfaced everywhere (rendered in UI, or summarized to a channel with approve/reject). Approving it triggers Apply. Uniform across all surfaces and engines.

### Apply is always reversible
Every Apply **snapshots the prior version first**, and any Apply can be **rolled back in one action**. Maestro keeps its *own* pre-Apply snapshot so rollback works identically across engines, regardless of whether the engine versions natively. No change is ever one-way.

### Apply is the most engine-variable capability
Apply means "translate a Proposal into whatever this engine accepts," per adapter:

- **Windmill** — full Apply. Source-as-code editable via REST API (preferred for a daemon) or the `wmill` CLI; native versioning, clean diffs. **Flagship full-loop engine.**
- **n8n** — partial at best. Workflows are JSON node-graphs via REST API, not source files; realistically **Propose-only or limited-Apply**.

We do not block the product on universal Apply. Windmill-first delivers the full self-healing loop; weaker engines still deliver ~80% of the value (Watch/Diagnose/Converse/Propose) even if a human pastes the fix.

---

## 7. Surfaces — config once, operate everywhere

The headless core supports multiple surfaces over the same contract:

- **UI** — home base. Surfaces everything: Module list/detail, agent status, event/log timeline, Proposal review/approve, rollback. Doubles as the **control plane** (wire a runnable to a Module, pick compute, set channels + governance defaults).
- **Channels** — reach. The agent comes *to* you (ntfy / Slack / email): "Module X broke, here's the diagnosis, approve fix? [y/n]." (You already run ntfy.)
- **CLI** — for terminal-native users.

**Adoption principle:** meeting people where they are matters. Config once in the UI, then the agent operates through your channels day-to-day, pulling you back to the UI only for deep looks. Both UI and channels are first-class; the UI is not merely config.

**Caution:** the rich "surface everything" cockpit is a big build — sequence it *after* the first working loop so it doesn't gate shipping. Deep-embedding into a host engine's own UI is possible but drags back coupling + AGPL-distribution cost → later/maybe, not default.

**Frontend ownership:** the frontend is a full greenfield redesign, owned by the author (via Claude design), decoupled from the core. The core's only obligation is a **clean, documented API + WebSocket contract** (Module list/detail, agent status, event/log stream, approval actions). That contract is the deliverable boundary between core work and design work.

---

## 8. Data model

Six tables capture the full persistence surface:

| Table | Holds |
|---|---|
| `modules` | name, engine adapter, runnable ref, compute choice, channels, governance defaults |
| `agents` | composer name, per-module agent state *(may fold into `modules` given 1:1)* |
| `events` | failures / health / conversations — the timeline |
| `proposals` | diff + rationale + confidence + status |
| `snapshots` | pre-Apply versions, for rollback |
| `memory` | per-Module vector store (pgvector + Ollama hybrid) |

**Memory is per-Module namespaced** — agent A cannot see agent B's memory. Each agent remembers past failures + what fixed them, the module's schema/deps, and conversation history. Sharpens diagnosis over time ("this error happened before; here's the fix that worked").

---

## 9. What transfers from the prior version

| Existing piece | Fate |
|---|---|
| `bach.py` + `/module/failure` endpoint | **Seed.** Generalize Bach from "the one repair agent" into the **Module agent class** every Module instantiates. Biggest head start. |
| `orchestrator/` (registry, approval, notifier, scheduler) | **Agent runtime/host** — loads every Module's agent, routes events, enforces governance, sends notifications. Consolidate the two existing runners (`orchestrator/main.py` + `agents/runner.py`) into one. |
| `rules.py` (static regex routing) | **Changes** → dynamic per-Module routing (see §5). |
| Memory system (pgvector + Ollama: capture/extract/recall) | **Transfers** as the per-Module agent brain. |
| Frontend (the prior version's `AgentsView`/`ServiceMapView`) | **Redesigned and replaced** (see §7) — the old views were deleted; today's cockpit is `frontend/src/components/console/` over the `@/lib` React/WS plumbing. |
| Mahler (PM agent) | **Dumped** — manages a GitHub board, not a runnable; orthogonal artifact of a prior version. |
| music-radar agent | **Dumped.** A trivial throwaway runnable is enough to test the loop. |

---

## 10. Tech stack

Reuse everything; add zero new core tech for the MVP.

- **Python + FastAPI** — orchestrator/agent host
- **Postgres + pgvector** — data + memory
- **httpx** — adapter HTTP calls
- **React** — redesigned UI

---

## 11. MVP — one vertical slice

The thinnest end-to-end loop that validates the thesis:

> One test runnable in **Windmill** → one composer agent → it **Watches** a real failure → **Diagnoses** → **Proposes** (diff + rationale) → **renders in a thin UI** → user **approves in UI** → it **Applies** via Windmill API → **rollback works.**

Scope: one engine adapter (Windmill), one compute provider, **UI-only** (no channels), no cockpit. If this single loop works, the idea is validated; everything else is breadth on top.

### Build order (adapter-first — everything downstream depends on talking to the engine)
1. **Windmill adapter** (the five methods)
2. Generalize **Bach → Module agent class**
3. Wire the **orchestrator host** to load it + route a failure event
3.5. **Harden Watch** — a durable `failure_queue` + bounded `Drainer` pool so no failure is ever lost (ingest-then-return; retry/backoff → dead-letter; per-Module serialization). Also the shared-adapter concurrency answer.
4. **Diagnose → Propose** producing the diff artifact
5. **Snapshot + Apply + rollback**
6. **Thin UI** to view/approve

---

## 12. Repo strategy

Evolve the existing `maestro` repo (preserves git history + transferable code) — **no greenfield restart**. Prune hard: delete the dumped agents (Mahler, music-radar agent), the old service-map frontend views, and anything tied to the prior vision.

---

## 13. Deferred / stretch

- Channels (ntfy/Slack/email) as a surface — deferred past MVP.
- The full "surface everything" cockpit UI.
- Additional engine adapters (n8n, Temporal, Prefect).
- Secrets backends: AWS Secrets Manager, Vault.
- Productization (sell/OSS/distribute) — kept architecturally possible via the engine-agnostic boundary, not currently committed.
- Autonomous Apply (Green-by-default auto-fix) — last, and maybe never default.

---

## 14. Open questions — RESOLVED

- ~~Does `agents` stay its own table or fold into `modules`?~~ → **Folded into `modules`** (migration 004: `composer_name`, `agent_state`, `compute_config`, `apply_zone`). Strict 1:1 confirmed.
- ~~Windmill Apply mechanism: REST vs `wmill` CLI?~~ → **REST** (`adapters/windmill.py`: `POST scripts/create` with `parent_hash = base_version` as the native concurrency token).
- ~~Exact shape of the API/WS contract?~~ → **Frozen in code** — server serializers `orchestrator/host/serialize.py`, client types `frontend/src/lib/types.ts`. Made an explicit, drift-checked artifact by ROADMAP U-02.

**Forward plan:** the end-to-end path to v1 lives in [`ROADMAP.md`](./ROADMAP.md).
