import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { routeEvent, useEventRouter, type EventRouterDeps } from "../event-routing";
import { screenKey as K } from "../screen-data";
import { REJECTED_OUTCOME } from "@/lib/adapt";
import type { ApplyOutcome, HandleFailureResult, MaestroEvent } from "@/lib/types";

/**
 * Routing policy for the live delta stream, tested at its own seam — no
 * console mounted, no WebSocket, no fetches.
 *
 * Two questions, asked separately because they are separate concerns:
 *   1. `routeEvent` — WHAT does this delta invalidate? Pure data in, pure
 *      plan out.
 *   2. `useEventRouter` — is that plan allowed to LAND? The in-flight-action
 *      guard, stated once and exercised here directly.
 */

function applyOutcome(overrides: Partial<ApplyOutcome> = {}): ApplyOutcome {
  return {
    status: "applied",
    zone: "green",
    proposal_id: 3001,
    snapshot_id: 55,
    new_version: 7,
    reason: "Applied via automation",
    ...overrides,
  };
}

function handleFailureResult(overrides: Partial<HandleFailureResult> = {}): HandleFailureResult {
  return {
    module_id: 7,
    agent: "chopin",
    event_id: 501,
    diagnosis: null,
    proposal: null,
    apply: null,
    impact: null,
    impact_reasons: [],
    effective_zone: null,
    ...overrides,
  };
}

describe("routeEvent", () => {
  it("routes a hello to nothing — it is connection state, not data", () => {
    expect(routeEvent({ type: "hello", data: { agents: 3 } })).toEqual({});
  });

  it("routes a registry reload to the fleet", () => {
    expect(routeEvent({ type: "registry_reloaded", data: { agents: 3 } })).toEqual({ fleet: true });
  });

  it("routes both failure-queue events to the DLQ list and the fleet counts", () => {
    const dead: MaestroEvent = {
      type: "failure_dead_lettered",
      data: {
        id: 9,
        module_id: 7,
        engine: "windmill",
        runnable_ref: "f/ironman/news",
        job_id: "j1",
        status: "dead",
        attempts: 3,
        last_error: "boom",
        next_attempt_at: null,
        created_at: null,
        updated_at: null,
      },
    };
    expect(routeEvent(dead)).toEqual({ fleet: true, dlq: true });
    expect(routeEvent({ type: "failure_replayed", data: { id: 9 } })).toEqual({ fleet: true, dlq: true });
  });

  it("routes a handled failure to the fleet, its module, and any proposal it touched", () => {
    const evt: MaestroEvent = {
      type: "failure_handled",
      data: handleFailureResult({
        module_id: 7,
        proposal: {
          proposal_id: 3001,
          diff: null,
          rationale: null,
          confidence: null,
          base_version: null,
          impact: null,
          impact_reasons: [],
        },
      }),
    };
    // "keep": the event says a proposal was touched, not how it ended — the
    // refetch speaks for it, the banner stays out of it.
    expect(routeEvent(evt)).toEqual({ fleet: true, module: 7, proposal: { id: 3001, banner: "keep" } });
  });

  it("routes a handled failure with no module or proposal to the fleet alone", () => {
    const evt: MaestroEvent = { type: "failure_handled", data: handleFailureResult({ module_id: null }) };
    expect(routeEvent(evt)).toEqual({ fleet: true });
  });

  it("carries the server's own outcome on an apply", () => {
    const evt: MaestroEvent = { type: "proposal_applied", data: applyOutcome({ reason: "patched live" }) };
    expect(routeEvent(evt)).toEqual({
      fleet: true,
      proposal: {
        id: 3001,
        banner: { status: "applied", version: "v7", snapshot: "snap_55", reason: "patched live" },
      },
    });
  });

  it("reads a rollback's outcome as rolled_back, not as another apply", () => {
    const evt: MaestroEvent = { type: "proposal_rolled_back", data: applyOutcome({ reason: "reverted" }) };
    expect(routeEvent(evt)).toEqual({
      fleet: true,
      proposal: {
        id: 3001,
        banner: { status: "rolled_back", version: "v7", snapshot: "snap_55", reason: "reverted" },
      },
    });
  });

  it("gives a rejection the one rejected banner", () => {
    const evt: MaestroEvent = { type: "proposal_rejected", data: { proposal_id: 3001 } };
    expect(routeEvent(evt)).toEqual({ fleet: true, proposal: { id: 3001, banner: REJECTED_OUTCOME } });
  });

  it("clears the banner on a reopen — the proposal is pending again", () => {
    const evt: MaestroEvent = { type: "proposal_reopened", data: { proposal_id: 3001 } };
    expect(routeEvent(evt)).toEqual({ fleet: true, proposal: { id: 3001, banner: "clear" } });
  });
});

