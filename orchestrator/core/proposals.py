"""The proposal lifecycle — every decision about a proposal, in one place.

    pending ──reject──> rejected ──reopen──> pending
       │
       └──apply──> applied ──rollback──> rolled_back
             └───> blocked | conflict | failed

`ProposalLifecycle` has one method per arrow. Each takes a proposal id, and each
either does the whole thing or raises a `ProposalRefused` that says why it could
not start. A caller has no status to check first and none to reconcile after; the
host's routes turn the result into HTTP and broadcast it, and that is all.

What holds across all four:

  * **One at a time.** While one verb is working on a proposal, any other is
    refused (`ProposalBusy`). An Apply spends seconds inside the engine; without
    this a second approval, or a rejection, could land in the middle of it.
  * **The database has the last word.** The row read at the start only picks the
    refusal message. The write names the statuses it may move from, so a decision
    made elsewhere in the meantime wins and this one is refused.
  * **The agent records the outcome.** Apply and rollback hand over to the owning
    Module's agent, the only thing holding its engine adapter. It runs the gate
    and stores whatever happened, a block included, before returning.

An Apply rebuilds its artifact from the stored row (`ProposalArtifact.from_row`),
the same shape Propose hands the agent directly, so a restart between the two
changes nothing about what the gate sees.

Storage- and transport-blind, like the router beside it: db and registry are
injected, and nothing here knows what an HTTP status code is.
"""

from __future__ import annotations

import logging
import pathlib
import sys
from collections.abc import Awaitable, Callable, Collection, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from orchestrator.agents.module_agent import (  # noqa: E402
    APPLIED_STATUS,
    OPEN_STATUSES,
    ApplyOutcome,
    ProposalArtifact,
)

log = logging.getLogger(__name__)

REJECTED_STATUS = "rejected"
PENDING_STATUS = "pending"


class ProposalRefused(Exception):
    """The verb could not be attempted at all — nothing was gated, nothing ran.

    Distinct from a blocked/queued/failed/no-op `ApplyOutcome`, which is what a
    verb that DID run reports. These are the ways the round-trip cannot even
    start; the host maps each subclass to its own HTTP status.
    """


class ProposalNotFound(ProposalRefused):
    """No proposal with that id."""


class ProposalNotOpen(ProposalRefused):
    """Apply, reject: the proposal has already been decided."""


class ProposalNotRejected(ProposalRefused):
    """Reopen: only a rejection can be taken back."""


class ProposalBusy(ProposalRefused):
    """Another decision about this proposal is still being carried out."""


class ProposalNotApplied(ProposalRefused):
    """Rollback: the proposal is not `applied`, so the engine holds nothing to revert.

    The mirror image of `ProposalNotOpen`, and the one status rule rollback
    has: an Apply that never committed left no snapshot, no stamp and no
    engine write, so there is nothing here to undo and nothing to reconcile.
    """


class RollbackNotConfirmed(ProposalRefused):
    """Rollback: a forced rollback arrived without its matching confirmation echo.

    Forcing is the most destructive primitive in the system — it clobbers a
    third party's change. The caller must re-state which proposal they mean
    (`confirm=<proposal_id>`), so a mis-clicked or scripted force cannot fire
    blind. Refused BEFORE the status check, so an unconfirmed force is told
    what it is missing rather than being deflected by whatever else is wrong.
    """


class AgentNotLoaded(ProposalRefused):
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


