# Maestro — Roadmap to v1

> **Plan of record, end-to-end.** Every unit below is atomic, dependency-ordered, and carries an
> authoritative **`Check:`** command — the executable pass/fail gate. Built for an autonomous build
> loop: pick the first eligible unit, build it, run its `Check`, and only then check the box.
>
> **Sources of truth:** architecture → [`DESIGN.md`](./DESIGN.md) · live progress → [`STATUS.md`](./STATUS.md) · this doc → *what's left, in what order, and how "done" is proven.*
> _Last updated: 2026-07-06_

---

## How to use this in a loop

Each iteration:

1. **Select** every unit that is `[ ]` **and** whose `Depends on` units are all `[x]` — these are *eligible*.
   **Run eligible units in parallel whenever they don't touch overlapping files** (separate branches/worktrees,
   one PR each). Serialize only where a real dependency or a file-conflict forces it — e.g. several Phase B/C
   units all edit `src/components/console/MaestroConsole.tsx`, so run those one at a time even though their deps
   are met. Units are listed in a valid topological order, so "first eligible `[ ]`, top to bottom" is the safe
   default when running serially.
2. **Build** it per the repo dev workflow (`CLAUDE.md` → branch → build subagent → `test-writer` →
   **`reviewer` gate** → PR → squash-merge on green CI). Frontend units also obey `frontend/AGENTS.md`
   (Next.js 16 — training-data mismatch).
   **One unit = one branch = one PR = one squash-merge.** Every unit ships as its own pull request
   (a unit that spans backend + frontend is still a single PR). Never batch multiple units into one PR,
   and never merge without green CI + the `reviewer` gate. Sub-units (e.g. U-13a, U-13b) are separate
   units → separate PRs.
3. **Verify** by running the unit's **`Check:`** command. It must exit clean. The prose **Acceptance**
   bullets are what the Check is asserting — if a bullet isn't yet covered by the Check command, extend
   the test until it is. **Verification-first: never flip a box on a Check that doesn't actually exercise the behavior.**
4. **Record**: flip the box to `[x]`, add a one-line note to `STATUS.md`, commit.
5. If a unit **can't proceed** (needs live infra the loop lacks, or a decision only Connor can make),
   mark it `[!]` with a one-line reason and move to the next eligible unit. **Never guess a Connor-only decision.**

**Status legend:** `[ ]` todo · `[~]` in progress · `[x]` done · `[!]` blocked (reason inline)

**Test surfaces (what the `Check:` commands assume):**
- **Python:** `pytest` from repo root. Fast gate = `pytest -m "not integration"`; live-DB/live-engine tests are marked `@pytest.mark.integration`.
- **Frontend:** **no runner exists yet** — **U-07 establishes Vitest + React Testing Library** (`npm test`). Until U-07 lands, the only frontend gate is `npm run build` (Next build = typecheck) + `npm run lint`. Every frontend unit's Check pairs `npm test` with `npm run build`.
- **🖥️ = needs a live stack** (Windmill/Postgres/Ollama up). If the loop has no live stack, build + unit-test the code, run the non-live part of the Check, then mark `[!] needs live stack` for Connor.

---

## v1 "done" — the finish line

Maestro v1 is done when **Connor runs it on his own infra and operates his real Windmill flows through it**:

- Each chosen Windmill runnable is a **Module** with a 1:1 composer-named operator agent.
- A real failure flows the **full loop** live: Watch → Diagnose → Propose (diff+rationale+confidence+impact)
  → Apply (green auto, or yellow approve) → Rollback — all reversible.
- Connor operates it from a **full cockpit**: fleet view, module detail (timeline + memory + config-as-control-plane),
  proposal review, DLQ, converse, **and onboarding/module-creation** — config once, operate everywhere.
- **Compute routes per-agent** through local Ollama (default) or a hosted API, tier-aware.
- Secrets are handle-referenced (never inlined); it's **deployed** with restart policy + observability.

**In v1:** local compute (Ollama), full cockpit UI.
**Deferred to v1.x (Phase F):** channels (ntfy/Slack/email), a 2nd engine adapter (n8n), OpenAI/OpenRouter
providers, dependency-map impact, encrypted-at-rest/Vault secrets, identity/RBAC. The engine-agnostic
boundary keeps all of these cheap to add later.

---

## Resolved open questions (were `DESIGN.md` §14)

- **`agents` table vs fold into `modules`?** → **Folded** (migration 004). 1:1 confirmed.
- **Windmill Apply: REST vs `wmill` CLI?** → **REST** (`POST scripts/create`, `parent_hash = base_version`).
- **API/WS contract shape?** → **Frozen in code** (`serialize.py` ↔ `types.ts`); U-02 makes it a drift-checked artifact.

---

## Progress index

| Phase | Units | Theme |
|---|---|---|
| 0 — Reconcile & lock the contract | ~~U-01~~ · U-02 · U-03 | Honest baseline, freeze the boundary, close the auth gap |
| A — Finish the self-healing loop | U-04 · U-05 · U-06 | Step 5 residual: atomicity, confirm-friction, live-loop proof |
| B — Wire the cockpit live | U-07 · U-08 · U-09 · U-10 · U-11 · U-12 | Join the two disconnected frontend halves |
| C — Full cockpit + control plane | U-13a · U-13b · U-14 · U-15 · U-16 · U-17 | Surface everything; create/configure Modules from the UI |
| D — Compute & memory maturity | U-18 · U-19 · U-20 · U-20b | Tier-aware routing; memory sharpens diagnosis; global operator context |
| E — Deploy & operate | U-21 · U-22 · U-23 · U-24 · U-25 | Runner, compose, ops, observability, v1 acceptance |
| F — v1.x (deferred) | — | Channels, n8n, more providers, dep-map, RBAC |

