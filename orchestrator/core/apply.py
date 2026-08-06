"""The apply lifecycle — one owner, a proposal id in, an outcome out (#136).

Applying a proposal used to be assembled from three places: a route that
stamped a status before the gate had run and compensated afterwards, an agent
that held the gate and the terminal statuses, and a helper that held the
cold-restart reconstruction. Answering "what status is this proposal in after
an apply?" meant reading all three.

Rolling one back lives here too (#137), for the same reason and against the
same shape: apply and rollback are the two verbs that write the engine, they
share every guard worth sharing (the proposal must exist, the owning Module
must have a live agent), and when they lived apart they drifted apart. Both
are `proposal id -> ApplyOutcome`; both refuse what cannot be attempted as a
typed `ApplyRefused`; neither leaves anything for its caller to reconcile.

`ApplyLifecycle.apply(proposal_id, approved=...)` is the whole answer now. It
owns the round-trip:

  1. read the proposal and refuse the ones that cannot be applied at all
     (gone, already decided, no live agent) — as exceptions, because these
     never happened and so have no outcome to report;
  2. record the human decision, when there is one (this is what stamps
     `reviewed_at`);
  3. reconstruct the artifact from the row (`ProposalArtifact.from_row`) —
     the SAME shape the hot path hands `apply()` straight after Propose, so a
     restart changes nothing about what the gate sees;
  4. hand it to the owning agent, whose `apply()` records whatever it decides,
     including a block.

Everything it returns is an `ApplyOutcome` whose `status` is already the
proposal's persisted status. A caller has nothing left to reconcile — the host
route maps the outcome to HTTP and broadcasts it, and that is all it does.

Storage- and transport-blind, like the router beside it: db and registry are
injected, and nothing here knows what an HTTP status code is.
"""

from __future__ import annotations

import logging
import pathlib
import sys
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from orchestrator.agents.module_agent import (  # noqa: E402
    APPLIED_STATUS,
    ApplyOutcome,
    ProposalArtifact,
)

log = logging.getLogger(__name__)

# The proposal statuses an Apply may still be attempted from. `pending` is the
# ordinary case; `approved` is a legacy/in-flight stamp that is still an open
# proposal. Anything else has already been decided.
OPEN_STATUSES: frozenset[str] = frozenset({"pending", "approved"})

# Rollback's mirror of that set is a single status, and it is deliberately not
# re-spelled here: it is `APPLIED_STATUS`, imported from the Apply that stamps
# it, so the two ends of one rule cannot drift apart.


class ApplyRefused(Exception):
    """The verb could not be attempted at all — nothing was gated, nothing ran.

    Distinct from a blocked/queued/failed/no-op `ApplyOutcome`, which is what a
    verb that DID run reports. These are the ways the round-trip cannot even
    start; the host maps each subclass to its own HTTP status.
    """


class ProposalNotFound(ApplyRefused):
    """No proposal with that id."""


class ProposalNotOpen(ApplyRefused):
    """Apply: the proposal has already been decided (applied/rejected/...)."""


class ProposalNotApplied(ApplyRefused):
    """Rollback: the proposal is not `applied`, so the engine holds nothing to revert.

    The mirror image of `ProposalNotOpen`, and the one status rule rollback
    has: an Apply that never committed left no snapshot, no stamp and no
    engine write, so there is nothing here to undo and nothing to reconcile.
    """


class RollbackNotConfirmed(ApplyRefused):
    """Rollback: a forced rollback arrived without its matching confirmation echo.

    Forcing is the most destructive primitive in the system — it clobbers a
    third party's change. The caller must re-state which proposal they mean
    (`confirm=<proposal_id>`), so a mis-clicked or scripted force cannot fire
    blind. Refused BEFORE the status check, so an unconfirmed force is told
    what it is missing rather than being deflected by whatever else is wrong.
    """


class AgentNotLoaded(ApplyRefused):
    """The owning Module has no live agent — nothing can reach its engine."""


class AgentLike(Protocol):
    """The slice of ModuleAgent this lifecycle needs."""

    module_id: int

    async def apply(
        self, artifact: ProposalArtifact, *, approved: bool = False
    ) -> ApplyOutcome: ...

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirmed: bool = False
    ) -> ApplyOutcome: ...


class Registry(Protocol):
    """The host's live-agent registry (same one the router resolves against)."""

    def get_by_module_id(self, module_id: int) -> AgentLike | None: ...


