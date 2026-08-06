---
name: maestro-pivot
description: Maestro is an agent-layer-over-orchestration product; DESIGN.md at repo root is the source of truth
metadata:
  type: project
---

Maestro pivoted from "personal AI operating system" to **an agent layer that gives every orchestration runnable its own operator agent** (Watch/Diagnose/Converse/Propose/Apply). The orchestration engine (Windmill, n8n, …) is a commodity dependency behind an `EngineAdapter`; the agent layer is the product.

**Why:** the original catch-all-OS vision was too broad to ship solo and the personal-AI-workspace space is crowded. The underserved seam is "the workflow comes with an operator."

**How to apply:** `DESIGN.md` at the repo root is the design contract — read it first every session. The agent must stay engine-blind (depend only on `adapters/base.EngineAdapter`) and compute-blind (route LLM calls through a `ComputeProvider`, never call a model directly). Governance gate on Apply is non-negotiable: no silent autonomous writes. The prior-version agents Mahler and music-radar are dumped artifacts — ignore them. See [[maestro-data-layer]].