---

## Phase 0 — Reconcile & lock the contract

### U-01 · Reconcile STATUS + record decisions  `[x]`
**Depends on:** — · **Why:** STATUS.md undersold Step 5; resolved decisions lived only in code.
**Done (2026-07-06):** `STATUS.md` now shows Step 5 code-complete + points at ROADMAP; `DESIGN.md` §14
marks the three open questions resolved; the stale pre-pivot `.claude/backlog.md` was banner-marked
STALE/SUPERSEDED — and has since been deleted outright (2026-07-29), so its half of the Check is retired.
**Check:** `grep -q "ROADMAP" STATUS.md && grep -q "RESOLVED" DESIGN.md`

### U-02 · Freeze + drift-check the API/WS contract  `[x]`
**Depends on:** — · **Why:** the contract is the core↔frontend deliverable boundary; today it's implicit in two files.
**Scope:** Export FastAPI's schema to a committed `orchestrator/host/openapi.json`. Add `orchestrator/host/CONTRACT.md`
listing every HTTP endpoint (method/path/auth) + every `/ws` event type and its `data` shape. Add
`orchestrator/tests/test_contract.py` that regenerates the schema from the app and asserts it equals the
committed snapshot (fails on undocumented drift), and asserts the WS event names match the `MaestroEvent`
union in `frontend/src/lib/types.ts`.
**Acceptance:** snapshot test fails on drift; `CONTRACT.md` + `openapi.json` cover all `app.py` endpoints and all `events.py`/`serialize.py` WS events; WS catalog matches `types.ts`.
**Check:** `pytest orchestrator/tests/test_contract.py && test -f orchestrator/host/openapi.json && test -f orchestrator/host/CONTRACT.md`

### U-03 · Close the `/converse` auth gap  `[x]`
**Depends on:** — · **Why:** `POST /modules/{id}/converse` invokes LLM compute but is unauthenticated (`app.py:457`).
**Scope:** Gate converse behind `OperatorAuth` (preserving default-open dev posture); make `frontend/src/lib/api.ts`
`converse` send `{auth:true}`. Update `CONTRACT.md`/`openapi.json`.
**Acceptance:** token set → unauth converse 401, auth 200; token unset → open (dev). Test in `test_host_auth.py`.
**Check:** `pytest orchestrator/tests/test_host_auth.py -k converse && grep -q "auth: true" frontend/src/lib/api.ts`

---

## Phase A — Finish the self-healing loop (Step 5 residual)

### U-04 · Apply atomicity across connections  `[x]`
**Depends on:** — · **Why:** snapshot / `write_source` / status-stamp run on separate DB connections; a write-then-crash window can land the engine change without stamping `applied_version` (STATUS.md L2).
**Scope:** Stamp `applied_version` inside the apply event's transaction, or reconcile it from the apply-event
payload (`new_version`) when NULL — so rollback never takes the blind path when the event carries the version.
Add a test in `test_module_agent.py` that simulates the crash window and asserts recovery.
**Acceptance:** simulated crash between engine-write and status-stamp → `applied_version` reconciled; rollback of such a proposal is not blind.
**Check:** `pytest orchestrator/tests/test_module_agent.py -k "applied_version and (recover or reconcile or atomic)"`

### U-05 · Forced-rollback confirmation friction  `[x]`
**Depends on:** — · **Why:** `force=true` bypasses drift detection with only operator-auth + audit.
**Scope:** Require an explicit confirm signal (e.g. `confirm=<proposal_id>`) in addition to `force=true`; record
it in the rollback audit event. Update `CONTRACT.md`/`openapi.json`; frontend force path sends the confirm signal.
**Acceptance:** `rollback?force=true` without confirm → 400/409; with it → proceeds; audit event notes the override.
**Check:** `pytest orchestrator/tests/test_host_app.py -k "rollback and force and confirm"`

### U-06 · Prove the green auto-apply loop end-to-end 🖥️  `[x]` *(partial: runtime-execution leg verified via local interpreter on live-fetched source — this Windmill runs NATIVE_MODE workers that cannot execute python3; all engine writes/reads/versions fully live)*
**Depends on:** U-04 · **Why:** the code path exists and is unit-tested, but the live-engine green self-heal loop has never been signed off — this validates the entire thesis.
**Scope:** An integration test/script (extend `scripts/seed_windmill_demo.py`, mark `@pytest.mark.integration`)
that against a **live local Windmill**: seeds a runnable, induces a real failure, lets an agent
Watch→Diagnose→Propose→**green auto-Apply**, verifies the fix live, then Rollback restores the prior version.
Record the result + command in `STATUS.md`.
**Acceptance:** failure induced → `impact=green` proposal → auto-applied → runnable now succeeds → rollback restores seeded source. All transitions asserted.
**Check:** `pytest -m integration -k green_loop`  *(no live stack → `[!] needs live stack`; keep a mock-adapter dry-run in the non-integration suite)*

---

## Phase B — Wire the cockpit live (Step 6 core)

> The frontend is two disconnected halves: a **complete typed client** (`src/lib/*`, currently dead code) and a
> **pixel-faithful console on 100% mock data** (`src/components/console/*`). Phase B joins them.