class ApplyLifecycle:
    """Applying a proposal and rolling one back, each start to finish.

    `db` is the maestro.db module (or a fake). `run_db` offloads its sync
    psycopg2 calls off the event loop — the host injects the same wrapper its
    routes use; the default awaits the helper inline, which suits tests and
    any caller already on a worker thread.
    """

    def __init__(
        self,
        *,
        db: Any,
        registry: Registry,
        run_db: Callable[..., Awaitable[Any]] | None = None,
    ):
        self.db = db
        self.registry = registry
        self._run_db = run_db

    async def _offload(self, fn, *args, **kwargs):
        if self._run_db is not None:
            return await self._run_db(fn, *args, **kwargs)
        return fn(*args, **kwargs)

    # ----- the two guards both verbs share --------------------------------- #
    async def _load(self, proposal_id: int) -> dict:
        """The proposal row, or the refusal that there is no such proposal."""
        row = await self._offload(self.db.get_proposal, proposal_id)
        if row is None:
            raise ProposalNotFound("proposal not found")
        return row

    def _agent_for(self, row: dict) -> AgentLike:
        """The live agent owning this proposal's Module, or the refusal.

        Every engine write goes through the owning Module's agent — it is the
        only thing holding that Module's adapter — so a Module whose agent is
        not loaded can be neither applied to nor rolled back.
        """
        agent = self.registry.get_by_module_id(row["module_id"])
        if agent is None:
            raise AgentNotLoaded("agent for this Module is not loaded")
        return agent

    async def apply(self, proposal_id: int, *, approved: bool) -> ApplyOutcome:
        """Apply proposal `proposal_id`; return what happened to it.

        `approved` carries the human decision. The gate is what interprets it
        (yellow needs it, green does not, red ignores it) — this method only
        passes it through, so there is exactly one place that decides what an
        approval buys.

        Raises `ApplyRefused` when the round-trip cannot start. Otherwise the
        returned outcome's `status` is the proposal's persisted status: the
        agent recorded it, including a governance block, before returning.
        """
        row = await self._load(proposal_id)

        status = row.get("status")
        if status not in OPEN_STATUSES:
            raise ProposalNotOpen(
                f"proposal is {status} — only pending/approved can be applied"
            )

        agent = self._agent_for(row)

        if approved:
            # Record the human decision itself, before the gate sees it. The
            # `approved` transition is what stamps `reviewed_at`, and that
            # timestamp is the ledger's only trace that a person authorised
            # this write — it has to survive whatever the gate then decides.
            #
            # This is NOT the optimistic pre-stamp it replaces. `approved` no
            # longer stands in for the outcome: every way the Apply below can
            # end records its own terminal status, blocks included, so nothing
            # downstream has to notice this write and correct it. An audit
            # stamp with an owner, not a bet with a compensator.
            await self._offload(self.db.update_proposal_status, proposal_id, "approved")

        outcome = await agent.apply(ProposalArtifact.from_row(row), approved=approved)
        log.info(
            "[apply] proposal=%s approved=%s -> %s", proposal_id, approved, outcome.status
        )
        return outcome

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirm: int | None = None
    ) -> ApplyOutcome:
        """Roll proposal `proposal_id` back to its pre-Apply snapshot.

        The reverse verb, and the same contract as `apply`: it loads the row,
        refuses what cannot be rolled back as a typed `ApplyRefused`, and hands
        off to the owning agent, which owns the rest — the drift check against
        `applied_version`, the re-snapshot that keeps a forced rollback itself
        reversible, the no-op when live content already matches the snapshot,
        and the recording of whatever it decides.

        `force` overrides the drift guard: use it when a third party's change
        appeared after our Apply and you mean to clobber it anyway. It requires
        `confirm` to equal `proposal_id` — the explicit echo that turns a
        blind `force=true` into a stated intention. `confirm` is ignored
        entirely when `force` is absent, where it means nothing.

        The agent is told `confirmed=force` only because the echo was validated
        HERE, one line above. It is a separate flag rather than a re-derivation
        of `force` inside the agent precisely so a direct caller (a script, a
        test) that forces without going through this check is recorded as the
        unconfirmed force it is.
        """
        row = await self._load(proposal_id)

        if force and confirm != proposal_id:
            raise RollbackNotConfirmed(
                "force requires confirm=<proposal_id> to proceed — "
                f"re-state the proposal id (confirm={proposal_id}) to override"
            )

        # ONE status rule, not a reconciliation. An Apply records its snapshot,
        # its event and its stamp in a single transaction (#132), so a proposal
        # that is not `applied` is one whose Apply never committed: no engine
        # write to reverse, and nothing half-written to read the apply event
        # for.
        status = row.get("status")
        if status != APPLIED_STATUS:
            raise ProposalNotApplied(
                f"proposal is {status} — only an applied proposal can be rolled back"
            )

        agent = self._agent_for(row)

        outcome = await agent.rollback(proposal_id, force=force, confirmed=force)
        log.info(
            "[rollback] proposal=%s force=%s -> %s", proposal_id, force, outcome.status
        )
        return outcome
