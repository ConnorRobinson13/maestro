---
name: project-engine-adapter-seam
description: Where the engine-adapter seam lives and how graceful degradation is wired (MVP build-order step 1)
metadata:
  type: project
---

The engine-adapter seam (DESIGN.md §4.1, MVP build-order step 1) lives in `/home/connor/development/project_ironman/adapters/`:
- `base.py` — `EngineAdapter` ABC + neutral shapes (`Runnable`, `RunRecord`, `Source`, `Proposal`, `FailureEvent`, `ApplyResult`).
- `windmill.py` — `WindmillAdapter` (adapter #1, all five verbs over REST).
- `tests/` — mocked-HTTP via `httpx.MockTransport` (no live engine).

**Why:** The interface is the product; the core (agent runtime, governance, UI) must depend only on `EngineAdapter`, never on Windmill specifics.

**How to apply:**
- Degradation mechanism: a `Capability` enum + `NotSupported(capability, engine)` exception. `EngineAdapter.capabilities()` introspects which methods a subclass *overrode* (compares to the ABC's bound methods). The runtime gates verbs off `capabilities()` — no `write_source` override → no `WRITE_SOURCE` cap → Propose-only Module. Do NOT add a manual capability registry; it's derived from overrides.
- `Source.version` (Windmill script hash) is the snapshot anchor; `Proposal.base_version` flows back as Windmill `parent_hash` for native versioning + stale-apply rejection.
- Windmill endpoints used: `jobs/completed/list` (Watch poll + History), `scripts/get/p/{path}` (read), `jobs/run_wait_result/p/{path}` (invoke), `scripts/create` (apply), `scripts/list`+`flows/list` (discovery). Confirmed against live container `infra-windmill-1`, Windmill CE v1.693.3.
- Tests need `pytest`+`pytest-asyncio` (installed user-level with `--break-system-packages`; no venv — ensurepip missing on this box). Run: `cd adapters && python3 -m pytest -v`. `pytest.ini` sets `asyncio_mode=auto`.
- Auth: `WindmillConfig(base_url, workspace, token)`; token resolved from secrets store by handle upstream, sent as Bearer, kept out of `repr`, never logged.