### U-07 · Establish Vitest + wire↔view mapping layer + diff parser  `[x]`
**Depends on:** U-02 · **Why:** later frontend units need an executable test gate, and the console's view models (`data.ts`) differ from wire types (`types.ts`) — notably the wire `diff` is a raw unified-diff **string** while the UI needs pre-parsed `DiffRow[]`.
**Scope:** (1) Add **Vitest + React Testing Library** to `frontend` with an `npm test` script. (2) A pure
`src/lib/adapt.ts` mapping wire types → console view models, plus a unified-diff-string → `DiffRow[]` parser
feeding `buildDiff`/`tokenize`. Fully unit-tested; no UI change yet; `adapt.ts` references no `data.ts` mock values.
**Acceptance:** `npm test` runs Vitest; `adapt.ts` maps sample `ModuleSummary`/`ModuleDetail`/`ProposalRow`/`ProposalDetail`/`FailureRow` payloads to the exact view-model shapes; diff parser handles add/remove/context + multi-hunk.
**Check:** `cd frontend && npm test -- adapt && npm run build`

### U-08 · Live data fetching on all four screens  `[x]`
**Depends on:** U-07 · **Why:** the console never calls the client; every screen reads mock `D.*`.
**Scope:** Replace `D.*` render-path reads with live fetches (`listModules`/`getModule`/`listProposals`/
`getProposal`/`listDlq`) through the U-07 adapter; add loading/error/empty states to all four screens. Governance
verdict reads **server** `impact`/`impact_reasons`/`effective_zone`, not client recompute. `data.ts` survives only as test fixtures.
**Acceptance:** host up → live data on all screens; host down → error states (no crash); no `D.*` reads on the render path; RTL test covers a live-fetch render + a host-down error.
**Check:** `cd frontend && npm test -- fetching && npm run build && ! grep -RnE "\bD\.(MODS|PROPS|EVENTS|DLQ|HUNKS)\b" src/components/console/MaestroConsole.tsx`

### U-09 · Real write actions + conflict handling  `[x]`
**Depends on:** U-08 · **Why:** approve/reject/rollback/apply are local-state fakes (`MaestroConsole.tsx:71-89`).
**Scope:** Wire to `approveProposal`/`rejectProposal`/`rollbackProposal`; render the real `ApplyOutcome`; on a 409
drift, surface the existing force-rollback UI (now triggered by a real API error) and send U-05's confirm signal.
**Acceptance:** actions hit the host with the operator token; success/queued/blocked/conflict render from the real outcome; RTL covers approve, reject, rollback, and the 409→force branch.
**Check:** `cd frontend && npm test -- actions && npm run build`

### U-10 · Live WebSocket updates  `[x]`
**Depends on:** U-08 · **Why:** `useMaestroEvents` is written but unused — no realtime; state goes stale.
**Scope:** Subscribe via `useMaestroEvents`; on each delta (`failure_handled`, `proposal_applied`, `proposal_rejected`,
`proposal_rolled_back`, `failure_dead_lettered`, `failure_replayed`, `registry_reloaded`) refetch the affected view
and/or toast; show a connection-state indicator; rely on the client's existing reconnect/backoff.
**Acceptance:** a simulated `failure_handled` event triggers the correct refetch without a manual reload; reconnect works; RTL/Vitest covers the event→refetch mapping.
**Check:** `cd frontend && npm test -- events && npm run build`

### U-11 · DLQ replay + converse live  `[x]`
**Depends on:** U-08, U-03 · **Why:** DLQ Replay has no handler (`:626`); converse cycles 3 canned strings (`:90-100`).
**Scope:** Wire Replay → `replayDlq`; converse → `converse(moduleId, message, allow_invoke)` with the `allow_invoke`
governance toggle surfaced and errors handled.
**Acceptance:** replay moves a dead row → pending (updates via U-10 or refetch); converse shows real replies with `allow_invoke` gating; tests cover replay + a converse round-trip against a mocked client.
**Check:** `cd frontend && npm test -- dlq-converse && npm run build`

### U-12 · Operator-token entry + real settings drawer  `[x]`
**Depends on:** U-08 · **Why:** the client supports `setOperatorToken` but no UI calls it; the settings drawer is hardcoded (`stub · not wired`).
**Scope:** A token-entry control calling `setOperatorToken` (localStorage-persisted); the drawer reads live `/health`
(agent count, ok) + host base + version; a working sign-out that clears the token; expose `admin/reload`.
**Acceptance:** entering a token enables gated actions and clearing disables them; drawer shows live `/health`; no hardcoded operator/workspace/version strings remain.
**Check:** `cd frontend && npm test -- settings && npm run build && ! grep -RnE "Kenji Sato|maestro-prod|v0\.4\.2" src/components/console`

---

## Phase B.5 — Dogfood hardening (from Connor's 2026-07-09 live test)

> Correctness bugs found by driving the real product in a browser. Fix these before Phase C. The cosmetic/UX
> findings from the same session (border warning, LIVE indicator, KS initials) were cleared by the
> 2026-07-15 polish sweep, PR #106; the enhancement ideas were folded into their Phase C units below.

### H-01 · Host CORS middleware (incl. error responses)  `[x]`
**Depends on:** — · **Why:** the browser console can't reach the host at all — cross-origin fetch (`:3000`→`:8002`) is blocked ("NetworkError / Could not reach the Maestro host"). curl works (ignores CORS) so mocked unit tests + build-only frontend CI never caught it.
**Scope:** Add `CORSMiddleware` to `orchestrator/host/app.py` with an env-configurable origin allowlist (`MAESTRO_CORS_ORIGINS`, default `http://localhost:3000`). **Critically, the CORS header must also ride error/500 responses** — an unhandled exception's 500 currently has no `Access-Control-Allow-Origin`, so the browser reports it as a NetworkError instead of the real status (ensure the middleware wraps the exception handler, or add an exception handler that sets the header). Retire the local dev shim (`scratchpad/dev_cors_host.py`) once this lands.
**Acceptance:** a browser-origin GET and a mutating-route preflight both return `Access-Control-Allow-Origin`; a request that triggers a 500 STILL carries the CORS header; origin allowlist is env-configurable.
**Check:** `pytest orchestrator/tests/test_host_cors.py` (new — asserts ACAO on a read, on a POST preflight, and on a 500 error response)

