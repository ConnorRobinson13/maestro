"""Maestro orchestrator host — the consolidated agent runtime (DESIGN.md §9, §11 step 3).

This package folds the two legacy runners (`orchestrator/main.py` +
`agents/runner.py`) into ONE FastAPI host. It:

  * loads one `ModuleAgent` per `maestro.modules` row into an `AgentRegistry`
    (the `routing.Registry` protocol), wiring each with the right engine
    adapter, per-Module compute provider, and the `maestro.db` helpers;
  * receives failures two ways — the push webhook `POST /module/failure`
    (primary) and the always-on poll backstop — normalising both to the same
    `FailureEvent` and routing both through the same `routing.resolve_failure`;
  * exposes the clean read/approval HTTP contract the frontend consumes (§7);
  * enforces the governance gate at the approval boundary: nothing writes to an
    engine unless an explicit approval routes through
    `core.proposals.ProposalLifecycle.apply(..., approved=True)`.

Everything is dependency-injected (registry/loader, normalisation, route
handlers) so the host is unit-testable with a fake adapter/db/compute — no
module-level global construction.
"""
