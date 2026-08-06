"""The Apply gate — the three-branch decision the governance zone drives
(DESIGN.md §5).

`impact.effective_zone` answers *which zone applies* (the stricter of the
Module ceiling and the per-change impact). This module answers the question
that follows from it, and it is a different question: **may this Apply
proceed, and if not, what is the proposal's terminal state?**

    red                     -> blocked (nothing is ever written)
    yellow without approval -> queued  (propose-then-wait; nothing is written)
    otherwise               -> proceed (green, or yellow with an approval)

It lives apart from `ModuleAgent` for the same reason `impact` does: the gate
is the safety decision, and it must be exercisable — and reviewable — without
an adapter, a database or an actual Apply. Nothing here does I/O; given a
ceiling, an impact and an approval it returns a `GateDecision`.

What is deliberately NOT here: the engine-capability check (an engine with no
WRITE_SOURCE is a Propose-only *engine*, not a governance verdict). The agent
composes that with this decision — see `ModuleAgent._gate`.
"""

from __future__ import annotations

from dataclasses import dataclass

from orchestrator.agents.impact import Zone, effective_zone, is_unassessable

# The `ApplyOutcome.status` values a gate verdict maps to. Named here because
# the gate is what decides them; the agent copies them onto the outcome.
BLOCKED = "blocked"
QUEUED = "queued"

# The operator-facing reasons. Module-level so the wording is assertable
# without running an Apply (and so #144's unassessable-vs-red distinction has
# exactly one home).
REASON_RED = "apply_zone=red — Apply is blocked entirely"
REASON_UNASSESSABLE = (
    "unassessable — no readable source or diff to assess; "
    "Apply blocked until the change can be classified"
)
REASON_AWAITING_APPROVAL = "apply_zone=yellow — awaiting human approval"


@dataclass(frozen=True)
class GateDecision:
    """One gate verdict: the zone it was made under, and what follows from it.

    `status` is None when the Apply may proceed; otherwise it is the
    `ApplyOutcome.status` the caller must report ("blocked" or "queued").
    `reason` is the operator-facing why, empty on a proceed.
    """

    zone: str
    status: str | None = None
    reason: str = ""

    @property
    def proceed(self) -> bool:
        """True when nothing in the gate stands between this and the engine."""
        return self.status is None

    @property
    def terminal(self) -> bool:
        """True when this verdict ENDS the proposal's life.

        A block is terminal — the change will never be written under this
        verdict, so it is recorded. A queue is not: the proposal stays open,
        waiting for the approval that turns it into a real Apply, so nothing
        is recorded for it.
        """
        return self.status == BLOCKED


def gate_apply(
    *,
    ceiling: str | None,
    impact: str | None,
    impact_verdict: str | None = None,
    approved: bool,
) -> GateDecision:
    """Decide whether an Apply may proceed, from governance alone.

    `ceiling` is the Module's static `apply_zone`; `impact` the per-change
    zone from the classifier (both may be None/unknown — `effective_zone`
    resolves those to the safe default). `impact_verdict` is the classifier's
    machine-readable assessability tag (`ImpactVerdict`, #166) and only ever
    affects the WORDING of a red block (#144): an unassessable change must not
    be told it hit a red ceiling the Module does not have.
    """
    zone = effective_zone(ceiling, impact)

    if zone == Zone.RED:
        return GateDecision(
            zone=zone,
            status=BLOCKED,
            reason=(
                REASON_UNASSESSABLE
                if is_unassessable(impact, impact_verdict)
                else REASON_RED
            ),
        )
    if zone == Zone.YELLOW and not approved:
        return GateDecision(zone=zone, status=QUEUED, reason=REASON_AWAITING_APPROVAL)
    return GateDecision(zone=zone)
