# Status

> **Where we are right now.** Not a history — per-unit detail lives in the `**Done (date):**` blocks in
> [`ROADMAP.md`](./ROADMAP.md), shipped-release notes in [`CHANGELOG.md`](./CHANGELOG.md), architecture in
> [`DESIGN.md`](./DESIGN.md). Keep this file short: if a line is no longer what someone needs to know on
> arriving, delete it rather than appending below it.
>
> _Last updated: 2026-12-29_

## Where we are

**v0.1.0 is tagged and the thesis is proven live.** A real Windmill failure flows through the durable
queue to a diagnosis by a local LLM, becomes a diff + rationale + confidence + impact classification,
and — on a green-zoned Module — auto-applies to live Windmill and rolls back, all operated from the
cockpit. U-06 is the recorded proof ([`docs/U06_PROOF.md`](./docs/U06_PROOF.md)): 37s end-to-end, the fix
authored by qwen2.5-coder rather than scripted, zero production-code changes to make it pass.

**34 of 35 roadmap units are done** — Phases 0 through E complete. That covers the six-table schema and
the Windmill adapter, the per-Module operator agent and its five verbs, the consolidated FastAPI host,
the durable failure queue + drainer, snapshot/apply/rollback with drift detection, the full live cockpit,
per-Module pgvector memory, tier-aware compute, cost + Prometheus observability, the versioned migration
runner, and a containerized compose stack with a deploy runbook and backups.

## What's left

**One unit: U-25 — v1 acceptance.** An attended, live end-to-end proof on the deployed stack, scripted
step-by-step in [`docs/V1_ACCEPTANCE.md`](./docs/V1_ACCEPTANCE.md). Connor-run; it needs a live stack, so
the loop can't close it unattended. Everything it depends on is already shipped.

**Known blocker for that session:** these Windmill workers run in NATIVE_MODE and can't execute `python3`
jobs, so a flow that must actually *run* needs worker tags fixed first. `docs/V1_ACCEPTANCE.md` §0.4 is
the preflight that catches this before it strands the session.

**Two decisions**, each waiting on Connor:

- Flows can be onboarded, but the Windmill adapter only reads scripts
  ([#28](https://github.com/ConnorRobinson13/maestro/issues/28)).
- The chat's Allow invoke switch does nothing
  ([#29](https://github.com/ConnorRobinson13/maestro/issues/29)).

**On the next deploy**, run `python -m maestro.migrate`: `014` and `015` are new.

## Standing constraints

- **The green-ceiling promotion is the trust boundary, not the impact classifier.** `classify_impact` is a
  regex heuristic over diff text with no dependency graph — a secondary floor, not an airtight filter. It
  RED-rails egress/exec/env and gates GREEN on no-new-call-identifiers plus change size, but promoting a
  Module to green should stay a deliberate per-Module decision. Real scope/compatibility safety arrives
  with the dependency-map classifier (post-v1).
- **Prompt injection:** every Module-derived input reaching an LLM is nonce-fenced. The rules and the trust
  model live in [`docs/adr/0001-fence-all-module-derived-prompt-context.md`](./docs/adr/0001-fence-all-module-derived-prompt-context.md).
- **Frontend** is a greenfield redesign owned by Connor, separate from core.
- **Deferred to post-v1** (see `ROADMAP.md`'s Phase F list): channels (ntfy/Slack), n8n and Temporal
  adapters, Vault/AWS secrets backends, additional Windmill *instances*.

## Accepted residuals

All three are real, all three are backstopped, none blocks v1. Tracked here because they are invisible
in the code and would otherwise be rediscovered the hard way.

- **An Apply is not a distributed transaction.** The snapshot, the apply event and the
  `applied_version` stamp now commit as ONE transaction, so the record is never half-written and
  nothing has to reconcile it after the fact. But no database can roll Windmill back: a crash between
  `write_source` returning and that commit leaves the runnable changed with *nothing* recorded — not
  even the snapshot, which is issued inside the same scope. Recovery there is Windmill's own version
  history, by hand. This is the deliberate shape: one clean unrecorded state instead of several
  partial ones, each needing its own recovery path.
- **Rollback drift detection degrades to a blind restore** against a version-less engine, whose
  `get_source` reports no live version to compare the stamp against. No longer reachable through a
  half-written Apply — an applied proposal always carries its stamp. Still backstopped by the
  `base_version=live.version` parent-hash anchor plus the adapter's `EngineConflict`, and not
  client-triggerable — both values are server-trusted.
- **Single-host drainer.** The DB claim (`FOR UPDATE SKIP LOCKED` + a per-Module CTE) is already
  multi-drainer-safe, but startup `reclaim_processing()` assumes one host. Going multi-host is mostly a
  deployment concern. Separate per-workspace pools and parallel per-adapter polling are deferred until
  real load justifies them.