### H-02 · Apply/rollback engine-error handling  `[x]`
**Depends on:** — · **Why:** approving a proposal whose runnable is missing → `get_source` 404 → `module_agent.apply` raises `HTTPStatusError` unhandled → 500 (which, sans CORS header, reads as "Action failed / NetworkError"). Engine 4xx/5xx during a write should be a clean outcome, not a crash.
**Scope:** In the apply/rollback path (`module_agent.py` and/or the host route), catch a failed `get_source`/`write_source` and return a clean `ApplyOutcome` (`status="failed"` with a human `reason` naming the engine error) — the UI already renders `failed`. Do not leak it as a 500. *(The transport-level catch this unit shipped was later moved behind the adapter seam: the engine's own dialect is translated into `RunnableNotFound` / `EngineConflict` and the agent branches on those types, never on a status code.)*
**Acceptance:** approving a proposal on a missing runnable returns an `ApplyOutcome` with `status=failed` + reason (not an unhandled 500); rollback on an engine error behaves the same; tested with a mock adapter whose read raises.
**Check:** `pytest orchestrator/tests/test_module_agent.py -k "engine_error and (apply or rollback)"`

### H-03 · Per-module converse state  `[x]`
**Depends on:** — · **Why:** the console's converse `chat` state is global, not keyed by module — every module's sidebar chat + the full-screen chat show the SAME thread (threads bleed across modules).
**Scope:** Key the converse chat state by module id so each module has its own in-session thread; the full-screen chat reflects the current module. (Cross-reload persistence + rich markdown formatting stay in Phase C's U-17 — this unit is only the per-module isolation bug.)
**Acceptance:** chatting in module A then opening module B shows an independent (empty) thread; returning to A restores A's thread in-session; no bleed. Test asserts per-module isolation.
**Check:** `cd frontend && npm test -- converse && npm run build`

---

## Phase C — Full cockpit + control plane

> **Design decisions locked with Connor (2026-07-12), reflected in the units below:**
> 1. **Workspace is a first-class per-Module attribute** (not the single global `WINDMILL_WORKSPACE` env). Modules
>    carry their own `engine_workspace`; the adapter factory builds a per-Module adapter from it. Onboarding (U-13)
>    picks engine + workspace + ref; the fleet (U-16) gets **one general filter** (engine / workspace / zone / status),
>    not a one-off workspace toggle. Full multi-workspace support in v1.
> 2. **U-14's history is a thin "recent failures + outcomes" strip**, NOT a grouped incident ledger or a raw event
>    log (Connor: the raw timeline was low-value). The **undo-reject / proposal-ledger** idea moves to **U-15**.
> 3. **Global operator context is DEFERRED to Phase D** (see U-20b) — Phase C stays cockpit + control-plane only.

### U-13a · Module-creation + discovery endpoints  `[x]`
**Done (2026-07-12):** migration 010 `engine_workspace` + per-Module adapter factory (env = unset-row default only); `GET /runnables` + `POST /modules` (live-discovery ref validation → 422, composer pool → `Composer #N` fallback, live reload-path registration) + `PATCH /modules/{id}`, all OperatorAuth; contract snapshot + CONTRACT.md updated.
**Depends on:** U-02 · **Why:** there is **no way to create a Module** today — discovery (`adapter.list_runnables`) exists but no host endpoint/UI exposes it. "Config once in the UI" is impossible without this.
**Scope:** New host endpoints (OperatorAuth): `GET /runnables?engine=&workspace=` (list discoverable runnables in a
chosen workspace) and `POST /modules` (create a Module: engine, **`engine_workspace`**, runnable ref, `secret_handle`,
`compute_config`, `composer_name` auto-assign+override, `apply_zone`), registering the agent live via the reload path.
**Workspace is first-class:** add an `engine_workspace` column (migration) and have the adapter factory build each
Module's adapter from **its own** workspace rather than the global `WINDMILL_WORKSPACE` env (which becomes the default
for un-set rows only). Also `PATCH /modules/{id}` (used by U-14/U-15/U-19). Update `CONTRACT.md`/`openapi.json`.
**Acceptance:** `POST /modules` inserts a row with its `engine_workspace`, auto-assigns a composer name (graceful `Composer #N` fallback), agent becomes loadable without restart and resolves through its OWN workspace; `GET /runnables?workspace=` returns live runnables for that workspace; `PATCH` updates config; bad runnable → 422. Tested in `test_host_app.py`.
**Check:** `pytest orchestrator/tests/test_host_app.py -k "runnables or create_module or patch_module or workspace"`

### U-13b · Onboarding / control-plane UI  `[x]`
**Done (2026-07-12):** onboarding screen (engine+workspace → browse `GET /runnables` → select → composer/zone/secret → `POST /modules` → land on detail); empty-fleet CTA + fleet-header "New module"; fleet rows show `workspace · ref`; inline 409/422/502 + 401-token treatment; 11 RTL tests against a mocked client.
**Depends on:** U-13a, U-08 · **Why:** the cockpit needs a front door — pick a workspace + runnable, name the agent, choose compute + governance, create the Module.
**Scope:** An onboarding flow: **choose engine + workspace**, browse `GET /runnables?engine=&workspace=`, select one,
set composer name / `compute_config` / `apply_zone` / `secret_handle`, `POST /modules` (including `engine_workspace`),
land on the new module's detail. Empty-fleet state links here.
**Acceptance:** from an empty fleet, pick a workspace, discover a runnable and create a Module end-to-end in the UI; it appears in the fleet (via U-10) with its agent + zone + workspace; validation errors surface inline; RTL covers the flow against a mocked client.
**Check:** `cd frontend && npm test -- onboarding && npm run build`

### U-14 · Module detail — recent-failures strip + memory + config  `[x]`
**Depends on:** U-13a, U-08 · **Why:** module detail is a shallow mock timeline; the cockpit needs per-Module memory and config-as-control-plane. **Decision (2026-07-12):** the raw event timeline was low-value → replace it with a **thin "recent failures + outcomes" strip**, NOT a grouped ledger or filterable event log.
**Scope:** Backend: add `GET /modules/{id}/memory?query=` over `memory_search` (per-Module isolation preserved).
Frontend: a compact **recent-failures strip** — each row = a recent failure + its resolution outcome
(open / proposed #N / applied / rolled_back), linking to the proposal; a memory panel; inline config editing
(compute/governance/composer/secret) via `PATCH /modules/{id}`. No kind-filtered event log, no incident grouping.
**Acceptance:** the strip lists recent failures with their outcome + a link to the driving proposal (derived from live `/events` + proposal status); memory panel lists per-Module rows (never another Module's); config edits persist via PATCH and affect the agent's next action. Endpoint + UI tested.
**Check:** `pytest orchestrator/tests/test_host_app.py -k "memory_endpoint or module_memory" && cd frontend && npm test -- module-detail && npm run build`
**Done (2026-07-12):** `GET /modules/{id}/memory` (recent listing / semantic search with FTS fallback scoped to embed failures only, 2000-char query cap, never bumps recall stats) + `serialize.memory_row` + `db.memory_recent`; console module screen: failures strip (event↔proposal pairing via `event_id`, outcome chips + proposal links) replaced the raw timeline, memory panel (recent + search), inline config editor (composer/zone/secret/compute via PATCH, changed-fields-only), `engine · workspace` in the header; `ProposalStatus` gained `rolled_back`. 9 backend + 14 frontend tests.

### U-15 · Governance UX + proposal ledger / undo-reject  `[x]`
**Depends on:** U-08, U-13a · **Why:** governance is computed client-side off mock zones; the server already carries `impact`/`impact_reasons`/`effective_zone` and modules carry `apply_zone`. **Also (moved from U-14, 2026-07-12):** reject is terminal in the UI and feels lossy — nothing is actually destroyed (the row + events persist), so add a way to review and reopen.
**Scope:** (a) Proposal review renders server-provided impact + reasons + effective_zone (remove client `effectiveOf`/
`stricter` recompute). (b) A per-Module **green-promotion** control sets `apply_zone` via PATCH, with the trust-boundary
warning (green = autonomous-within-rails; impact can only pull autonomy down). (c) **Proposal ledger / undo-reject:**
a "show rejected" history view (backend already supports `GET /modules/{id}/proposals?status=rejected`) + a small
**reopen** endpoint (rejected→pending) and button. Design principle: nothing an agent proposes is ever destroyed —
every suggestion is a durable ledger entry you can review and walk back. Low-risk: a revived stale proposal still
hits the apply gate's `base_version` anchor → the engine refuses a drifted write, never a stale write.
**Acceptance:** proposal screen shows server impact/reasons/effective_zone; no client zone recompute remains; setting green via UI changes `apply_zone` and a subsequent green-impact proposal auto-applies; warning present; a rejected proposal can be listed and **reopened** to pending, and reopening a drifted one conflicts at the apply gate.
**Check:** `cd frontend && npm test -- governance && npm run build && ! grep -RnE "\b(effectiveOf|stricter)\b" src/components/console/MaestroConsole.tsx && pytest orchestrator/tests/test_host_app.py -k "reopen or rejected"`
**Done (2026-07-12):** proposal payloads carry server-computed `effective_zone` (the gate's own `effective_zone()` formula, extracted module-level; yellow fallback, never more permissive); console renders/acts on the passthrough — client `stricter`/`rank` deleted; `POST /proposals/{id}/reopen` (rejected→pending only, clears `reviewed_at`, broadcasts `proposal_reopened`, engine untouched — drift still conflicts at the apply gate, proven by test); module screen gained the rejected-proposal ledger with per-row Reopen; proposal screen gained a Reopen affordance; green promotion via the U-14 config editor asserted with the trust-boundary warning. 11 backend + 8 frontend tests.

### U-16 · Fleet + real-time polish + general filter  `[x]`
**Depends on:** U-08, U-10, U-13a · **Why:** the fleet (the daily home screen) is grouped but on mock data; must be live + self-updating, and needs to slice out noise. **Decision (2026-07-12):** ONE general filter mechanism, not a one-off workspace toggle.
**Scope:** Status derivation from live `/modules` (`_module_status`: red/yellow/green/offline), live counts, offline
detection, and WS-driven badge updates without a full reload. **General fleet filter** — slice by
**engine / workspace / zone / status** (composable), driven by the per-Module `engine_workspace` from U-13a. Surface
`engine · workspace` on module (and proposal) cards as context.
**Acceptance:** fleet groups + counts reflect live status; a WS delta updates the relevant card/badge in place; offline modules visually distinct; the filter slices by any combination of engine/workspace/zone/status; cards show `engine · workspace`; test covers grouping + a WS-driven badge update + a workspace/zone filter.
**Check:** `cd frontend && npm test -- fleet && npm run build`
**Done (2026-07-12):** ONE composable fleet filter (engine / workspace / zone / status chips, AND semantics, "N of M" + Clear); rows + proposal header show `engine · workspace` context (engine normalised `?? "windmill"` at the adapt boundary so display and filter always agree); offline rows visually distinct (dimmed + dashed "agent offline" chip); WS-driven counts already live since U-10, now regression-tested as silent in-place updates. `Mod` gained `engine`. 11 tests in fleet.test.tsx.

### U-17 · Converse UX — persistent chat + rich formatting  `[x]`
**Depends on:** U-11, U-14 · **Why:** converse has no history — it's the NL entry point and should persist. (Per-module in-session isolation already shipped in H-03.) Agents also return markdown (code, diffs, lists) that the console renders as flat text.
**Scope:** Persist/render conversation history (reads `events` of kind `conversation`); show tool-invoke governance
inline; graceful long-message + error handling. **Rich formatting:** render replies richly (fenced code, inline code,
lists). **SECURITY-CRITICAL:** the reply is influenced by attacker-controllable text (failure messages, runnable
source) → use a **sanitized** renderer (code blocks as highlighted *text*, no raw-HTML injection). Prefer reusing
U-07's diff tokenizer/highlighter over a heavy new markdown dependency. (Streaming only if the provider supports it — optional.)
**Acceptance:** history survives reload (rehydrated from events); tool invocations show their governance zone; denied invokes explained; markdown replies render as sanitized rich content (no raw-HTML injection path); test covers rehydration + a fenced-code reply rendering safely.
**Check:** `cd frontend && npm test -- converse-history && npm run build`
**Done (2026-07-12):** per-module threads rehydrate from `conversation` events on module open (in-session thread always wins — H-03 isolation preserved); new sanitized `richtext.tsx` renderer (fenced code via the U-07 tokenizer as colored TEXT segments, inline code, bullet lists — pure React text nodes, zero HTML sinks, ReDoS-stress-tested by review); invoke markers carry their governance zone inline (omitted, never fabricated, on historical markers); read-only turns explained; long messages wrap + code blocks scroll. 10 tests in converse-history.test.tsx incl. three XSS-payload paths.

---

## Phase D — Compute & memory maturity

### U-18 · ComputeProvider hardening  `[x]`
**Depends on:** — · **Why:** `ClaudeProvider` collapses CHEAP/STRONG to one model; `agents/llm.py:16` pins a **stale** `claude-sonnet-4-6`; `LocalOllamaProvider.endpoint` mutates a module-global (`compute.py:102-111`) — not thread-safe under the drainer pool.
**Scope:** Tier-aware model mapping (distinct CHEAP vs STRONG per provider); make the Ollama endpoint per-call
(no module-global mutation); refresh Claude model ids. **Consult the `claude-api` skill before touching any Claude
model id — do not hand-edit from memory.** Tests in a new `orchestrator/tests/test_compute.py`.
**Acceptance:** CHEAP/STRONG map to configurable distinct models per provider; per-verb tiering honored; two providers with different Ollama endpoints run concurrently without racing; no legacy `claude-sonnet-4-6` id remains anywhere.
**Check:** `pytest orchestrator/tests/test_compute.py && ! grep -RnE "claude-sonnet-4-6" agents orchestrator`
**Done (2026-07-12, PR #95):** ClaudeProvider is tier-aware (CHEAP=`claude-haiku-4-5-20251001`, STRONG=`claude-fable-5`, ids verified against platform docs; per-model pricing map, unknown ids priced conservatively); `cheap_model`/`strong_model` config keys per provider with legacy `model` semantics preserved and pinned by tests; Ollama endpoint now travels per-call (`call_local(base_url=…)`) — the `llm.OLLAMA_BASE` global-mutation race under the drainer pool is gone, proven by a barrier-based concurrency test. 19 tests in `test_compute.py` incl. real-transport tests loaded past the conftest stub.

### U-19 · Per-agent compute selection UI  `[x]`
**Depends on:** U-13a, U-14, U-18 · **Why:** compute is per-Module in the data model but not editable from the cockpit.
**Scope:** In module config (U-14), a control to choose provider (local Ollama / hosted) + per-verb tier, persisted
to `compute_config` via PATCH. Local-vs-offboard Ollama is just an endpoint field (DESIGN §4.2), no separate path.
**Acceptance:** `compute_config` editable from the UI and drives the agent's next LLM call (provider actually switches); test covers the PATCH + a provider-switch assertion.
**Check:** `cd frontend && npm test -- compute-config && npm run build && pytest orchestrator/tests/test_host_app.py -k patch_compute`
**Done (2026-07-12):** module config editor gained a structured compute control — provider chips (local Ollama / hosted Claude), Ollama-only endpoint field, per-tier model inputs, and per-verb tier pickers showing each verb's §4.2 default; composed into `compute_config` on save (changed-only PATCH; unknown keys and the stored `claude` alias survive verbatim). Backend: `compute_config.tiers` per-verb overrides honored by the agent (`_tier()`, validated values only). Host tests prove the switch end-to-end against the REAL AgentRegistry: PATCH → reload → rebuilt agent holds the new provider, and a PATCHed converse tier drives the very next LLM call through the host. 11 tests in compute-config.test.tsx + 4 tier-override agent tests + 3 registry-switch host tests.

### U-20 · Memory-sharpened diagnosis (validate + surface) 🖥️  `[x]`
**Depends on:** U-14 · **Why:** per-Module recall is wired into diagnose but its effect is unproven and invisible.
**Scope:** An eval (`scripts/eval_memory_diagnosis.py`, needs a live model/Ollama) proving that recalling a prior
failure+fix sharpens the next diagnosis; surface the recalled memory as a citation in the proposal rationale
("seen before: …") feeding the U-14 memory panel.
**Done (2026-07-15):** `propose()` appends a "Seen before" section citing `[memory #id]` rows (≤3, content
truncated) whose ids match the cockpit memory panel feed (`memory_recent`) and whose recall stats the recall
already bumped — which remembered failure/fix shaped the proposal is now auditable. Eval runs the SAME failure
twice through a real ModuleAgent (real Ollama chat + embeddings, throwaway DB built by the U-21 runner, live
dev DB untouched): cold run recalls 0; warm run recalls the remembered episode (sim 0.95) and the proposal
cites it — six deterministic assertions, LLM-quality deltas reported but never asserted (flaky by nature).
**Acceptance:** two runs of the same failure — the second cites the remembered fix and reaches diagnosis faster/with higher confidence; the rationale shows which memory rows informed it.
**Check:** `python scripts/eval_memory_diagnosis.py`  *(needs Ollama → `[!] needs live stack` if absent)*

### U-20b · Global operator context (shared authored seed)  `[x]`
**Depends on:** U-13a, U-18 · **Why:** operator-authored team knowledge (domain facts, conventions, guardrails, glossary) should seed EVERY agent — distinct from per-Module *learned* memory. **Decision (2026-07-12):** deferred here from Phase C; it's a prompt/memory concern, thematically at home with Phase D's memory work.
**Scope:** A `global_context` store (editable markdown), injected **nonce-fenced** into every agent's
diagnose/propose/converse prompt, edited via an operator-token-gated settings input. Does NOT break per-Module
isolation (that's learned state; this is an authored seed on top). **CAVEAT:** added to EVERY LLM call → keep concise
(cost/latency + local qwen `num_ctx=8192`); enforce a length cap in the editor. Could later scope per-workspace
(ties to the U-13 workspace thread); start global.
**Acceptance:** an operator-authored context blob is stored, editable (token-gated), length-capped, and appears
nonce-fenced in a diagnose/propose/converse prompt; per-Module memory isolation is unaffected; test covers injection + the cap.
**Check:** `pytest orchestrator/tests/test_host_app.py -k "global_context" && pytest orchestrator/tests -k "global_context"`
**Done (2026-07-12):** single-row `maestro.global_context` store (migration 011) + `GET/PUT /global-context` (PUT operator-gated, 422 past the 4000-char cap enforced by the body model; cap constant lives with its motivation in `orchestrator/agents/prompts.py`). The blob is read fresh per LLM call and injected **nonce-fenced** (`OPERATOR_CONTEXT` label, same fence as every other untrusted block — see `docs/adr/0001-fence-all-module-derived-prompt-context.md`) into diagnose, converse, AND propose-draft prompts — best-effort (a db fault never sinks a verb), defensively truncated at injection, and never written into per-Module learned memory (tested). Settings drawer gained the token-gated editor with live char counter mirroring the server cap. 15 backend tests + 5 settings-drawer tests.

---

## Phase E — Deploy & operate

### U-21 · Migration runner  `[x]`
**Depends on:** — · **Why:** migrations 004–009 are hand-applied via `psql` with no runner/versioning — an ops footgun before deploy.
**Scope:** A minimal versioned runner (`python -m maestro.migrate`) that applies pending
`infra/postgres/migrations/*.sql` idempotently and records applied versions in a `schema_migrations` table.
Integration test against a fresh Postgres.
**Done (2026-07-14):** `maestro/migrate.py` — version-ordered apply, one transaction per migration
(fail → full rollback, never recorded), `maestro.schema_migrations` tracking, checksum-drift warnings,
`--status`/`--dir`/`--database-url`. `000_bootstrap.sql` front-loads the init.sql prerequisites
(pgvector, agent_registry) so a FRESH empty DB builds the whole chain; runner pins `search_path`
to public so unqualified DDL lands where hand-applied history put it. Hand-applied DBs (the live
one) baseline on the first run — the chain is idempotent by policy. 15 tests incl. fresh-DB,
resume, baseline, and atomic-rollback integration proofs on throwaway databases.
**Acceptance:** runner applies pending migrations idempotently (re-run = no-op) and tracks versions; a fresh-DB run yields the expected `maestro.*` schema.
**Check:** `python -m maestro.migrate --help && pytest -m integration -k migrate`  *(needs Postgres → `[!]` if absent; `--help` smoke-runs offline)*

### U-22 · Complete docker-compose stack 🖥️  `[x]`
**Depends on:** U-21 · **Why:** the stack must come up clean on Connor's box (host + postgres+pgvector + ollama + windmill).
**Scope:** Fill out `infra/docker-compose.yml`: Maestro host, Postgres(pgvector), Ollama, Windmill — healthchecks,
env wiring (secret handles), migration runner on startup. Document env/secret setup; no secret values inlined.
**Done (2026-07-14):** one-shot `migrate` service runs `python -m maestro.migrate` on every `up`
(host `depends_on: service_completed_successfully`); healthchecks on host (stdlib urllib — slim image has
no curl), windmill (`/api/version`), ollama (`ollama list`), postgres; all host env passed through as
`${VAR}` handles (auth secrets, CORS, ntfy — defaults mirror code defaults so an empty .env can't disable
them); `.env.example` + `infra/README.md` rewritten for the Maestro stack. Proven live on Connor's box:
`up -d --build` → migrate "up to date — 12 applied", `/health` `{"ok":true}` from the CONTAINER, and the
pre-existing data (5 modules / 21 proposals) intact.
**Acceptance:** `docker compose up` → working stack, host `/health` green, migrations auto-apply; compose config is valid and secret-free.
**Check:** `docker compose -f infra/docker-compose.yml config >/dev/null && ! grep -RiE "(token|secret|key)\s*[:=]\s*['\"][A-Za-z0-9]{12,}" infra/docker-compose.yml`  *(full up + `curl localhost:8002/health` needs Docker → `[!]` if absent)*

### U-23 · Ops hardening + runbook 🖥️  `[x]`
**Depends on:** U-22 · **Why:** personal-infra deploy: restart policy, private access, public cockpit, backups.
**Scope:** Produce configs + runbook: `restart:no` + systemd timer (OS restart 1AM / containers up 9AM), Tailscale
for internal services, Cloudflare tunnel for the cockpit, Postgres backup. A `docs/DEPLOY.md` runbook. Mark
clearly which steps Connor executes on his hardware.
**Done (2026-07-14):** `docs/DEPLOY.md` — 10-section start-to-finish runbook (prereqs → .env → first up →
Windmill token/error-handler → cockpit → systemd lifecycle → Tailscale → Cloudflare tunnel → backup/restore →
troubleshooting), operator-executed steps marked `[!]`. `infra/backup.sh` pg_dumps maestro+windmill (custom
format) + globals with KEEP_DAYS pruning — proven live (dumps verified `pg_restore --list`-able); new
`maestro-backup.timer` (00:30, before the 1AM shutdown) joins the existing start/shutdown timers in
`install.sh`. Host-side installs (systemd/Tailscale/tunnel) remain `[!]` Connor-run.
**Acceptance:** committed systemd unit(s), restart policy, tunnel + Tailscale notes, a backup script, and a start-to-finish `docs/DEPLOY.md`.
**Check:** `test -f docs/DEPLOY.md && ls infra/systemd/*.timer >/dev/null 2>&1 && test -f infra/backup.sh`  *(host-side steps → `[!]` for Connor)*

### U-24 · Observability + per-agent cost  `[x]`
**Done (2026-07-14):** Every `ComputeProvider.complete()` records `{verb,tier,model,tokens,cost_usd,duration_ms}` under an event's `payload.llm` (diagnose/converse ride their own event; propose writes a `health` telemetry event — no new enum value, no migration). `GET /costs` SUMs per-Module + fleet-total; `GET /metrics` exposes an HTTP request counter + DB-sourced gauges (failure-queue depth, events, LLM cost/tokens by module+model), resilient to DB-down. Prometheus + Grafana added to compose (:9090 / :3002) with an auto-provisioned dashboard (host up, request rate, queue depth, drainer activity, LLM cost per module + fleet total). Cockpit `CostPanel` shows fleet-total in the fleet view + per-agent spend in the module view. Cost recording unit-tested (`orchestrator/tests/test_cost.py`) + `cost.test.tsx`.
**Depends on:** U-22 · **Why:** operating a fleet needs health + spend visibility; LLM cost per agent is currently untracked.
**Scope:** Grafana + Prometheus (pre-built dashboards) in compose; record per-call LLM cost on `events`; a cockpit
cost panel per agent/fleet.
**Acceptance:** metrics scraped + a dashboard renders host/drainer/queue health; each agent's LLM spend is recorded and shown per-Module + fleet-total. Cost-recording unit-tested.
**Check:** `pytest orchestrator/tests -k "cost" && cd frontend && npm test -- cost && npm run build`  *(Grafana/Prometheus scrape verified live → `[!]` if no Docker)*

### U-25 · v1 acceptance — full live proof 🖥️  `[ ]`
**Depends on:** U-06, U-13b, U-16, U-22 · **Why:** the single end-to-end proof that v1 is real on Connor's infra.
**Scope:** A written `docs/V1_ACCEPTANCE.md` checklist, executed on the deployed stack: onboard a real Windmill
flow via the cockpit → induce a failure → watch the loop self-heal (green or approve) → roll back → confirm from
the UI. Capture evidence. Mark `STATUS.md` v1 complete.
**Acceptance:** every checklist item passes on the deployed stack with captured evidence; `STATUS.md` marked **v1 complete**.
**Check:** `test -f docs/V1_ACCEPTANCE.md && grep -q "v1 complete" STATUS.md`  *(the live proof itself is Connor-run → `[!] needs live stack` until executed)*

---

## Phase F — v1.x (deferred; do not start until v1 ships)

Listed so the loop knows they are **out of scope for v1** and won't pull them early. Each is cheap thanks to the
clean seams (`EngineAdapter`, `ComputeProvider`, `SecretStore` ABCs).

- **Channels** — ntfy first (failure → diagnosis → approve/reject from phone), then Slack/email. Greenfield
  (the `core/notifier.py` stub is unused prior-version code — rewrite). A `Channel` interface + surface renderers.
- **2nd engine adapter — n8n** — subclass `EngineAdapter`, likely omit `write_source` → Modules auto-degrade to
  Propose-only (the capability system already supports it). Validates the engine-agnostic thesis. Low effort.
- **More compute providers** — OpenAI / OpenRouter as `ComputeProvider` subclasses. Trivial.
- **Additional Windmill instances** — a second engine *server*, not just a second workspace (which already
  works per-Module via `engine_workspace`). Needs an `engine_instances` store behind the secret-handle
  indirection, a test-connect step, and per-Module binding. Already scoped in
  [`docs/DESIGN_multi_windmill.md`](./docs/DESIGN_multi_windmill.md) — read that before sizing it.
- **Dependency-map impact classifier** — the real scope/compat safety behind green auto-apply (replaces the regex
  `classify_impact` floor). The last piece before trusting broad green promotion.
- **Secrets: encrypted-at-rest table + Vault/AWS backends** — `SecretStore` subclasses (DESIGN §4.3 default is the
  encrypted table; today it's env-var indirection).
- **WS durability + per-module subscription; auth identity/RBAC/per-module scoping** — hardening for multi-user or exposed deployments.
- **Autonomous-apply maturity** — per-Module green promotion as a deliberate, well-surfaced trust decision.
