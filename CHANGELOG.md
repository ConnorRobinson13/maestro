# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- **Light cockpit.** The operator console has a new look: a light ground,
  hairline rules, square corners, and self-hosted Fraunces, ET Book and IBM Plex
  Mono in place of the Google Fonts. Crimson now only means negative, failed or
  destructive. Appearance only: no behavior changed.

### Fixed

- **A stopped Apply is recorded instead of crashing.** The database did not
  accept the `blocked`, `conflict` and `failed` proposal statuses, so approving
  one returned a 500. Run the migrations after upgrading (`014`). (#3)
- **Failures go to the right agent when workspaces share a path.** Two Modules on
  the same runnable path in different workspaces are told apart, and each
  workspace keeps its own poll position. When it is unclear which Module owns a
  failure, it is stored unrouted. (#4)
- **Failures without a job id are all kept.** Every one after the first used to be
  dropped as a duplicate. Needs migration `015`. (#5)
- **A dead-lettered failure stores its real attempt count.** It was one short.
  Replaying a failure that is not dead or waiting to retry now returns a 409. (#6)
- **A slow model no longer freezes the host.** Model and embedding calls run off
  the event loop, so the cockpit and the other workers keep going. (#7)
- **Two settings switches that did nothing are gone.** "Notify me on red-zone
  flags" and "Require reviewed check on yellow applies" were never wired up. The
  reviewed check is still required on every yellow apply. (#8)
- **Two decisions on one proposal can no longer collide.** A second approval, or a
  rejection during an apply, gets a 409. An apply that lost the race no longer
  overwrites the one that landed, which made it impossible to roll back. (#9)
- **A webhook body that is not a JSON object gets a 422.** It used to be a 500. (#10)
- **Overlapping changes to Modules can no longer leave agents out of date.** A slow
  reload could finish after a newer one and put the old settings back. (#13)
- **Allow invoke runs the script.** The chat switch did nothing. Now the next message
  runs the script once, with any JSON in it as arguments, and the agent replies about
  the result. It turns itself off after each message. (#29)
- **Onboarding no longer offers flows.** Maestro can only read and write scripts, so
  a flow's agent reported it as gone. (#28)
- **The board says when a Module has a proposal waiting.** The link to it was
  there but never appeared. (#27)
- **Onboarding no longer shows runnables from the workspace typed before.** A list
  still loading when the workspace was edited used to appear anyway. (#14)

### Removed

- The Ronin logo, from the masthead, the fleet page and the browser tab icon.
  The tab icon is now a Game of Life glider, matching the backdrop.

## [1.0.0] - 2026-08-05

First public release. Everything 0.1.0 proved is now hardened at the seams: the
data layer commits as a unit, the adapter interface declares what the core is
allowed to depend on, and the cockpit distinguishes the failures an operator has
to act on differently.

### Added

- **Unit of work + connection pool** (`maestro.db.session`). `transaction()`
  composes several writes into one commit, and every query helper accepts a
  `session=`. Connections come from a pool that proves them alive on checkout,
  so a database restart self-heals.
- **Schema-version guard.** The host refuses to start when the database is
  behind the code it ships, and `GET /health` carries the applied schema version
  — a green `/health` can no longer coexist with schema drift.
- **`RunnableNotFound` at the adapter seam.** A deleted runnable is now
  distinguishable from an engine having a bad day: one means re-onboard or
  archive the Module, the other means retry. The core branches on the seam's own
  type, never on a status code, so an engine that speaks no HTTP is equally
  diagnosable.
- **Declared Watch poll protocol.** `poll_failures()`, `seed_cursor()` and
  `watch_cursor` are part of the interface rather than members discovered by
  reflection, with the cursor-ordering contract stated at the seam. An adapter
  that cannot poll is reported instead of silently skipped.
- **Unassessable proposals read as unassessable.** "I could not assess this
  change" and "I assessed this change and it is risky" are different facts, and
  the cockpit now shows them differently. The zone math is unchanged — an
  unassessable change still blocks — and the distinction is carried by a
  machine-readable verdict rather than by matching prose.

### Changed

- **Apply is atomic.** The pre-apply snapshot, the apply event and the
  applied-version stamp commit as one transaction, so a crash can no longer
  leave a half-written record that recovery has to reason about. The
  compensating reconciliation this replaced is gone.
- **One owner for the apply lifecycle.** Applying or rolling back a proposal
  goes through a single module that takes an id and an approval and returns an
  outcome; the HTTP route only maps that outcome and broadcasts. The governance
  gate is a named, separately testable decision.
- **One owner for the cockpit's stale-response rule.** A late response can only
  be written while the screen it was fetched for is still the screen on show —
  enforced in one place instead of four hand-rolled idioms, and applied to
  WebSocket deltas through the same seam.
- **Rollback survives navigation.** The Roll back and Force affordances derive
  from server state rather than from client-side action history, so they remain
  available after leaving a proposal and returning, and across a page reload.
- **Typed client errors.** The cockpit's HTTP client raises distinct errors for
  a drift conflict and for a missing operator token, so no view code inspects an
  error payload's shape to decide whether to offer a force.

### Fixed

- The end-to-end green-loop proof provisions and tears down its own fixtures, so
  it no longer depends on a long-lived row in a shared database.
- The ReDoS guards assert sub-quadratic growth rather than a wall-clock budget,
  which removes a class of false failures under machine load.

## [0.1.0] - 2026-07-22

First tagged release. The end-to-end thesis is proven: a real failure flows from
the engine through diagnosis to an approved (or, for a green Module, auto-applied
and reversible) fix, all operated from the cockpit.

### Added

- **The Module** — a runnable + a 1:1 operator agent (composer-named) + its
  config and memory, with five governance-gated verbs: Watch, Diagnose,
  Converse, Propose, Apply.
- **Windmill engine adapter** behind an `EngineAdapter` interface, so the core
  stays engine-agnostic.
- **Durable failure intake** — a `failure_queue` with a bounded drainer pool
  (per-Module serialization, exponential backoff, dead-letter queue + replay),
  fed by both a failure webhook and an always-on poll backstop, so no failure
  event is lost.
- **Diagnose → Propose** — fixes drafted as a diff + rationale + confidence + a
  deterministic impact classification.
- **Governance gate** — `effective_zone = stricter of (Module ceiling, impact)`;
  green auto-applies within rails, yellow proposes-then-waits, red stops and
  flags. Prompts are nonce-fenced against injection.
- **Snapshot + Apply + rollback** — every apply is snapshot-first and reversible,
  with drift detection and parent-hash conflict (409) protection.
- **The cockpit** — a Next.js operator console that fully operates the live host:
  fleet view with filters, module detail (recent failures, memory panel, inline
  config), live proposal review/approve/reject/rollback, DLQ replay, per-Module
  converse, onboarding/bulk-onboard, a first-run guided tour, an archived-modules
  page, and fleet/agent LLM-spend views. Live updates over WebSocket.
- **Per-Module hybrid memory** (pgvector + Ollama, FTS fallback); diagnosis cites
  recalled prior episodes.
- **Tier-aware compute**, per agent and per verb — local Ollama or hosted
  Claude (Anthropic) — with per-model cost accounting.
- **Observability** — every LLM call recorded on its event; open `GET /costs`
  (per-Module + fleet) and a Prometheus `GET /metrics` endpoint, with a
  provisioned Grafana dashboard in the compose stack.
- **Ops** — a versioned migration runner (`python -m maestro.migrate`), a
  fully containerized compose stack that auto-applies migrations on `up`, a
  self-hosting runbook (`docs/DEPLOY.md`), and an atomic backup script + timer.

[Unreleased]: https://github.com/ConnorRobinson13/maestro/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/ConnorRobinson13/maestro/compare/v0.1.0...v1.0.0
[0.1.0]: https://github.com/ConnorRobinson13/maestro/releases/tag/v0.1.0