/** Spies for every seam the router can touch, plus the deps that hold them. */
function deps(overrides: Partial<EventRouterDeps> = {}) {
  const spies = {
    fleet: vi.fn(),
    dlq: vi.fn(),
    module: vi.fn(),
    proposal: vi.fn(),
    showOutcome: vi.fn(),
  };
  return {
    spies,
    value: { ...spies, openProposalId: null, actionBusy: false, ...overrides } as EventRouterDeps,
  };
}

function renderRouter(value: EventRouterDeps) {
  return renderHook(({ d }: { d: EventRouterDeps }) => useEventRouter(d), { initialProps: { d: value } });
}

describe("useEventRouter", () => {
  it("asks each affected screen resource to refresh, keyed to what the event names", () => {
    const { spies, value } = deps();
    const { result } = renderRouter(value);

    result.current({ type: "failure_handled", data: handleFailureResult({ module_id: 7 }) });

    expect(spies.fleet).toHaveBeenCalledTimes(1);
    // Keyed: a module refresh is for THAT module, and lands nowhere else.
    expect(spies.module).toHaveBeenCalledWith(K.module(7));
    expect(spies.dlq).not.toHaveBeenCalled();
  });

  it("refreshes the open proposal and shows the event's outcome", () => {
    const { spies, value } = deps({ openProposalId: 3001 });
    const { result } = renderRouter(value);

    result.current({ type: "proposal_applied", data: applyOutcome() });

    expect(spies.proposal).toHaveBeenCalledWith(K.proposal(3001));
    expect(spies.showOutcome).toHaveBeenCalledWith(3001, expect.objectContaining({ status: "applied" }));
  });

  it("clears the outcome when the event says the proposal is pending again", () => {
    const { spies, value } = deps({ openProposalId: 3001 });
    const { result } = renderRouter(value);

    result.current({ type: "proposal_reopened", data: { proposal_id: 3001 } });

    expect(spies.showOutcome).toHaveBeenCalledWith(3001, null);
    expect(spies.proposal).toHaveBeenCalledWith(K.proposal(3001));
  });

  it("leaves the outcome alone for an event that does not speak to it", () => {
    const { spies, value } = deps({ openProposalId: 3001 });
    const { result } = renderRouter(value);

    result.current({
      type: "failure_handled",
      data: handleFailureResult({
        proposal: { proposal_id: 3001, diff: null, rationale: null, confidence: null, base_version: null, impact: null, impact_reasons: [] },
      }),
    });

    expect(spies.proposal).toHaveBeenCalledWith(K.proposal(3001));
    expect(spies.showOutcome).not.toHaveBeenCalled();
  });

  it("drops a proposal delta for a proposal the operator is not looking at", () => {
    const { spies, value } = deps({ openProposalId: 3001 });
    const { result } = renderRouter(value);

    result.current({ type: "proposal_applied", data: applyOutcome({ proposal_id: 999 }) });

    expect(spies.proposal).not.toHaveBeenCalled();
    expect(spies.showOutcome).not.toHaveBeenCalled();
    // The rest of the plan still lands — the fleet's counts moved either way.
    expect(spies.fleet).toHaveBeenCalledTimes(1);
  });

  it("drops the whole proposal intent while the operator's own write is in flight", () => {
    const { spies, value } = deps({ openProposalId: 3001, actionBusy: true });
    const { result } = renderRouter(value);

    // An echo of their own action must not race their optimistic update.
    result.current({ type: "proposal_applied", data: applyOutcome() });

    expect(spies.proposal).not.toHaveBeenCalled();
    expect(spies.showOutcome).not.toHaveBeenCalled();
    expect(spies.fleet).toHaveBeenCalledTimes(1);
  });

  it("drops a proposal delta when no proposal is open at all", () => {
    const { spies, value } = deps({ openProposalId: null });
    const { result } = renderRouter(value);

    result.current({ type: "proposal_rejected", data: { proposal_id: 3001 } });

    expect(spies.proposal).not.toHaveBeenCalled();
    expect(spies.showOutcome).not.toHaveBeenCalled();
  });
});