class ProposalLifecycle:
    """Apply, reject, reopen and roll back a proposal, each start to finish.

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
        # Proposals a verb is working on right now. In memory is enough: one
        # host process owns the engine writes.
        self._busy: set[int] = set()

    async def _offload(self, fn, *args, **kwargs):
        if self._run_db is not None:
            return await self._run_db(fn, *args, **kwargs)
        return fn(*args, **kwargs)

    # ----- what the verbs share --------------------------------------------- #
    @contextmanager
    def _claim(self, proposal_id: int) -> Iterator[None]:
        """Hold the proposal for one verb, or refuse if another one has it."""
        if proposal_id in self._busy:
            raise ProposalBusy("another action on this proposal is still running")
        self._busy.add(proposal_id)
        try:
            yield
        finally:
            self._busy.discard(proposal_id)

    async def _move(
        self,
        row: dict,
        to: str,
        *,
        expected: Collection[str],
        refusal: type[ProposalRefused],
        rule: str,
    ) -> None:
        """Move a proposal to `to`, or raise `refusal` naming what it is instead."""
        proposal_id = row["id"]
        if row.get("status") in expected:
            if await self._offload(
                self.db.update_proposal_status, proposal_id, to, expected=expected
            ):
                return
            row = await self._load(proposal_id)  # decided since we read it
        raise refusal(f"proposal is {row.get('status')} — {rule}")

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

        Raises `ProposalRefused` when the round-trip cannot start. Otherwise the
        returned outcome's `status` is the proposal's persisted status: the
        agent recorded it, including a governance block, before returning.
        """
        with self._claim(proposal_id):
            row = await self._load(proposal_id)
            rule = "only pending/approved can be applied"
            if row.get("status") not in OPEN_STATUSES:
                raise ProposalNotOpen(f"proposal is {row.get('status')} — {rule}")

            agent = self._agent_for(row)

            if approved:
                # Record the human decision itself, before the gate sees it. The
                # `approved` transition is what stamps `reviewed_at`, and that
                # timestamp is the ledger's only trace that a person authorised
                # this write — it has to survive whatever the gate then decides.
                # It does not stand in for the outcome: every way the Apply below
                # can end records its own status.
                await self._move(
                    row, "approved",
                    expected=OPEN_STATUSES, refusal=ProposalNotOpen, rule=rule,
                )

            outcome = await agent.apply(ProposalArtifact.from_row(row), approved=approved)
        log.info(
            "[apply] proposal=%s approved=%s -> %s", proposal_id, approved, outcome.status
        )
        return outcome

    async def reject(self, proposal_id: int) -> None:
        """Turn an open proposal down. Nothing is written to the engine.

        The proposal stays in the ledger and `reopen` brings it back: nothing an
        agent proposes is ever destroyed.
        """
        with self._claim(proposal_id):
            await self._move(
                await self._load(proposal_id), REJECTED_STATUS,
                expected=OPEN_STATUSES, refusal=ProposalNotOpen,
                rule="only pending/approved can be rejected",
            )

    async def reopen(self, proposal_id: int) -> None:
        """Take a rejection back: the proposal is pending again.

        Writes nothing to the engine. A revived proposal still has to clear the
        Apply gate, and its `base_version` makes the engine refuse it if the
        source has moved on since, so this cannot bring back a stale write.
        """
        with self._claim(proposal_id):
            await self._move(
                await self._load(proposal_id), PENDING_STATUS,
                expected={REJECTED_STATUS}, refusal=ProposalNotRejected,
                rule="only a rejected proposal can be reopened",
            )

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirm: int | None = None
    ) -> ApplyOutcome:
        """Roll proposal `proposal_id` back to its pre-Apply snapshot.

        The reverse verb, and the same contract as `apply`: it loads the row,
        refuses what cannot be rolled back as a typed `ProposalRefused`, and hands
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
        with self._claim(proposal_id):
            row = await self._load(proposal_id)

            if force and confirm != proposal_id:
                raise RollbackNotConfirmed(
                    "force requires confirm=<proposal_id> to proceed — "
                    f"re-state the proposal id (confirm={proposal_id}) to override"
                )

            # ONE status rule, not a reconciliation. An Apply records its
            # snapshot, its event and its stamp in a single transaction (#132),
            # so a proposal that is not `applied` is one whose Apply never
            # committed: no engine write to reverse.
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
