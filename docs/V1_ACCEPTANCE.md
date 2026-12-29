# V1 Acceptance — full live proof (U-25)

The single end-to-end proof that v1 is real on this infrastructure: onboard a real Windmill
flow through the cockpit, break it, watch the operator agent heal it, roll the fix back, and
confirm every step from the UI. **Run attended, on the deployed stack** — this checklist is
the script for that session.

Every step has an **Evidence** line. Capture as you go (screenshot or pasted command output)
into `docs/evidence/v1/` — the session isn't done until every box is checked and every
evidence artifact exists. When all steps pass, complete §8 (mark `STATUS.md` **v1 complete**).

Conventions: `[UI]` = do it in the cockpit at http://localhost:3000 · `[sh]` = run in a shell
at the repo root · **Verify** = what must be true before ticking the box.

---

## 0 · Preflight — the deployed stack, not a dev improvisation

- [ ] **0.1** `[sh]` Bring the stack up and confirm every service is healthy:
  ```bash
  docker compose -f infra/docker-compose.yml up -d
  docker compose -f infra/docker-compose.yml ps
  ```
  **Verify:** `migrate` shows `Exited (0)`; postgres, orchestrator, windmill, ntfy, ollama,
  prometheus, grafana all `Up` (healthchecked ones `healthy`).
  **Evidence:** `ps` output → `docs/evidence/v1/00-stack-ps.txt`

- [ ] **0.2** `[sh]` Host is green and migrations are current:
  ```bash
  curl -s http://localhost:8002/health
  docker compose -f infra/docker-compose.yml logs migrate | tail -5
  ```
  **Verify:** `/health` returns green/ok; migrate log ends "up to date" (or "done — N applied").
  **Evidence:** both outputs → `docs/evidence/v1/01-health.txt`

- [ ] **0.3** `[sh]` Cockpit is served: `cd frontend && npm run dev` (or the deployed build), then
  open http://localhost:3000.
  **Verify:** fleet screen renders with live data; no connection marker in the masthead
  (the indicator only appears when the event stream is reconnecting/offline).
  **Evidence:** screenshot → `docs/evidence/v1/02-fleet.png`

- [ ] **0.4** `[sh]` **Execution preflight — the NATIVE_MODE wall.** The stock compose runs
  Windmill's workers with `NATIVE_MODE=true`, which **cannot execute python3 jobs at all**
  (run attempts fail "Worker is in native mode" / 404 — see `docs/U06_PROOF.md`, not just the
  source-read note in DEPLOY §4). Every §1–§5 step needs the flow to actually run, so start
  this session with full workers:
  ```bash
  WINDMILL_NATIVE_MODE=false docker compose -f infra/docker-compose.yml up -d windmill
  ```
  Then in Windmill create and run a trivial python script (`def main(): return "ok"`).
  **Verify:** the trivial python run is green (execution works), AND the host can read the
  source of the script you'll onboard in §1 (a Module without source reads can only produce
  unassessable red proposals). **Do not proceed until both hold** — this is the one preflight
  whose failure strands every later step.
  **Evidence:** green trivial run → `docs/evidence/v1/03-python-exec.png`

---

## 1 · Onboard a real Windmill script via the cockpit

