"""The apply lifecycle and the gate it enforces (#136).

Two seams, both exercisable without an Apply and without a host:

  * `orchestrator.agents.gate` — the three-branch decision the governance zone
    drives. No adapter, no db, no engine: a ceiling, an impact and an approval
    go in, a verdict comes out.
  * `orchestrator.core.proposals.ProposalLifecycle` — the single owner of "proposal id
    + approval -> outcome". Faked db + registry; the agent it delegates to is a
    recorder, because what is under test here is the round-trip, not the write.

The safety default that an unclassified proposal is review-required, not
autonomous, is asserted once — at the bottom, across every entry point that
can see an unclassified change.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from maestro.db import PROPOSAL_STATUSES
from orchestrator.agents.gate import (
    BLOCKED,
    QUEUED,
    REASON_AWAITING_APPROVAL,
    REASON_RED,
    REASON_UNASSESSABLE,
    GateDecision,
    gate_apply,
)
from orchestrator.agents.impact import (
    UNCLASSIFIED_ZONE,
    ImpactVerdict,
    Zone,
    ZoneBasis,
    effective_zone,
)
from orchestrator.agents.module_agent import ApplyOutcome, ProposalArtifact
from orchestrator.core.proposals import (
    AgentNotLoaded,
    ProposalBusy,
    ProposalLifecycle,
    ProposalNotApplied,
    ProposalNotFound,
    ProposalNotOpen,
    ProposalNotRejected,
    ProposalRefused,
    RollbackNotConfirmed,
)

# ============================================================================ #
# 1. The gate decision — named, and testable without an apply
# ============================================================================ #

class TestGateDecision:
    """red blocks; yellow without approval queues; otherwise proceed."""

    def test_red_ceiling_blocks(self):
        d = gate_apply(ceiling=Zone.RED, impact=Zone.GREEN, approved=True)
        assert d.status == BLOCKED
        assert d.zone == Zone.RED
        assert not d.proceed

    def test_red_impact_blocks_a_green_module(self):
        """The per-change impact pulls autonomy DOWN — a green ceiling cannot
        rescue a red change."""
        d = gate_apply(ceiling=Zone.GREEN, impact=Zone.RED, approved=True)
        assert d.status == BLOCKED
        assert d.zone == Zone.RED

    def test_red_block_reason_names_the_ceiling(self):
        d = gate_apply(ceiling=Zone.RED, impact=Zone.GREEN, approved=True)
        assert d.reason == REASON_RED

    def test_unassessable_red_says_it_could_not_assess(self):
        """#144: an unassessable change blocks IDENTICALLY, but must not blame
        a red ceiling the Module does not have."""
        d = gate_apply(
            ceiling=Zone.GREEN,
            impact=Zone.RED,
            impact_verdict=ImpactVerdict.UNASSESSABLE,
            approved=True,
        )
        assert d.status == BLOCKED
        assert d.reason == REASON_UNASSESSABLE
        assert "apply_zone=red" not in d.reason

    def test_genuine_red_impact_keeps_the_red_reason(self):
        d = gate_apply(
            ceiling=Zone.GREEN,
            impact=Zone.RED,
            impact_verdict=ImpactVerdict.ASSESSED,
            approved=True,
        )
        assert d.reason == REASON_RED

    def test_yellow_without_approval_queues(self):
        d = gate_apply(ceiling=Zone.YELLOW, impact=Zone.GREEN, approved=False)
        assert d.status == QUEUED
        assert d.zone == Zone.YELLOW
        assert d.reason == REASON_AWAITING_APPROVAL

    def test_yellow_with_approval_proceeds(self):
        d = gate_apply(ceiling=Zone.YELLOW, impact=Zone.GREEN, approved=True)
        assert d.proceed
        assert d.status is None
        assert d.zone == Zone.YELLOW

    def test_green_proceeds_without_approval(self):
        d = gate_apply(ceiling=Zone.GREEN, impact=Zone.GREEN, approved=False)
        assert d.proceed
        assert d.zone == Zone.GREEN

    def test_green_ceiling_yellow_impact_queues(self):
        d = gate_apply(ceiling=Zone.GREEN, impact=Zone.YELLOW, approved=False)
        assert d.status == QUEUED
        assert d.zone == Zone.YELLOW

    def test_zone_is_the_stricter_of_ceiling_and_impact(self):
        """The gate reports the SAME zone the shared formula computes — it
        does not reimplement the stricter-of rule."""
        for ceiling in (Zone.GREEN, Zone.YELLOW, Zone.RED):
            for impact in (Zone.GREEN, Zone.YELLOW, Zone.RED):
                d = gate_apply(ceiling=ceiling, impact=impact, approved=True)
                assert d.zone == effective_zone(ceiling, impact)

    def test_approval_never_unblocks_red(self):
        for approved in (True, False):
            d = gate_apply(ceiling=Zone.RED, impact=Zone.GREEN, approved=approved)
            assert d.status == BLOCKED

    # ---- terminal vs open ------------------------------------------------- #

    def test_a_block_is_terminal(self):
        """A block ends the proposal — which is why it gets recorded."""
        d = gate_apply(ceiling=Zone.RED, impact=Zone.RED, approved=True)
        assert d.terminal

    def test_a_queue_is_not_terminal(self):
        """A queue leaves the proposal open, waiting for its approval."""
        d = gate_apply(ceiling=Zone.YELLOW, impact=Zone.GREEN, approved=False)
        assert not d.terminal

    def test_a_proceed_is_not_terminal(self):
        d = gate_apply(ceiling=Zone.GREEN, impact=Zone.GREEN, approved=False)
        assert not d.terminal

    def test_decision_is_immutable(self):
        """A verdict cannot be edited after the fact."""
        d = GateDecision(zone=Zone.RED, status=BLOCKED, reason="x")
        with pytest.raises(dataclasses.FrozenInstanceError):
            d.zone = Zone.GREEN  # type: ignore[misc]


# ============================================================================ #
# 2. The lifecycle owner — proposal id + approval -> outcome
# ============================================================================ #

def _row(pid: int = 1, *, status: str = "pending", module_id: int = 7, **kw) -> dict:
    row = {
        "id": pid,
        "module_id": module_id,
        "status": status,
        "diff": "--- a\n+++ b\n",
        "rationale": "fix it",
        "confidence": 0.85,
        "base_version": "v1",
        "new_content": "x = 1",
        "impact": Zone.GREEN,
        "impact_reasons": ["body-only, backward-compatible, high-confidence change"],
        "impact_verdict": ImpactVerdict.ASSESSED,
    }
    row.update(kw)
    return row


class FakeDb:
    """Just the read and the audit stamp the lifecycle does itself."""

    def __init__(self, rows: dict[int, dict] | None = None):
        self._rows = rows or {}
        self.get_calls: list[int] = []
        self.status_writes: list[tuple[int, str]] = []

    def get_proposal(self, proposal_id: int) -> dict | None:
        self.get_calls.append(proposal_id)
        return self._rows.get(proposal_id)

    def update_proposal_status(
        self, proposal_id: int, status: str, *, expected=None, **_
    ) -> bool:
        if status not in PROPOSAL_STATUSES:
            raise ValueError(f"unknown proposal status {status!r}")
        row = self._rows[proposal_id]
        if expected is not None and row["status"] not in expected:
            return False
        row["status"] = status
        self.status_writes.append((proposal_id, status))
        return True


class RecordingAgent:
    """An agent that reports what it was handed instead of applying it."""

    def __init__(self, module_id: int = 7, outcome: ApplyOutcome | None = None):
        self.module_id = module_id
        self.calls: list[dict] = []
        self.rollback_calls: list[dict] = []
        self._outcome = outcome or ApplyOutcome(
            status="applied", zone=Zone.GREEN, proposal_id=1, new_version="v2",
        )

    async def apply(self, artifact: ProposalArtifact, *, approved: bool = False):
        self.calls.append({"artifact": artifact, "approved": approved})
        return self._outcome

    async def rollback(self, proposal_id: int, *, force: bool = False,
                       confirmed: bool = False):
        self.rollback_calls.append(
            {"proposal_id": proposal_id, "force": force, "confirmed": confirmed}
        )
        return self._outcome


class FakeRegistry:
    def __init__(self, agent=None):
        self._agent = agent

    def get_by_module_id(self, module_id: int):
        if self._agent is not None and self._agent.module_id == module_id:
            return self._agent
        return None


def _lifecycle(rows=None, agent=None, run_db=None) -> tuple[ProposalLifecycle, FakeDb, RecordingAgent]:
    agent = agent if agent is not None else RecordingAgent()
    db = FakeDb(rows if rows is not None else {1: _row(1)})
    return (
        ProposalLifecycle(db=db, registry=FakeRegistry(agent), run_db=run_db),
        db,
        agent,
    )


class TestProposalLifecycleRefusals:
    """The three ways the round-trip cannot start. None of them ran a gate, so
    none of them has an outcome to report — they raise."""

    pytestmark = pytest.mark.asyncio

    async def test_missing_proposal_raises_not_found(self):
        lc, _, agent = _lifecycle(rows={})
        with pytest.raises(ProposalNotFound):
            await lc.apply(404, approved=True)
        assert agent.calls == []

    async def test_already_decided_proposal_raises_not_open(self):
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        with pytest.raises(ProposalNotOpen):
            await lc.apply(1, approved=True)
        assert agent.calls == []

    async def test_not_open_message_names_the_status(self):
        lc, _, _ = _lifecycle(rows={1: _row(1, status="rejected")})
        with pytest.raises(ProposalNotOpen) as exc:
            await lc.apply(1, approved=True)
        assert "rejected" in str(exc.value)

    async def test_unloaded_agent_raises_agent_not_loaded(self):
        lc = ProposalLifecycle(db=FakeDb({1: _row(1)}), registry=FakeRegistry(None))
        with pytest.raises(AgentNotLoaded):
            await lc.apply(1, approved=True)

    async def test_every_refusal_is_an_apply_refused(self):
        """One base type, so a caller that does not care which can catch once."""
        for cls in (ProposalNotFound, ProposalNotOpen, AgentNotLoaded):
            assert issubclass(cls, ProposalRefused)

    async def test_pending_and_approved_are_both_applicable(self):
        for status in ("pending", "approved"):
            lc, _, agent = _lifecycle(rows={1: _row(1, status=status)})
            await lc.apply(1, approved=True)
            assert len(agent.calls) == 1, f"status={status} should be applicable"


class TestProposalLifecycleRoundTrip:
    pytestmark = pytest.mark.asyncio

    async def test_returns_the_agents_outcome_unchanged(self):
        outcome = ApplyOutcome(status="conflict", zone=Zone.YELLOW, proposal_id=1,
                               snapshot_id=9, reason="stale anchor")
        lc, _, _ = _lifecycle(agent=RecordingAgent(outcome=outcome))
        assert await lc.apply(1, approved=True) is outcome

    async def test_the_approval_is_passed_through_to_the_gate(self):
        for approved in (True, False):
            lc, _, agent = _lifecycle()
            await lc.apply(1, approved=approved)
            assert agent.calls[-1]["approved"] is approved

    async def test_the_artifact_is_rebuilt_from_the_row(self):
        """The COLD path: everything apply() needs comes from the persisted
        row, so a restart between Propose and Apply changes nothing."""
        lc, _, agent = _lifecycle(rows={1: _row(1, impact=Zone.RED,
                                                impact_reasons=["dangerous"],
                                                impact_verdict=ImpactVerdict.UNASSESSABLE)})
        await lc.apply(1, approved=True)

        artifact = agent.calls[0]["artifact"]
        assert isinstance(artifact, ProposalArtifact)
        assert artifact.proposal_id == 1
        assert artifact.new_content == "x = 1"
        assert artifact.base_version == "v1"
        assert artifact.impact == Zone.RED
        assert artifact.impact_reasons == ["dangerous"]
        assert artifact.impact_verdict == ImpactVerdict.UNASSESSABLE

    async def test_the_owning_modules_agent_is_the_one_called(self):
        lc = ProposalLifecycle(
            db=FakeDb({1: _row(1, module_id=99)}),
            registry=FakeRegistry(RecordingAgent(module_id=7)),
        )
        with pytest.raises(AgentNotLoaded):
            await lc.apply(1, approved=True)

    async def test_every_db_call_goes_through_the_injected_offload(self):
        """The host hands in its own to_thread wrapper; the lifecycle must use
        it rather than calling sync psycopg2 on the event loop."""
        seen: list = []

        async def run_db(fn, *args, **kwargs):
            seen.append(fn.__name__)
            return fn(*args, **kwargs)

        lc, _, _ = _lifecycle(run_db=run_db)
        await lc.apply(1, approved=True)
        assert seen == ["get_proposal", "update_proposal_status"]


class TestProposalLifecycleRecordsTheHumanDecision:
    """An approval is a fact about a person, not about the outcome.

    Stamping `approved` is what writes `reviewed_at` (maestro/db), the
    ledger's only trace that someone authorised the write. It is recorded
    before the gate runs and stands regardless of what the gate then decides —
    but unlike the route's old pre-stamp, nothing has to compensate for it,
    because the Apply records its own terminal status.
    """

    pytestmark = pytest.mark.asyncio

    async def test_an_approval_is_recorded_before_the_apply(self):
        lc, db, agent = _lifecycle()
        await lc.apply(1, approved=True)
        assert db.status_writes == [(1, "approved")]
        assert agent.calls, "the apply must still run after the stamp"

    async def test_a_block_does_not_erase_the_approval_record(self):
        """The person decided; the gate disagreed. Both are true."""
        blocked = ApplyOutcome(status="blocked", zone=Zone.RED, proposal_id=1,
                               reason="apply_zone=red")
        lc, db, _ = _lifecycle(agent=RecordingAgent(outcome=blocked))
        await lc.apply(1, approved=True)
        assert (1, "approved") in db.status_writes

    async def test_an_unapproved_apply_records_no_decision(self):
        """Nobody decided anything — an autonomous green apply is not a review."""
        lc, db, _ = _lifecycle()
        await lc.apply(1, approved=False)
        assert db.status_writes == []

    async def test_a_refused_apply_records_no_decision(self):
        """Nothing was applied, so nothing is stamped."""
        lc, db, _ = _lifecycle(rows={1: _row(1, status="applied")})
        with pytest.raises(ProposalNotOpen):
            await lc.apply(1, approved=True)
        assert db.status_writes == []


class TestRejectAndReopen:
    pytestmark = pytest.mark.asyncio

    async def test_an_open_proposal_can_be_rejected(self):
        for status in ("pending", "approved"):
            lc, db, agent = _lifecycle(rows={1: _row(1, status=status)})
            await lc.reject(1)
            assert db.status_writes == [(1, "rejected")]
            assert agent.calls == [], "a rejection never reaches the engine"

    async def test_a_decided_proposal_cannot_be_rejected(self):
        for status in ("applied", "rejected", "blocked", "rolled_back"):
            lc, db, _ = _lifecycle(rows={1: _row(1, status=status)})
            with pytest.raises(ProposalNotOpen, match=status):
                await lc.reject(1)
            assert db.status_writes == []

    async def test_a_rejection_can_be_taken_back(self):
        lc, db, _ = _lifecycle(rows={1: _row(1, status="rejected")})
        await lc.reopen(1)
        assert db.status_writes == [(1, "pending")]

    async def test_only_a_rejection_can_be_taken_back(self):
        for status in ("pending", "approved", "applied", "failed"):
            lc, db, _ = _lifecycle(rows={1: _row(1, status=status)})
            with pytest.raises(ProposalNotRejected, match=status):
                await lc.reopen(1)
            assert db.status_writes == []

    async def test_a_module_with_no_live_agent_can_still_be_tidied_up(self):
        """Neither verb writes the engine, so neither needs the agent."""
        lc = ProposalLifecycle(db=FakeDb({1: _row(1)}), registry=FakeRegistry(None))
        await lc.reject(1)
        await lc.reopen(1)

    async def test_missing_proposals_are_not_found(self):
        lc, _, _ = _lifecycle(rows={})
        for verb in (lc.reject, lc.reopen):
            with pytest.raises(ProposalNotFound):
                await verb(404)


class TestTwoDecisionsAtOnce:
    """The status read first is out of date the moment something else runs."""

    pytestmark = pytest.mark.asyncio

    async def test_nothing_else_touches_a_proposal_while_it_is_being_applied(self):
        started, finish = asyncio.Event(), asyncio.Event()

        class SlowEngine(RecordingAgent):
            async def apply(self, artifact, *, approved=False):
                started.set()
                await finish.wait()
                return await super().apply(artifact, approved=approved)

        lc, db, agent = _lifecycle(agent=SlowEngine())
        first = asyncio.create_task(lc.apply(1, approved=True))
        await asyncio.wait_for(started.wait(), timeout=5)

        with pytest.raises(ProposalBusy):
            await lc.apply(1, approved=True)
        with pytest.raises(ProposalBusy):
            await lc.reject(1)
        finish.set()
        await first

        assert len(agent.calls) == 1
        assert db.status_writes == [(1, "approved")]

    async def test_a_proposal_is_free_again_after_a_refusal_or_a_crash(self):
        class Broken(RecordingAgent):
            async def apply(self, artifact, *, approved=False):
                raise RuntimeError("engine client blew up")

        lc, _, _ = _lifecycle(agent=Broken())
        with pytest.raises(RuntimeError):
            await lc.apply(1, approved=True)
        with pytest.raises(ProposalNotRejected):
            await lc.reopen(1)

        await lc.reject(1)

    async def test_the_database_wins_over_the_row_read_first(self):
        """Decided elsewhere between our read and our write."""
        lc, db, agent = _lifecycle()
        row = db._rows[1]
        read = db.get_proposal

        def read_then_lose_the_race(pid):
            seen = dict(read(pid))
            row["status"] = "applied"
            return seen

        db.get_proposal = read_then_lose_the_race

        with pytest.raises(ProposalNotOpen, match="applied"):
            await lc.apply(1, approved=True)
        assert agent.calls == []
        assert row["status"] == "applied"


# ============================================================================ #
# 2b. The reverse verb — rollback, owned by the same lifecycle (#137)
# ============================================================================ #

class TestRollbackLifecycleRefusals:
    """The ways a rollback cannot start. Same base type as an apply's, so a
    caller that does not care which can catch once."""

    pytestmark = pytest.mark.asyncio

    async def test_missing_proposal_raises_not_found(self):
        lc, _, agent = _lifecycle(rows={})
        with pytest.raises(ProposalNotFound):
            await lc.rollback(404)
        assert agent.rollback_calls == []

    async def test_a_proposal_that_was_never_applied_is_refused(self):
        for status in ("pending", "approved", "rejected", "failed", "rolled_back"):
            lc, _, agent = _lifecycle(rows={1: _row(1, status=status)})
            with pytest.raises(ProposalNotApplied):
                await lc.rollback(1)
            assert agent.rollback_calls == [], f"status={status} must not reach the agent"

    async def test_not_applied_message_names_the_status(self):
        lc, _, _ = _lifecycle(rows={1: _row(1, status="rejected")})
        with pytest.raises(ProposalNotApplied) as exc:
            await lc.rollback(1)
        assert "rejected" in str(exc.value)

    async def test_an_applied_proposal_reaches_the_agent(self):
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        await lc.rollback(1)
        assert agent.rollback_calls == [
            {"proposal_id": 1, "force": False, "confirmed": False}
        ]

    async def test_unloaded_agent_raises_agent_not_loaded(self):
        lc = ProposalLifecycle(
            db=FakeDb({1: _row(1, status="applied")}), registry=FakeRegistry(None)
        )
        with pytest.raises(AgentNotLoaded):
            await lc.rollback(1)

    async def test_every_rollback_refusal_is_an_apply_refused(self):
        for cls in (ProposalNotFound, ProposalNotApplied, RollbackNotConfirmed):
            assert issubclass(cls, ProposalRefused)

    # ---- the force/confirm echo ------------------------------------------- #

    async def test_force_without_confirm_is_refused(self):
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        with pytest.raises(RollbackNotConfirmed):
            await lc.rollback(1, force=True)
        assert agent.rollback_calls == [], "an unconfirmed force must never reach the engine"

    async def test_force_with_a_mismatched_confirm_is_refused(self):
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        with pytest.raises(RollbackNotConfirmed):
            await lc.rollback(1, force=True, confirm=2)
        assert agent.rollback_calls == []

    async def test_the_refusal_names_the_echo_the_caller_must_send(self):
        lc, _, _ = _lifecycle(rows={1: _row(1, status="applied")})
        with pytest.raises(RollbackNotConfirmed) as exc:
            await lc.rollback(1, force=True)
        assert "confirm" in str(exc.value)

    async def test_a_confirmed_force_proceeds_and_is_recorded_as_confirmed(self):
        """`confirmed` is true only because the echo was checked HERE."""
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        await lc.rollback(1, force=True, confirm=1)
        assert agent.rollback_calls == [
            {"proposal_id": 1, "force": True, "confirmed": True}
        ]

    async def test_confirm_is_ignored_when_force_is_absent(self):
        """It means nothing without a force, so a wrong one cannot block a
        plain rollback."""
        lc, _, agent = _lifecycle(rows={1: _row(1, status="applied")})
        await lc.rollback(1, confirm=999)
        assert agent.rollback_calls[0]["confirmed"] is False

    async def test_an_unconfirmed_force_is_told_that_before_anything_else(self):
        """A caller who forgot the echo learns THAT, not whatever else is also
        wrong — otherwise fixing one refusal just uncovers the next."""
        lc, _, _ = _lifecycle(rows={1: _row(1, status="pending")})
        with pytest.raises(RollbackNotConfirmed):
            await lc.rollback(1, force=True)


class TestRollbackLifecycleRoundTrip:
    pytestmark = pytest.mark.asyncio

    async def test_returns_the_agents_outcome_unchanged(self):
        outcome = ApplyOutcome(status="no_op", zone=Zone.YELLOW,
                               zone_basis=ZoneBasis.CEILING, proposal_id=1,
                               reason="already at snapshot state")
        lc, _, _ = _lifecycle(rows={1: _row(1, status="applied")},
                              agent=RecordingAgent(outcome=outcome))
        assert await lc.rollback(1) is outcome

    async def test_the_owning_modules_agent_is_the_one_called(self):
        lc = ProposalLifecycle(
            db=FakeDb({1: _row(1, status="applied", module_id=99)}),
            registry=FakeRegistry(RecordingAgent(module_id=7)),
        )
        with pytest.raises(AgentNotLoaded):
            await lc.rollback(1)

    async def test_the_read_goes_through_the_injected_offload(self):
        seen: list = []

        async def run_db(fn, *args, **kwargs):
            seen.append(fn.__name__)
            return fn(*args, **kwargs)

        lc, _, _ = _lifecycle(rows={1: _row(1, status="applied")}, run_db=run_db)
        await lc.rollback(1)
        assert seen == ["get_proposal"]

    async def test_a_rollback_stamps_no_status_of_its_own(self):
        """Unlike an approval, a rollback is not a human decision to record —
        the agent records what actually happened to the engine."""
        lc, db, _ = _lifecycle(rows={1: _row(1, status="applied")})
        await lc.rollback(1)
        assert db.status_writes == []


# ============================================================================ #
# 2c. Which zone an outcome carries (#137)
# ============================================================================ #

class TestZoneBasisIsUnambiguous:
    """An outcome's `zone` means two different things depending on the verb
    that produced it. `zone_basis` is what makes them tellable apart without
    knowing which verb ran."""

    def test_the_two_bases_are_distinct(self):
        assert ZoneBasis.EFFECTIVE != ZoneBasis.CEILING

    def test_an_outcome_defaults_to_the_apply_reading(self):
        """Every gate verdict and every apply branch reports the effective
        zone, so that is the default a bare construction gets."""
        assert ApplyOutcome(status="queued", zone=Zone.YELLOW).zone_basis == (
            ZoneBasis.EFFECTIVE
        )

    def test_the_basis_travels_over_the_wire(self):
        from orchestrator.host import serialize

        out = serialize.apply_outcome_out(
            ApplyOutcome(status="applied", zone=Zone.YELLOW,
                         zone_basis=ZoneBasis.CEILING, proposal_id=1)
        )
        assert out["zone_basis"] == ZoneBasis.CEILING


# ============================================================================ #
# 3. Unclassified means review-required — the safety default, in ONE place
# ============================================================================ #

class TestUnclassifiedMeansReviewRequired:
    """An unclassified change is never autonomous.

    `UNCLASSIFIED_ZONE` is the single declaration; every entry point that can
    see an unclassified change reads it from there. These assertions pin the
    constant AND the paths, so a change to the default has to be deliberate.
    """

    def test_the_default_is_review_required(self):
        assert UNCLASSIFIED_ZONE == Zone.YELLOW

    def test_a_fresh_artifact_is_unclassified_not_green(self):
        artifact = ProposalArtifact(proposal_id=1, diff="", rationale="", confidence=1.0)
        assert artifact.impact == UNCLASSIFIED_ZONE

    def test_a_legacy_row_with_no_impact_reconstructs_unclassified(self):
        artifact = ProposalArtifact.from_row(_row(1, impact=None))
        assert artifact.impact == UNCLASSIFIED_ZONE

    def test_an_unknown_zone_resolves_to_the_default(self):
        assert effective_zone(Zone.GREEN, "banana") == UNCLASSIFIED_ZONE
        assert effective_zone(Zone.GREEN, None) == UNCLASSIFIED_ZONE

    def test_the_gate_queues_an_unclassified_change_on_a_green_module(self):
        """Not proceed — even with a green ceiling and no approval."""
        d = gate_apply(ceiling=Zone.GREEN, impact=None, approved=False)
        assert d.status == QUEUED
        assert d.zone == UNCLASSIFIED_ZONE


# ============================================================================ #
# 4. Cold reconstruction — the rest of ProposalArtifact.from_row
# ============================================================================ #

class TestProposalArtifactFromRow:
    def test_impact_preserved(self):
        assert ProposalArtifact.from_row(_row(1, impact=Zone.RED)).impact == Zone.RED

    def test_impact_reasons_preserved(self):
        reasons = ["body-only, backward-compatible, high-confidence change"]
        assert ProposalArtifact.from_row(_row(1, impact_reasons=reasons)).impact_reasons == reasons

    def test_null_impact_reasons_becomes_empty_list(self):
        art = ProposalArtifact.from_row(_row(1, impact_reasons=None))
        assert art.impact_reasons == []

    def test_non_list_impact_reasons_becomes_empty_list(self):
        """JSONB can hand back anything; degrade rather than raise."""
        assert ProposalArtifact.from_row(_row(1, impact_reasons="not a list")).impact_reasons == []

    def test_impact_verdict_preserved(self):
        """#166: the COLD path must carry the verdict tag too, or a restart
        turns an unassessable block into a "red ceiling" one."""
        art = ProposalArtifact.from_row(
            _row(1, impact=Zone.RED, impact_verdict=ImpactVerdict.UNASSESSABLE)
        )
        assert art.impact_verdict == ImpactVerdict.UNASSESSABLE

    def test_missing_impact_verdict_stays_none(self):
        """A pre-migration-013 row has no tag; None means "not unassessable"."""
        row = _row(1)
        del row["impact_verdict"]
        assert ProposalArtifact.from_row(row).impact_verdict is None

    def test_null_confidence_becomes_zero(self):
        assert ProposalArtifact.from_row(_row(1, confidence=None)).confidence == 0.0

    def test_confidence_is_a_float(self):
        art = ProposalArtifact.from_row(_row(1, confidence="0.72"))
        assert art.confidence == pytest.approx(0.72)

    def test_null_new_content_becomes_empty_string(self):
        assert ProposalArtifact.from_row(_row(1, new_content=None)).new_content == ""

    def test_base_version_preserved(self):
        assert ProposalArtifact.from_row(_row(1, base_version="v-old-42")).base_version == "v-old-42"
