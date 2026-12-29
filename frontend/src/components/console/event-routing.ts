"use client";

/**
 * Routing policy for the live delta stream (§7 `/ws`), with a single owner.
 *
 * `@/lib/useMaestroEvents` is the transport — socket lifecycle, envelope
 * parsing, backoff, teardown. It says nothing about what an event means.
 * This module says exactly that, and nothing else:
 *
 *   `routeEvent`     — WHAT does this delta invalidate? Pure: an event in, a
 *                      plan out. No React, no fetches, no screen state, so it
 *                      is readable and testable on its own.
 *   `useEventRouter` — is the plan allowed to LAND? Applies each part of the
 *                      plan to the screen resource that owns it
 *                      (`./screen-data`), and states THE in-flight-action
 *                      guard once rather than per event type.
 *
 * A delta never fetches anything itself: it asks a screen resource to
 * refresh, keyed to the identity the event names. `useScreenData` already
 * knows whether that identity is on screen and already drops a response that
 * lands late, so "is this screen showing?" is not re-decided here.
 *
 * The one thing this module DOES decide is the operator's own echo: the host
 * broadcasts their apply/reject/rollback back to them, and that echo must not
 * land on top of the optimistic update their in-flight action is about to
 * write. That is `actionBusy` below — the guard, expressed once.
 */

import { useCallback } from "react";
import { adaptApplyOutcome, REJECTED_OUTCOME, type ActionOutcomeView } from "@/lib/adapt";
import { screenKey as K, type ScreenKey } from "./screen-data";
import type { MaestroEvent } from "@/lib/types";

/**
 * What an event says about the proposal screen's outcome banner:
 *   an `ActionOutcomeView` — the event IS a terminal result; show it
 *   `"clear"`             — the proposal is pending again; a banner is a lie
 *   `"keep"`              — the event doesn't speak to the outcome
 */
export type OutcomeBanner = ActionOutcomeView | "clear" | "keep";

export interface ProposalIntent {
  id: number;
  banner: OutcomeBanner;
}

/**
 * What one delta asks for. Pure data — every field names a screen resource
 * and the identity within it, never a fetch.
 */
export interface EventPlan {
  /** The fleet list (a module's status or counts moved). */
  fleet?: true;
  /** The failure queue. */
  dlq?: true;
  /** One module's detail screen, by module id. */
  module?: number;
  /** One proposal screen, by proposal id, plus what it does to the banner. */
  proposal?: ProposalIntent;
}

/**
 * The whole routing policy: which screens an incoming delta invalidates.
 *
 * Exhaustive over `MaestroEvent` — a new event type is a type error here
 * rather than a delta that silently routes nowhere.
 */
export function routeEvent(evt: MaestroEvent): EventPlan {
  switch (evt.type) {
    case "hello":
      // Connection established. State, not data — the indicator's business.
      return {};
    case "failure_handled": {
      const plan: EventPlan = { fleet: true };
      if (evt.data.module_id != null) plan.module = evt.data.module_id;
      const pid = evt.data.proposal?.proposal_id;
      // The agent handled a failure and may have drafted or touched a
      // proposal — but the event doesn't say how that proposal ENDED, so the
      // refetch speaks for it and the banner is left alone.
      if (pid != null) plan.proposal = { id: pid, banner: "keep" };
      return plan;
    }
    case "proposal_applied":
      return {
        fleet: true,
        proposal: { id: evt.data.proposal_id, banner: adaptApplyOutcome(evt.data, "approve") },
      };
    case "proposal_rolled_back":
      // Same `ApplyOutcome` shape as an apply — the ACTION is what makes it
      // read as "Rolled back" (see adaptApplyOutcome).
      return {
        fleet: true,
        proposal: { id: evt.data.proposal_id, banner: adaptApplyOutcome(evt.data, "rollback") },
      };
    case "proposal_rejected":
      return { fleet: true, proposal: { id: evt.data.proposal_id, banner: REJECTED_OUTCOME } };
    case "proposal_reopened":
      // Pending again: any banner from the previous decision is now stale.
      return { fleet: true, proposal: { id: evt.data.proposal_id, banner: "clear" } };
    case "failure_dead_lettered":
    case "failure_replayed":
      return { fleet: true, dlq: true };
    case "registry_reloaded":
      return { fleet: true };
  }
}

/** A screen resource's background refetch — `ScreenData.refresh`. */
type Refresh = (forKey?: ScreenKey) => void;

/** What the caller has on screen. Leave out the rest: a delta for it goes nowhere. */
export interface EventRouterDeps {
  fleet?: Refresh;
  dlq?: Refresh;
  module?: Refresh;
  proposal?: Refresh;
  /**
   * The proposal the operator is LOOKING at, or null if they are anywhere
   * else. Half of the guard: a delta about another proposal has nothing to
   * land on.
   */
  openProposalId?: number | null;
  /**
   * True while one of the operator's OWN writes is in flight for that
   * proposal. The other half of the guard: the host echoes their action back
   * over the socket, and that echo must not race the optimistic update the
   * action is about to write.
   */
  actionBusy?: boolean;
  /** Show the outcome banner for a proposal, or clear it with `null`. */
  showOutcome?: (id: number, outcome: ActionOutcomeView | null) => void;
}

/**
 * A screen's live-event handler: route the delta, then apply the plan.
 *
 * Everything except the proposal intent applies unconditionally — the screen
 * resources own "is this on screen?" — so the only decision left here is the
 * one guard, and it is written once.
 */
export function useEventRouter(deps: EventRouterDeps): (evt: MaestroEvent) => void {
  const { fleet, dlq, module: refreshModule, proposal, openProposalId = null, actionBusy = false, showOutcome } = deps;
  return useCallback(
    (evt: MaestroEvent) => {
      const plan = routeEvent(evt);
      if (plan.fleet) fleet?.();
      if (plan.dlq) dlq?.();
      if (plan.module !== undefined) refreshModule?.(K.module(plan.module));

      const intent = plan.proposal;
      if (intent === undefined) return;
      // THE guard. Stated once, for every event that carries a proposal.
      if (intent.id !== openProposalId || actionBusy) return;
      if (intent.banner !== "keep") {
        showOutcome?.(intent.id, intent.banner === "clear" ? null : intent.banner);
      }
      proposal?.(K.proposal(intent.id));
    },
    [fleet, dlq, refreshModule, proposal, openProposalId, actionBusy, showOutcome],
  );
}
