---
name: maestro-pivot
description: Maestro pivoted from a personal AI-OS to an agent-layer-over-orchestration product; DESIGN.md is the contract
metadata:
  type: project
---

Maestro (codename Project Ironman) pivoted from a broad "personal AI operating system" to a narrow product: **a self-hosted agent layer that gives every orchestration workflow its own operator agent** (Watch/Diagnose/Converse/Propose/Apply). The engine (Windmill, n8n, …) is a commodity dependency behind an `EngineAdapter`; the agent layer is the product.

**Why:** the personal-AI-workspace space got crowded; the underserved seam is "the workflow comes with an operator." Engine-agnosticism also dodges Windmill's AGPL/commercial constraints for any future productization.

**How to apply:** review against `DESIGN.md` at repo root (the source of truth). Core must depend only on `EngineAdapter` — never import a concrete engine. Three pluggable seams: engine adapter (§4.1), compute provider (§4.2), secrets store (§4.3). The gate (§5/§6): Apply defaults to yellow, snapshots before write, rollback in one action. Mahler and music-radar are dumped prior-version artifacts — ignore them. See [[maestro-mvp-build-order]].
