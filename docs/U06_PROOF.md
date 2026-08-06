# U-06 — Green Auto-Apply Loop Proof (live Windmill)

This is the evidence for Maestro's core thesis: a **real failure** on a
green-zoned Module is ingested by the host, diagnosed and fixed by the
Module's operator agent using a **local LLM**, the per-change impact
classifies **GREEN**, the fix is **auto-applied to live Windmill with no
human approval**, verified working, and then **rolled back** to the exact
seeded source — every transition asserted.

## The loop proven

```
seed buggy script in Windmill  (scripts/create — real engine write)
  -> green Module row (apply_zone='green', compute=local Ollama)
  -> induce a REAL failure (execute the seeded source; capture the IndexError)
  -> POST /module/failure on the host (:8088) -> durable failure_queue (202)
  -> Drainer claims -> Watch -> Diagnose (qwen2.5-coder) -> Propose
  -> classify_impact => GREEN (body-only, high-confidence, no new call-ids)
  -> effective zone green => AUTO-APPLY via Windmill scripts/create (parent_hash chain)
  -> live source == fix, live hash == proposals.applied_version
  -> runnable now succeeds (main() -> {"last": 30})
  -> POST /proposals/{id}/rollback -> snapshot restored, new version written
  -> live source == the original seeded buggy source; runnable fails again
```

## How to run

```bash
# 1) the stack must be up
docker compose -f infra/docker-compose.yml up -d   # postgres, windmill, ollama

# 2) a Windmill token (the host resolves it via the WINDMILL_TOKEN env handle
#    — the EnvSecretStore pattern; never inline tokens anywhere else)
export WINDMILL_TOKEN=$(wmill user create-token ...)   # or mint via the UI

# 3) run the proof (idempotent — reruns reset the seeded baseline)
python scripts/green_loop_proof.py
echo $?          # 0 = proven; non-zero = the first failed transition is in the output
```

Or as the integration test (skips cleanly when the stack is absent; mints a
token from the local dev admin if `WINDMILL_TOKEN` is unset):

```bash
pytest -m integration -k green_loop
```

The script starts its **own** host (`orchestrator.host.main:app`) on `:8088`
(`GREEN_LOOP_PORT` to change) — do not point it at the stale legacy
`infra-orchestrator-1` container on `:8002`. Everything it creates is
namespaced: runnable `u/maestro_ci/green_loop_demo`, Module
"Maestro CI — Green Loop Proof", queue rows `green-loop-*`.

## Environment note — Windmill job execution

This local Windmill deployment runs its workers with `NATIVE_MODE=true`,
which **cannot execute python3 dependency jobs** ("Worker is in native mode
and cannot execute dependency jobs"), so python3 scripts never deploy a lock
and `jobs/run/p/...` returns 404; the `native` worker-group tags (`nativets`,
sql, ...) have no running worker either. Consequence for this proof:

* Every Maestro <-> Windmill **API** interaction — read source, the
  **auto-apply write**, the version (`hash`/`parent_hash`) chain, and the
  **rollback write** — runs against the live engine. That is the loop under
  test.
* The two **runtime** checks ("runnable fails" / "runnable succeeds") first
  try Windmill's own executor and, when it reports itself unavailable, fall
  back to executing the **exact source fetched back from live Windmill** in a
  local interpreter. The transcript states which path was used.

To make the runtime checks run on Windmill itself, give the workers a
non-native worker group (or add `nativets` to the running group's
`worker_tags`) — a deliberate change to shared infra config, left to the
operator.

## Actual passing transcript (2026-07-07, exit code 0)

```
MAESTRO U-06 — GREEN AUTO-APPLY LOOP PROOF
windmill=http://localhost:8000 workspace=ironman path=u/maestro_ci/green_loop_demo host=:8088

=== STAGE 1: seed buggy runnable in live Windmill (write_source) ===
  [PASS] created u/maestro_ci/green_loop_demo @ ca97a1dc077adaec
  [PASS] live source == seeded buggy source
  [info] poll-cursor marker inserted (failure_queue id=694) — the startup poll tick will skip pre-proof noise

=== STAGE 2: ensure green-zoned Module for the runnable ===
  [PASS] Module 77 apply_zone=green -> u/maestro_ci/green_loop_demo

=== STAGE 3: induce a real failure by executing the seeded runnable ===
  [PASS] seeded runnable raises a real error: IndexError: list index out of range

=== STAGE 4: start host + deliver failure via POST /module/failure ===
  [PASS] host up on :8088 — {'ok': True, 'agents': 4}
  [PASS] failure ENQUEUED (202): {'queued': True, 'job_id': 'green-loop-b99d32e8a54f', 'id': 695}

=== STAGE 5: drainer Watch->Diagnose->Propose->GREEN->auto-apply ===
  [info] waiting for the drainer + local LLM (diagnose then draft the fix)...
  [PASS] failure event recorded by Watch (event_id=26)
  [info] proposal 83: status=pending impact=green
  [info] proposal 83: status=applied impact=green
  [PASS] proposal 83 classified impact=GREEN (reasons=['body-only, backward-compatible, high-confidence change'])
  [PASS] proposal 83 AUTO-APPLIED with no approval (applied_version=4eae0792951e0219)
  [PASS] failure_queue row for green-loop-b99d32e8a54f -> handled

=== STAGE 6: verify the fix landed live via the Windmill API ===
  [PASS] live Windmill source == the proposal's fixed content
  [PASS] live version advanced past the seed (ca97a1dc077adaec -> 4eae0792951e0219)
  [PASS] live version == recorded applied_version (4eae0792951e0219)
  [info] applied diff:
    | --- a/u/maestro_ci/green_loop_demo
    | +++ b/u/maestro_ci/green_loop_demo
    | @@ -1,4 +1,4 @@
    |  def main():
    |      items = [10, 20, 30]
    |      # return the last item of the list
    | -    return {"last": items[3]}
    | +    return {"last": items[-1]}

=== STAGE 7: verify the runnable now succeeds ===
  [info] Windmill executor unavailable (run rejected: HTTP 404); running the live source in a local interpreter
  [PASS] runnable SUCCEEDS via local interpreter (on live Windmill source): main() -> {'last': 30}

=== STAGE 8: rollback restores the seeded source (live write) ===
  [PASS] rollback applied: {'status': 'applied', 'zone': 'green', 'proposal_id': 83, 'snapshot_id': None, 'new_version': 'c2a663956de26856', 'reason': 'rolled back'}
  [PASS] live Windmill source restored to the seeded buggy source
  [PASS] rollback wrote a new version (4eae0792951e0219 -> c2a663956de26856)

=== STAGE 9: verify the restored runnable fails again (true restore) ===
  [info] Windmill executor unavailable (run rejected: HTTP 404); running the live source in a local interpreter
  [PASS] runnable FAILS via local interpreter (on live Windmill source) as expected: IndexError: list index out of range

GREEN LOOP PROVEN — all stages passed in 37s.
```

The fix (`items[-1]`) was drafted end-to-end by the local
`qwen2.5-coder:14b-instruct-q4_K_M` — it is not scripted anywhere in the
proof; the assertions check runtime behaviour (`{"last": 30}`), never the
LLM's exact text. A second back-to-back run (idempotency) also passed in 38s,
reusing the restored baseline: `[PASS] u/maestro_ci/green_loop_demo already at
buggy baseline @ c2a663956de26856`.