- [ ] **1.1** In Windmill (http://localhost:8000), pick or create a small, real Python script the
  agent can plausibly fix — one with a `transform`/parse function is ideal. Note its path
  (e.g. `u/connor/payment_report`). Run it once.
  **Verify:** it succeeds — the baseline is green.
  **Evidence:** Windmill run screenshot → `docs/evidence/v1/10-baseline-run.png`

- [ ] **1.2** `[UI]` Fleet → **Onboard a module**: select the workspace and the runnable from 1.1,
  give it a name and composer, set **apply zone = yellow** (propose + wait — you want to SEE the
  approval gate work before trusting green).
  **Verify:** the new Module appears on the fleet screen with its engine · workspace, agent loaded.
  **Evidence:** screenshot of the module card → `docs/evidence/v1/11-onboarded.png`

- [ ] **1.3** `[UI]` Open the Module → Converse: ask something that requires engine context
  ("what does this flow do? when did it last run?").
  **Verify:** a grounded reply citing the actual source/run history — proof the adapter,
  compute, and converse path work against the real engine.
  **Evidence:** screenshot → `docs/evidence/v1/12-converse.png`

## 2 · Induce a real failure

- [ ] **2.1** In Windmill, break the flow the way production breaks: change the *input payload*
  (remove a field the code indexes) or introduce a small bug in one step, then **run it** so it
  genuinely fails.
  **Verify:** the run is red in Windmill.
  **Evidence:** failing run + error → `docs/evidence/v1/20-failure.png`

- [ ] **2.2** `[UI]` Watch the Module screen (live deltas — no refresh). How the failure
  arrives: instantly if the workspace error handler is wired to `POST /module/failure`
  (`docs/DEPLOY.md` §4.3 — wire it now if you haven't), otherwise the poll backstop picks it
  up within ~30s. Don't read the poll lag as a broken stream.
  **Verify:** the failure event appears on the timeline; a diagnosis follows; module status
  reflects the failure.
  **Evidence:** timeline screenshot → `docs/evidence/v1/21-timeline.png`

## 3 · Watch the loop propose — and gate it (yellow)

- [ ] **3.1** `[UI]` A proposal arrives on the Module screen.
  **Verify:** it has a real diff (not "unassessable"), a rationale, confidence, and an impact
  classification; effective zone shown. If prior similar failures exist, the rationale's
  "Seen before" block cites `[memory #id]` rows that also appear in the memory panel.
  **Evidence:** proposal screen → `docs/evidence/v1/30-proposal.png`

- [ ] **3.2** `[UI]` **Approve & apply** the proposal.
  **Verify:** status walks to *Applied to engine*; the events timeline records the apply with a
  new version; in Windmill the flow's source now contains the fix.
  **Evidence:** applied proposal + Windmill source diff → `docs/evidence/v1/31-applied.png`

- [ ] **3.3** Re-run the flow in Windmill (with the failure condition from 2.1 still in place).
  **Verify:** it now **succeeds** — the loop actually healed the failure, not just wrote code.
  **Evidence:** green run → `docs/evidence/v1/32-healed.png`

## 4 · Prove the green zone (autonomous heal)

- [ ] **4.1** `[UI]` Module → Configure → set **apply zone = green**.
- [ ] **4.2** Break the flow a second, different way (2.1 style) and run it.
  **Verify:** failure → diagnosis → proposal → **auto-applied with no human click** (zone green,
  impact green); timeline shows the whole chain; re-run succeeds.
  If the proposal's impact classifies yellow/red, the gate holding (waiting for approval /
  blocking) is ALSO a pass — the point is the zone discipline, not luck. Note which you saw.
  **Evidence:** timeline of the full chain → `docs/evidence/v1/40-green-loop.png`

## 5 · Roll back from the UI

- [ ] **5.1** `[UI]` On the applied proposal (from §4 or §3), **Roll back**.
  **Verify:** rollback lands: timeline records it, module version returns to the pre-apply
  snapshot, and the Windmill source is back to the previous content.
  **Evidence:** timeline + restored source → `docs/evidence/v1/50-rollback.png`

- [ ] **5.2** Confirm from the UI only (no psql): events timeline tells the whole §2–§5 story —
  failure, diagnosis, proposal, apply, rollback — in order, with nothing missing.
  **Evidence:** full-timeline screenshot → `docs/evidence/v1/51-ledger.png`

## 6 · Operator surfaces

- [ ] **6.1** `[UI]` Memory panel on the Module shows the episode(s) learned in §2–§4, with
  recall stats once cited.
- [ ] **6.2** `[UI]` Cost panel shows per-verb LLM spend for this session's activity;
  `curl -s http://localhost:8002/costs` agrees.
- [ ] **6.3** Grafana (http://localhost:3002) dashboard shows the activity; Prometheus target up.
  **Evidence (6.1–6.3):** screenshots → `docs/evidence/v1/60-memory.png`, `61-cost.png`, `62-grafana.png`

## 7 · Suites still green on main

- [ ] **7.1** `[sh]` `pytest -m "not integration"` exits 0.
- [ ] **7.2** `[sh]` `cd frontend && npm test && npm run build` exit 0.
  **Evidence:** tails of both outputs → `docs/evidence/v1/70-suites.txt`

## 8 · Stamp it

- [ ] **8.1** Commit the evidence directory, check the boxes in this file, mark U-25 `[x]` in
  `ROADMAP.md`, and set `STATUS.md` to **v1 complete** — one PR, green CI, squash-merge.

---

*Written by the polish sweep ahead of the attended session; execution is deliberately
operator-run — an autonomous loop must never check these boxes.*
