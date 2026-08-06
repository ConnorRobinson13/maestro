---
name: project-host-gate-boundary
description: Host-layer (step 3) gate-boundary review notes — the approval endpoint surface and the recurring non-gate risks around it
metadata:
  type: project
---

Step 3 host (`orchestrator/host/`) wires the reviewed ModuleAgent into FastAPI. The gate itself is airtight (only `POST /proposals/{id}/approve` reaches `apply(approved=True)`; webhook/poll stop at `handle_failure`'s `apply(approved=False)` pre-flight). The recurring risks are AROUND the gate, not in it — check these on any host change:

**Why:** the host adds the write-triggering HTTP surface; the subtle bugs are in state-management and resource lifecycle, not the gate logic (which is well-tested).

**How to apply:**
- `approve_proposal` marks proposal `approved` BEFORE calling apply, and `_load_for_apply` does NOT check `apply_zone`. A RED-zone or capability-lost Module returns `blocked` from apply() WITHOUT writing back status → proposal stuck `approved` with no audit trail. Verify approve write-back covers blocked.
- `reject`/`rollback` skip the pending/approved state guard that `_load_for_apply` enforces for approve — they accept nonsensical states as 200. Watch for contract inconsistency.
- `AdapterFactory.aclose()` exists (closes httpx clients) but is NOT in HostDeps and NOT called by lifespan teardown → client leak on shutdown. Check the factory is wired for shutdown.
- The `POST /module/failure` webhook is UNAUTHENTICATED and `normalize.from_webhook` trusts a caller-supplied `module_id`, which `resolve_failure` honors BEFORE the runnable-identity check. An attacker can drive any Module's Diagnose→Propose loop (LLM spend), though the gate still blocks writes. Flag auth as required before production. See [[project-apply-gate-invariants]].
