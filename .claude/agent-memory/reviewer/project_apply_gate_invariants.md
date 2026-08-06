---
name: project-apply-gate-invariants
description: The load-bearing apply()/write_source invariants to check on every Maestro review touching the Apply path
metadata:
  type: project
---

The Apply path in `orchestrator/agents/module_agent.py::apply()` carries several non-negotiable invariants from DESIGN.md §5/§6. Check these on every review that touches apply/write_source/rollback.

**Why:** Apply is the only verb that mutates a runnable; a silent overwrite or lost snapshot is the worst-case failure for this product.

**How to apply:**
- Gate order before any write: WRITE_SOURCE capability → red(blocked) → yellow+unapproved(queued, no write) → green/yellow+approved proceed. Snapshot must be taken before write_source (rollback fidelity).
- Concurrency anchor must be the PROPOSE-TIME `artifact.base_version` (captured in propose() from source.version), NOT the live re-read version. Live source is snapshotted but must not be the concurrency token. A live-version anchor is the lost-update bug (R1).
- write_source is guarded so no path leaves proposal `pending` + orphaned snapshot + uncaught exception. Statuses: applied/queued/blocked/conflict(409)/failed. except scope must wrap ONLY the write call, not the whole method (so programming errors elsewhere still surface).
- Windmill `_post` calls raise_for_status, so a stale parent_hash 409 propagates as httpx.HTTPStatusError → conflict outcome.
- Secrets: `WindmillConfig.token` is `field(repr=False)`; invoke() error strings carry status code only, never `exc.response.text` (could echo secrets). Error events/memory must never persist raw response bodies.
- base_version is None only in the read-source-less degenerate case (rationale-only proposal) — not a real lost-update hole for Windmill.
