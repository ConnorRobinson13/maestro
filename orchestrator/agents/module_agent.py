"""ModuleAgent — the per-Module operator agent (DESIGN.md §2, §3).

One agent per Module (strict 1:1). Generalized from Bach ("the one repair
agent") into the class *every* Module instantiates. It is engine-blind: it
talks to its runnable only through an injected `EngineAdapter`, never to a
specific engine. It is compute-blind: every LLM call goes through an injected
`ComputeProvider`. It is storage-blind: persistence goes through an injected db
module. All three are dependency-injected so the agent is unit-testable without
a live Postgres / Ollama / Windmill.

The five verbs (DESIGN.md §3, priority order):
    1. watch     — accept a FailureEvent (push webhook OR poll — agent can't tell)
    2. diagnose  — read-only root-cause (history + source + memory + LLM)
    3. converse  — natural-language entry point (may invoke the runnable)
    4. propose   — draft a fix: diff + rationale + confidence (Green/safe)
    5. apply     — governance-gated write; snapshot FIRST, then write_source;
                   one-action rollback

Governance (DESIGN.md §5): verbs 1-4 are Green (read-only or draft-only).
Apply is gated by the Module's `apply_zone` — yellow = propose-then-wait,
red = blocked. No silent autonomous writes; the gate is enforced HERE and in
the host, never bypassed.

Memory (DESIGN.md §8) is per-Module namespaced. Every memory call is scoped by
this agent's `module_id`; the agent has no surface that could read another
Module's memory.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import pathlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import (  # noqa: E402
    ApplyResult,
    Capability,
    EngineAdapter,
    EngineConflict,
    FailureEvent,
    NotSupported,
    Proposal,
    Runnable,
    RunnableNotFound,
    Source,
)
from orchestrator.agents.compute import ComputeProvider, Tier  # noqa: E402
from orchestrator.agents.gate import BLOCKED, GateDecision, gate_apply  # noqa: E402
from orchestrator.agents.impact import (  # noqa: E402
    UNCLASSIFIED_ZONE,
    Zone,
    ZoneBasis,
    classify_impact,
    effective_zone,
)
from orchestrator.agents.prompts import (  # noqa: E402
    converse_prompt,
    diagnose_prompt,
    draft_fix_prompt,
)

log = logging.getLogger(__name__)


# The governance vocabulary (`Zone`), the single zone formula
# (`effective_zone`) and the deterministic per-change classifier live in
# `orchestrator.agents.impact`; the gate decision that zone drives lives in
# `orchestrator.agents.gate`; prompt rendering and the nonce-fencing rules
# (ADR-0001) live in `orchestrator.agents.prompts` — all imported above. Each
# is exercisable without an agent, adapter, db or compute; this module is a
# caller of them, not their home. The verbs below RENDER a prompt, then SEND it:
# the two steps never fuse back together, so the injection defence stays
# assertable without running a verb.


# --------------------------------------------------------------------------- #
# Read-failure vocabulary (the operator-facing half of the seam's read contract)
# --------------------------------------------------------------------------- #
# The adapter seam declares what a source read can fail AS; these are the names
# that classification is recorded under. The distinction is not about safety —
# nothing is written on either path and the outcome is `failed` in both cases —
# it is about the operator's next action: a runnable that is GONE is permanent
# and means re-onboard or archive the Module, while an engine error is transient
# and means try again.
READ_FAILURE_MISSING = "runnable_not_found"
READ_FAILURE_ENGINE = "engine_error"

# The proposal status a committed Apply stamps — and therefore the only status
# a Rollback can be attempted from. Declared once, here where the Apply that
# writes it lives, and read by `core.proposals` for its rollback guard, so the two
# ends of one rule cannot drift into disagreeing about the word.
APPLIED_STATUS = "applied"

# The statuses a proposal is still undecided in: `pending`, and `approved`, which
# is a decision whose Apply has not reported back yet.
OPEN_STATUSES: frozenset[str] = frozenset({"pending", "approved"})


@dataclass(frozen=True)
class _ReadFailure:
    """One failed source read, named three ways for its three audiences.

    `kind` is the machine discriminator persisted in the event payload (one of
    the two constants above); `summary` is the one-line event text the timeline
    renders; `reason` is what the cockpit shows on the outcome. All three are
    written here so the classification cannot drift between them.
    """

    kind: str
    summary: str
    reason: str


class ApplyBlocked(Exception):
    """Raised when Apply is invoked but governance forbids it.

    Carries the reason so the host can surface "blocked: red zone" vs
    "blocked: this engine is Propose-only" distinctly.
    """

    def __init__(self, reason: str, zone: str | None = None):
        self.reason = reason
        self.zone = zone
        super().__init__(reason)


# --------------------------------------------------------------------------- #
# Verb result shapes (engine-neutral; the host renders these)
# --------------------------------------------------------------------------- #
@dataclass
class Diagnosis:
    """Read-only root-cause output of the Diagnose verb."""

    root_cause: str
    summary: str
    suggested_fix: str = ""          # natural-language fix sketch (not a diff yet)
    confidence: float = 0.0
    recalled: list[dict] = field(default_factory=list)  # prior memory hits used
    event_id: int | None = None      # the failure event row this diagnosed


@dataclass
class ProposalArtifact:
    """The standard Proposal artifact (DESIGN.md §6): diff + rationale + conf.

    Wraps the persisted `proposals` row id so the host can route an approval
    back to `apply(proposal_id=...)`.
    """

    proposal_id: int
    diff: str
    rationale: str
    confidence: float
    base_version: str | None = None  # source.version this diff was built against
    new_content: str = ""            # full proposed source (what write_source gets)
    # Per-change impact zone from the deterministic heuristic over the drafted
    # diff. Defaults to the review-required zone: an unclassified change is
    # never treated as green. The Apply gate takes the STRICTER of (Module
    # ceiling, this impact).
    impact: str = UNCLASSIFIED_ZONE
    impact_reasons: list[str] = field(default_factory=list)  # human-readable "why"
    # Which KIND of verdict `impact` is — `ImpactVerdict.ASSESSED` (the
    # classifier looked) or `.UNASSESSABLE` (it could not, #166). None for an
    # artifact nobody classified and for pre-migration-013 rows; `is_unassessable`
    # treats an unknown tag as "not unassessable", so a red stays a plain red.
    impact_verdict: str | None = None

    @classmethod
    def from_row(cls, row: dict) -> ProposalArtifact:
        """Rebuild the artifact from a persisted `proposals` row.

        The COLD path: Propose happened earlier, possibly before a restart, so
        the payload Apply needs is reconstructed from the columns Propose
        persisted (`new_content` + `base_version`, migration 005) rather than
        from an in-memory artifact. Both paths hand `apply()` the same shape,
        so a restart changes nothing about what the gate sees.

        `impact` + `impact_reasons` (migration 007) and `impact_verdict`
        (migration 013) come back too, so the gate computes the SAME effective
        zone — and words a red block the same way — after a restart as it would
        have at Propose time. A legacy/unclassified row (NULL impact) falls back
        to `UNCLASSIFIED_ZONE` — the same safety default the field above
        carries. `impact_reasons` is JSONB: anything that is not a list degrades
        to [].
        """
        reasons = row.get("impact_reasons")
        if not isinstance(reasons, list):
            reasons = []

        return cls(
            proposal_id=row["id"],
            diff=row.get("diff") or "",
            rationale=row.get("rationale") or "",
            confidence=float(row["confidence"]) if row.get("confidence") is not None else 0.0,
            base_version=row.get("base_version"),
            new_content=row.get("new_content") or "",
            impact=row.get("impact") or UNCLASSIFIED_ZONE,
            impact_reasons=reasons,
            impact_verdict=row.get("impact_verdict"),
        )


@dataclass
class ApplyOutcome:
    """What one run of a write verb — Apply or Rollback — ended as.

    status values:
      applied  — the engine write succeeded; new_version set. An Apply also
                 sets snapshot_id (the pre-apply snapshot it took).
      queued   — yellow zone, no approval yet; nothing written. Apply only:
                 a rollback needs no approval (see `rollback`).
      blocked  — governance (red) or engine (no WRITE_SOURCE) forbids it;
                 nothing written.
      conflict — the source moved out from under the write and the engine
                 refused it (`EngineConflict` from the adapter), or — on
                 rollback — the drift check found the runnable changed after
                 our Apply. Nothing was overwritten either way. On apply,
                 snapshot_id is set (we snapshotted before the rejected write).
      failed   — the read or the write itself errored (engine unavailable,
                 timeout, runnable gone). On apply the proposal is marked
                 failed rather than left dangling as pending.
      no_op    — ROLLBACK ONLY: the live source already matched the snapshot,
                 so there was nothing to revert and nothing was written. The
                 proposal keeps its `applied` status; the host deliberately
                 does not broadcast a revert that never happened.

    `zone` and `zone_basis` travel together, and the second is what makes the
    first readable: an Apply's zone is the EFFECTIVE zone (ceiling ∧ impact)
    while a Rollback's is the Module CEILING alone. See `impact.ZoneBasis` for
    why the two verbs differ.
    """

    status: str                      # applied | queued | blocked | conflict | failed | no_op
    zone: str
    # Defaults to the Apply reading, which is what every gate verdict and every
    # apply branch reports; rollback states its own basis explicitly.
    zone_basis: str = ZoneBasis.EFFECTIVE
    proposal_id: int | None = None
    snapshot_id: int | None = None
    new_version: str | None = None
    reason: str = ""


# --------------------------------------------------------------------------- #
# The two write verbs, and what genuinely differs between them
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _WriteVerb:
    """One engine-writing verb's recording vocabulary.

    Apply and Rollback have the same shape — gate, re-read the live source,
    write, record what happened — so both route every non-success branch
    through ONE recorder (`_record_outcome`). What actually differs between
    them is declared here, in four fields, rather than being implied by two
    long methods a reader has to diff line by line to compare:

      * `name` — the word in the log line and the event summary.
      * `payload_key` — the event-payload key the proposal id is filed under.
        A rollback files it as `rollback_of`, which is what makes a rollback
        distinguishable from an apply in the timeline and in the cockpit.
      * `stamps_status` — whether a non-success outcome also stamps the
        proposal row. An Apply that ends short of `applied` is OVER, so that
        status is the proposal's final state and is written down. A Rollback
        that fails or conflicts is NOT over: the proposal stays `applied` on
        purpose, because that is the only status a retry is permitted from —
        including the `force=True` retry a drift conflict exists to prompt.
        Stamping there would lock the operator out of their own recovery.
      * `zone_basis` — which zone its outcomes carry (`impact.ZoneBasis`).
    """

    name: str
    payload_key: str
    stamps_status: bool
    zone_basis: str


_APPLY = _WriteVerb(
    name="apply", payload_key="proposal_id",
    stamps_status=True, zone_basis=ZoneBasis.EFFECTIVE,
)
_ROLLBACK = _WriteVerb(
    name="rollback", payload_key="rollback_of",
    stamps_status=False, zone_basis=ZoneBasis.CEILING,
)

# What a caller passes the recorder when its writes belong to no unit of work.
# `session` is a REQUIRED argument there rather than one defaulting to None:
# Apply's whole record is one `transaction()` (U-132), and a default would let
# a future branch fall out of that group by saying nothing. Rollback's writes
# stand alone, as they always have, and it has to say so.
_NO_UNIT_OF_WORK = None


# --------------------------------------------------------------------------- #
# The agent
# --------------------------------------------------------------------------- #
class ModuleAgent:
    """The operator agent for one Module.

    Constructor is pure dependency injection — no global state, no direct engine
    or model imports executed at call time. The host builds one of these per
    Module row and keeps it for the Module's lifetime.
    """

    def __init__(
        self,
        *,
        module: dict,
        adapter: EngineAdapter,
        compute: ComputeProvider,
        db: Any,
        embed: Callable[[str, str], list[float]] | None = None,
        persona: str | None = None,
    ):
        """
        module:  the `maestro.modules` row (dict). Source of identity, apply_zone,
                 runnable_ref (OPAQUE — passed to the adapter, never parsed).
        adapter: an EngineAdapter instance (NEVER WindmillAdapter-typed here).
        compute: a ComputeProvider (per-Module LLM seam).
        db:      maestro.db module (or any object exposing its helpers). Injected
                 so tests pass a fake. All memory calls go through it scoped by id.
        embed:   embedding fn `(text, mode) -> vector` for memory. Defaults to
                 memory.ollama.embed. Injected so tests can stub it.
        persona: system-prompt persona for the composer. Defaults from name.
        """
        self.module = module
        self.module_id = module["id"]
        self.name = module["composer_name"]
        self.runnable_ref = module["runnable_ref"]      # OPAQUE
        self.engine_adapter_name = module["engine_adapter"]
        self.apply_zone = (module.get("apply_zone") or Zone.YELLOW)

        self.adapter = adapter
        self.compute = compute
        self.db = db
        self._embed = embed or _default_embed
        self.persona = persona or (
            f"You are {self.name}, the operator agent for the Maestro Module "
            f"'{module['name']}'. You watch one runnable, diagnose its failures, "
            f"and propose precise, minimal fixes. You are careful and you never "
            f"guess when you can read the source and history."
        )

        self._caps = adapter.capabilities()

    # ----- handle to this Module's runnable (engine-neutral) --------------- #
    @property
    def runnable(self) -> Runnable:
        """Build the engine-neutral Runnable handle from the opaque ref.

        `ref` is passed straight through to the adapter; the kind hint comes
        from engine_meta if the host stored one, else defaults to script.
        """
        kind = (self.module.get("agent_state") or {}).get("runnable_kind", "script")
        return Runnable(ref=self.runnable_ref, kind=kind, name=self.module["name"])

    # ----- per-verb compute tier (U-19) ------------------------------------ #
    # The verb's default follows §4.2 (expensive-if-wrong -> STRONG, hot path
    # -> CHEAP); `compute_config.tiers` lets the operator override per Module,
    # e.g. force converse onto the strong model for a high-stakes runnable.
    _TIER_DEFAULTS = {
        "diagnose": Tier.STRONG,
        "converse": Tier.CHEAP,
        "propose": Tier.STRONG,
    }

    def _tier(self, verb: str) -> str:
        overrides = (self.module.get("compute_config") or {}).get("tiers") or {}
        v = overrides.get(verb)
        if v in (Tier.CHEAP, Tier.STRONG):
            return v
        # Unknown/absent override -> the verb's §4.2 default (never guess).
        return self._TIER_DEFAULTS[verb]

    # ----- global operator context (U-20b) --------------------------------- #
    def _global_context(self) -> str:
        """The operator-authored fleet-wide seed, read fresh per LLM call so a
        settings edit reaches the very next verb. Best-effort: a db fault (or a
        stub db without the helper) must never sink a verb — the agent just
        proceeds without the seed. Distinct from per-Module LEARNED memory:
        this is authored, shared, and never written by agents.

        Returned unclamped: the length cap belongs to the renderer, which is the
        last gate before the model. A second copy here would be a second place to
        keep the limit in sync."""
        try:
            content = self.db.get_global_context()
        except Exception as exc:  # noqa: BLE001 — enhancement, not critical path
            log.warning(
                "[%s] global context unavailable: %s", self.name, type(exc).__name__
            )
            return ""
        return content or ""

    # ----- per-call LLM cost/usage recording (U-24) ------------------------ #
    def _record_llm_event(self, result: Any, verb: str, tier: str) -> None:
        """Record an LLM call that has no natural timeline event of its own.

        Diagnose/Converse ride their cost on the diagnosis/conversation event
        they already append (payload['llm']); Propose persists a proposal, not
        an event, so its `complete()` is recorded here as a dedicated 'health'
        telemetry event carrying payload['llm']. 'health' is reused (not a new
        enum value) as the observability kind. The invariant is one llm-bearing
        event per `complete()`, so a SUM over payload->'llm' never double-counts.
        Best-effort: a db fault must never sink the verb."""
        try:
            self.db.append_event(
                module_id=self.module_id,
                kind="health",
                payload={"llm": _llm_meta(result, verb, tier), "llm_call": True},
                summary=f"{verb} llm call · ${float(result.cost_usd or 0.0):.4f}",
            )
        except Exception as exc:  # noqa: BLE001 — telemetry must never crash a verb
            log.warning("[%s] llm cost recording failed: %s", self.name, type(exc).__name__)

    # ===================================================================== #
    # VERB 1 — WATCH  (Green)
    # ===================================================================== #
    async def watch(self, event: FailureEvent) -> dict:
        """Accept a failure for this Module's runnable and kick off the loop.

        The agent is INDIFFERENT to delivery path: the host hands it a normalized
        `FailureEvent` whether it arrived via the push webhook (`POST
        /module/failure`) or the poll backstop (`adapter.poll_failures()`). This
        method never knows which. (DESIGN.md §4.1.)

        Watch is Green: it only records the event and triggers read-only
        Diagnose. It does NOT auto-apply — Apply stays gated downstream.
        """
        ev = self.db.append_event(
            module_id=self.module_id,
            kind="failure",
            payload={
                "runnable_ref": event.runnable_ref,
                "job_id": event.job_id,
                "error": event.error,
                "occurred_at": event.occurred_at,
                "engine_meta": event.engine_meta,
            },
            summary=(event.error or "failure")[:300],
        )
        log.info("[%s] watch: failure on %s job=%s", self.name, event.runnable_ref, event.job_id)
        return {"verb": "watch", "zone": Zone.GREEN, "event_id": ev["id"], "module_id": self.module_id}

    # ===================================================================== #
    # VERB 2 — DIAGNOSE  (Green, read-only)
    # ===================================================================== #
    async def diagnose(self, event: FailureEvent, *, event_id: int | None = None) -> Diagnosis:
        """Root-cause a failure. Read-only: history + source + per-Module memory
        recall + LLM reasoning. Never writes the runnable.

        Uses the STRONG compute tier (a wrong diagnosis is expensive, §4.2).
        """
        history = await self._safe_history(limit=10, failures_only=True)
        source = await self._safe_source()
        recalled = await asyncio.to_thread(self._recall, event.error)  # prior failures + fixes

        prompt = diagnose_prompt(
            runnable_ref=self.runnable_ref,
            error=event.error,
            history=history,
            source_content=source.content if source else None,
            recalled=recalled,
            global_context=self._global_context(),
        )
        diag_tier = self._tier("diagnose")
        result = await asyncio.to_thread(
            self.compute.complete,
            system=self.persona,
            user=prompt.text,
            tier=diag_tier,
            max_tokens=900,
            json_mode=True,
        )
        parsed = _parse_json(result.text)
        diag = Diagnosis(
            root_cause=parsed.get("root_cause", "")[:2000],
            summary=parsed.get("summary", "")[:500] or "diagnosis produced",
            suggested_fix=parsed.get("fix", "")[:4000],
            confidence=_clamp01(parsed.get("confidence", 0.0)),
            recalled=recalled,
            event_id=event_id,
        )

        # Record the diagnosis to the timeline and remember it for next time.
        # The LLM call's cost/usage rides this event under payload['llm'] (U-24)
        # so a single SQL SUM over payload->'llm' aggregates spend per Module.
        self.db.append_event(
            module_id=self.module_id,
            kind="diagnosis",
            payload={
                "root_cause": diag.root_cause,
                "confidence": diag.confidence,
                "llm": _llm_meta(result, "diagnose", diag_tier),
            },
            summary=diag.summary,
        )
        await asyncio.to_thread(
            self._remember,
            kind="episode",
            content=(
                f"FAILURE: {event.error}\n"
                f"ROOT CAUSE: {diag.root_cause}\n"
                f"FIX SKETCH: {diag.suggested_fix}"
            ),
        )
        log.info("[%s] diagnose: conf=%.2f %s", self.name, diag.confidence, diag.summary)
        return diag

    # ===================================================================== #
    # VERB 3 — CONVERSE  (Green; may invoke)
    # ===================================================================== #
    async def converse(
        self, message: str, *, allow_invoke: bool = False
    ) -> dict:
        """Natural-language entry point to the Module.

        Read-only by default. `allow_invoke=True` lets the agent run the runnable
        (Converse's INVOKE capability) — still Green because invoking is a normal
        operation of the Module, not a source change. Source changes always go
        through Propose/Apply, never here.

        Uses the CHEAP tier (hot path, §4.2).
        """
        history = await self._safe_history(limit=5)
        recalled = await asyncio.to_thread(self._recall, message)
        prompt = converse_prompt(
            runnable_ref=self.runnable_ref,
            message=message,
            history=history,
            recalled=recalled,
            global_context=self._global_context(),
        )
        conv_tier = self._tier("converse")
        result = await asyncio.to_thread(
            self.compute.complete,
            system=self.persona,
            user=prompt.text,
            tier=conv_tier,
            max_tokens=600,
        )

        invoked: dict | None = None
        if allow_invoke and self._has(Capability.INVOKE):
            # The host decides whether a message warrants an invoke and passes
            # allow_invoke; we expose the capability but keep it opt-in.
            pass  # actual invoke is triggered via invoke() below, kept explicit

        self.db.append_event(
            module_id=self.module_id,
            kind="conversation",
            payload={
                "message": message,
                "reply": result.text[:4000],
                "llm": _llm_meta(result, "converse", conv_tier),
            },
            summary=message[:200],
        )
        return {
            "verb": "converse",
            "zone": Zone.GREEN,
            "reply": result.text,
            "invoked": invoked,
        }

    async def invoke(self, args: dict | None = None) -> dict:
        """Run this Module's runnable (Converse's INVOKE). Green — running a
        runnable is a normal op, not a source change. Degrades if unsupported."""
        if not self._has(Capability.INVOKE):
            return {"verb": "invoke", "zone": Zone.GREEN, "supported": False,
                    "reason": f"{self.engine_adapter_name} has no INVOKE capability"}
        rec = await self.adapter.invoke(self.runnable, args or {})
        self.db.append_event(
            module_id=self.module_id,
            kind="conversation",
            payload={"invoked": True, "success": rec.success, "run_id": rec.id},
            summary=f"invoked {self.runnable_ref}",
        )
        return {"verb": "invoke", "zone": Zone.GREEN, "supported": True,
                "success": rec.success, "run_id": rec.id, "error": rec.error}

    # ===================================================================== #
    # VERB 4 — PROPOSE  (Green; drafting a change is safe)
    # ===================================================================== #
    async def propose(
        self, diagnosis: Diagnosis, *, event_id: int | None = None
    ) -> ProposalArtifact:
        """Draft a fix as the standard artifact: diff + rationale + confidence.

        Drafting is GREEN (DESIGN.md §5) — it persists a proposal but writes
        NOTHING to the engine. The diff is computed against the *current* source
        (read fresh) and the source `version` is captured as `base_version` so
        the eventual Apply has a stale-apply guard.

        If the engine has no READ_SOURCE we cannot diff — the proposal degrades
        to a rationale-only artifact (still useful for a human).
        """
        source = await self._safe_source()
        base_version = source.version if source else None
        current = source.content if source else ""

        new_content = await self._draft_fixed_source(diagnosis, source)
        diff = _unified_diff(current, new_content, self.runnable_ref) if source else ""
        rationale = (
            f"{diagnosis.summary}\n\nRoot cause: {diagnosis.root_cause}\n\n"
            f"Fix: {diagnosis.suggested_fix}"
        ).strip()
        # U-20: cite the memory rows that informed this diagnosis. The [memory
        # #id]s match rows in GET /modules/{id}/memory (the cockpit memory
        # panel), whose recall stats the recall itself already bumped — so the
        # operator can audit exactly WHICH remembered failure/fix shaped this
        # proposal. Content is truncated: the rationale is a citation, not a
        # second copy of the memory.
        if diagnosis.recalled:
            cites = "\n".join(
                f"- [memory #{h.get('id')}] ({h.get('kind', '?')}) "
                + " ".join(str(h.get("content", ""))[:200].split())
                for h in diagnosis.recalled[:3]
            )
            rationale += f"\n\nSeen before — prior memory that informed this diagnosis:\n{cites}"

        # Classify the per-change impact (deterministic heuristic over the
        # drafted diff). This zone is the per-change floor the Apply gate takes
        # the STRICTER of against the Module ceiling — it can only pull autonomy
        # DOWN. Persisted so the COLD approval round-trip recomputes the same
        # effective zone after a restart without re-drafting.
        impact, impact_reasons, impact_verdict = classify_impact(
            diff=diff,
            base_content=source.content if source else None,
            confidence=diagnosis.confidence,
        )

        row = self.db.insert_proposal(
            module_id=self.module_id,
            diff=diff or "(no diff — engine is read-source-less; see rationale)",
            rationale=rationale,
            confidence=diagnosis.confidence,
            event_id=event_id,
            # Persist the Apply payload so the COLD approval round-trip (human
            # approves later, separate request) can reconstruct the artifact.
            new_content=new_content,
            base_version=base_version,
            impact=impact,
            impact_reasons=impact_reasons,
            impact_verdict=impact_verdict,
        )
        log.info(
            "[%s] propose: proposal=%s conf=%.2f impact=%s",
            self.name, row["id"], diagnosis.confidence, impact,
        )
        return ProposalArtifact(
            proposal_id=row["id"],
            diff=diff,
            rationale=rationale,
            confidence=diagnosis.confidence,
            base_version=base_version,
            new_content=new_content,
            impact=impact,
            impact_reasons=impact_reasons,
            impact_verdict=impact_verdict,
        )

    # ===================================================================== #
    # VERB 5 — APPLY  (governance-gated; snapshot FIRST)
    # ===================================================================== #
    async def apply(self, artifact: ProposalArtifact, *, approved: bool = False) -> ApplyOutcome:
        """Apply a proposed change. THE GATE (DESIGN.md §5):

        - RED zone        -> blocked entirely, never writes.
        - YELLOW zone     -> requires explicit human approval (`approved=True`);
                             without it, returns status=queued and writes NOTHING.
        - GREEN zone      -> may auto-apply (only Modules promoted to green; the
                             schema default is yellow, so this is opt-in trust).
        - No WRITE_SOURCE -> degrades cleanly: Propose-only Module, never crashes.

        The verdict itself is `self._gate(...)` (capability + `gate.gate_apply`);
        what this method adds is that a BLOCKED verdict is *recorded* here —
        status + apply event — because a block reached through this method is
        the end of that proposal's life, and the caller must not have to infer
        it. A QUEUED verdict records nothing: the proposal is still open,
        waiting for the approval that turns it into a real Apply.

        Order is non-negotiable: SNAPSHOT the current source FIRST (INSERT into
        `snapshots`), THEN `write_source`.

        Atomicity (U-132): everything this Apply records — the snapshot, the
        apply event, and the proposal's terminal status (+ `applied_version`) —
        is written inside ONE `transaction()`. Either all of it commits or none
        of it does; there is no half-written record for a later read to
        reconcile. The trade that buys is spelled out at the `transaction()`
        below: the snapshot is issued before the engine write but not DURABLE
        until the scope commits, so a crash in that gap now records nothing
        rather than a partial record.

        Optimistic concurrency (DESIGN.md §6): the diff/`new_content` in the
        artifact was drafted against the PROPOSE-TIME source, captured as
        `artifact.base_version`. THAT propose-time version — not the freshly
        re-read live version — is the concurrency anchor passed to the adapter,
        which maps it onto whatever its engine uses. If the runnable changed
        between Propose and Apply, the adapter raises `EngineConflict` and we
        return a clean
        `conflict` outcome instead of silently overwriting the newer revision
        with a patch built against stale source (the lost-update hole).

        The snapshot still reflects the LIVE source (what is actually being
        overwritten) so rollback restores reality — but the live version is NOT
        used as the concurrency token.

        Governance (DESIGN.md §5): the gate operates on the EFFECTIVE zone =
        stricter of (Module ceiling `self.apply_zone`, per-change `impact`). A
        green-ceiling Module whose change tripped a safety rail (red/yellow
        impact) is correctly blocked/queued here, never auto-applied. The
        per-change assessment can only pull autonomy DOWN, never up.
        """
        # --- THE GATE: capability + governance zone ------------------------ #
        decision = self._gate(artifact, approved=approved)
        zone = decision.zone
        if not decision.proceed:
            if decision.terminal:
                # Blocked. Terminal, so it is RECORDED here rather than left
                # for a caller to notice and compensate for.
                with self.db.transaction() as s:
                    return self._record_outcome(
                        verb=_APPLY,
                        session=s,
                        status=BLOCKED,
                        zone=zone,
                        proposal_id=artifact.proposal_id,
                        summary=f"apply blocked: {decision.reason}",
                        reason=decision.reason,
                    )
            # Queued (propose-then-wait). Nothing written — the proposal stays
            # open for the approval round-trip.
            return self._gate_outcome(decision, artifact.proposal_id)
        # green, or yellow+approved -> proceed.

        # --- re-read the live source (the snapshot's content) -------------- #
        # Re-read the CURRENT source so the snapshot reflects exactly what is
        # about to be overwritten (rollback target). The live version is used
        # ONLY for the snapshot, NOT as the concurrency anchor.
        #
        # Engine read errors (e.g. the runnable was deleted, or the engine is
        # unreachable) must surface as a clean `failed` outcome, NOT an
        # unhandled adapter exception that the host turns into a 500 (which,
        # sans CORS header, reads in the browser as an opaque "NetworkError").
        # Nothing has been written yet, so there is no snapshot to carry.
        #
        # Both cases fail identically as far as safety goes; they differ for the
        # OPERATOR — `_record_read_failure` is where that distinction is made,
        # once, for both verbs.
        try:
            live = await self.adapter.get_source(self.runnable)
        except Exception as exc:  # noqa: BLE001 — read-path guard: flaky engine must not crash the host
            with self.db.transaction() as s:
                return self._record_read_failure(
                    exc, verb=_APPLY, zone=zone,
                    proposal_id=artifact.proposal_id, session=s,
                )

        # --- the record of this Apply is ONE unit of work ------------------ #
        # Everything an Apply durably records — the pre-apply snapshot, the
        # apply event, and the proposal's terminal status (+ applied_version on
        # success) — is written inside a single `transaction()` (U-132). The
        # engine write sits INSIDE that scope deliberately:
        #
        #   * the snapshot INSERT is issued before `write_source`, so a database
        #     that rejects the snapshot aborts the Apply before the irreversible
        #     engine write happens at all (DESIGN.md §6's snapshot-first
        #     ordering);
        #   * every branch below returns from inside the scope, so its writes
        #     commit together — there is no state where the event landed but
        #     the stamp did not, which is what the old cross-connection path
        #     needed a compensating read to recover from;
        #   * anything unexpected (a dead process, a DB fault) rolls the whole
        #     group back: the Apply is either fully recorded or not recorded at
        #     all, never half.
        #
        # KNOWN TRADE, deliberate and recorded in STATUS.md: the engine write is
        # outside any transaction's reach — no database can roll Windmill back —
        # and the snapshot is now only ISSUED, not durable, when that write
        # fires. So a crash between `write_source` returning and this scope
        # committing leaves the runnable changed with NOTHING recorded, not even
        # a snapshot. That is strictly a cleaner state than the half-written
        # record it replaces (which rollback refused anyway, and which needed a
        # compensating read to make sense of), but it is not a closed window:
        # recovery there is Windmill's own version history, by hand.
        #
        # Holding the transaction open across the engine round-trip keeps one
        # pooled connection idle-in-transaction for the duration. The pool opens
        # rather than blocks (maestro/db/pool.py), so this cannot starve other
        # callers; a hung engine costs one connection per in-flight Apply, and
        # Apply is human-gated and rare.
        with self.db.transaction() as s:
            # --- snapshot FIRST (reversibility, DESIGN.md §6) -------------- #
            snap = self.db.snapshot_before_apply(
                module_id=self.module_id,
                proposal_id=artifact.proposal_id,
                source=live.content,
                engine_adapter=self.engine_adapter_name,
                runnable_ref=self.runnable_ref,
                # Full-fidelity snapshot (migration 008): language, schema, and
                # the live version id are stored so a later rollback can restore
                # the runnable completely and anchor the rollback write to the
                # correct engine revision without re-reading the source.
                language=live.language or None,
                schema=live.schema or None,
                version=live.version or None,
                session=s,
            )

            # --- write_source with the PROPOSE-TIME stale-apply guard ------ #
            # base_version is the propose-time source hash the diff was built
            # against — the optimistic-concurrency token. If the live source
            # moved past it, the adapter raises EngineConflict and we DON'T
            # overwrite (no lost update).
            proposal = Proposal(
                runnable_ref=self.runnable_ref,
                content=artifact.new_content,
                base_version=artifact.base_version,
                summary="maestro apply",
                language=live.language,
                deployment_message=f"Maestro apply (proposal {artifact.proposal_id})",
            )
            try:
                res: ApplyResult = await self.adapter.write_source(proposal)
            except NotSupported:
                # Engine refused the write at runtime -> Propose-only / blocked.
                return self._record_outcome(
                    verb=_APPLY,
                    session=s,
                    status=BLOCKED,
                    zone=zone,
                    proposal_id=artifact.proposal_id,
                    snapshot_id=snap["id"],
                    summary=f"apply blocked: {self.engine_adapter_name} refused write_source",
                    reason=f"{self.engine_adapter_name} refused write_source",
                )
            except EngineConflict:
                # Stale-anchor conflict: the source changed since Propose and the
                # engine refused the write. Do NOT retry, do NOT overwrite —
                # surface a clean conflict so the host can re-diagnose against
                # fresh source (DESIGN.md §6). The adapter raised this, so the
                # branch holds for any engine, not just ones that speak HTTP.
                return self._record_outcome(
                    verb=_APPLY,
                    session=s,
                    status="conflict",
                    zone=zone,
                    proposal_id=artifact.proposal_id,
                    snapshot_id=snap["id"],
                    summary="apply conflict: source changed since proposal — re-diagnose",
                    reason="source changed since proposal (stale anchor) — re-diagnose",
                    payload={"base_version": artifact.base_version,
                             # What the stale anchor lost the race to, from the
                             # live re-read above — not from the exception, since
                             # most engines refuse a write without naming their head.
                             "live_version": live.version},
                )
            except Exception as exc:  # noqa: BLE001 — write-path guard: no orphaned snapshot, no uncaught exc to the host
                # Mirrors the _safe_history/_safe_source degradation pattern: a
                # flaky engine must not leave the proposal dangling `pending` or
                # crash the host. The snapshot written above commits with this
                # failure record, so a write that landed despite the error is
                # still reversible.
                #
                # §4.3: never log a token. Adapter exception messages may embed
                # credentials/URLs, so log the type only, never str(exc).
                log.warning("[%s] apply: write_source raised %s", self.name, type(exc).__name__)
                return self._record_outcome(
                    verb=_APPLY,
                    session=s,
                    status="failed",
                    zone=zone,
                    proposal_id=artifact.proposal_id,
                    snapshot_id=snap["id"],
                    summary="apply failed: write_source raised",
                    reason=f"write_source failed: {type(exc).__name__}",
                )

            self.db.append_event(
                module_id=self.module_id,
                kind="apply",
                payload={"proposal_id": artifact.proposal_id, "new_version": res.new_version,
                         "snapshot_id": snap["id"]},
                summary=f"applied proposal {artifact.proposal_id}",
                session=s,
            )
            # Persist the produced version (migration 009) — the concurrency
            # anchor rollback reads to detect post-apply drift.
            self.db.update_proposal_status(
                artifact.proposal_id, APPLIED_STATUS, applied_version=res.new_version, session=s
            )

        # Memory is deliberately OUTSIDE the unit of work: it embeds (a network
        # call to the model host) and it is advisory, so it must neither hold
        # the transaction open nor be able to fail the Apply record.
        await asyncio.to_thread(
            self._remember,
            kind="decision",
            content=f"APPLIED fix (proposal {artifact.proposal_id}) — {artifact.rationale[:300]}",
        )
        log.info("[%s] apply: proposal=%s -> version=%s", self.name, artifact.proposal_id, res.new_version)
        return ApplyOutcome(
            status=APPLIED_STATUS, zone=zone, proposal_id=artifact.proposal_id,
            snapshot_id=snap["id"], new_version=res.new_version,
        )

    async def rollback(
        self, proposal_id: int, *, force: bool = False, confirmed: bool = False
    ) -> ApplyOutcome:
        """One-action rollback: re-apply the pre-Apply snapshot (DESIGN.md §6).

        The engine half of the reverse verb. `core.proposals.ProposalLifecycle.rollback`
        owns the round-trip into here (the row, the status rule, the confirm
        echo, the live agent) exactly as it does for Apply; what lives here is
        what needs the adapter: the drift check, the restore write, and the
        recording of what happened — the last of which is shared with Apply
        (`_record_outcome`) so the two verbs cannot drift apart.

        Rollback is a REVERSAL of an already-approved Apply. Governance:
        - RED ceiling  -> blocked (same as any write).
        - GREEN/YELLOW -> permitted WITHOUT a fresh impact classification or
          human approval. Rationale: the original Apply was the governance gate;
          rolling it back restores a state that was already authorised. We
          deliberately do NOT run classify_impact here — the content being
          written is the PREVIOUS authorised source, not a new LLM-generated
          patch. The Module ceiling (`self.apply_zone`) is the only check.

        Concurrency guard (the core fix — closes the lost-update hole):
        After our Apply the runnable's version advances to `applied_version`
        (stamped on the proposal row). If the LIVE version at rollback time
        differs from `applied_version`, a third party changed the runnable after
        our Apply — a blind clobber would silently revert their work. We surface
        `status="conflict"` instead. Pass `force=True` to override (a forced
        rollback is itself snapshotted for reversibility).

        Write anchor: the restore Proposal carries `base_version=live.version`
        so the engine treats the rollback as a forward write from the current
        head (an anchor the engine will still accept). An `EngineConflict`
        means a race between our
        live re-read and the write — we surface `status="conflict"` rather than
        retry-clobber.

        Idempotency: if the live content already matches the snapshot (nothing
        to revert, or a previous rollback already landed), return a clean
        `status="no_op"` without writing — the proposal keeps its `applied`
        status because nothing was reverted.

        `confirmed` (U-05): the lifecycle only passes `confirmed=True` after it
        has independently validated an explicit `confirm=<proposal_id>` echo
        against `force=True`. It is a plain audit flag recorded verbatim in the
        rollback event payload — this method does NOT re-derive it from `force`,
        so a direct caller (script/test) that passes `force=True` without also
        passing `confirmed=True` correctly logs `confirmed=False`: no
        confirmation actually happened on that path.
        """
        # --- gate: engine capability ---------------------------------------- #
        if not self._has(Capability.WRITE_SOURCE):
            return self._rollback_blocked(
                proposal_id,
                "engine is Propose-only — nothing was written to roll back",
            )

        # --- gate: governance ceiling --------------------------------------- #
        # See docstring: only the Module ceiling applies; no per-change impact.
        # That is exactly what `ZoneBasis.CEILING` on every outcome below says.
        if self.apply_zone == Zone.RED:
            return self._rollback_blocked(
                proposal_id, "apply_zone=red — rollback blocked by Module ceiling"
            )

        # --- guard: only an 'applied' proposal can be rolled back ----------- #
        # The lifecycle already refuses a non-applied proposal before calling
        # here (`core.proposals` guards on `APPLIED_STATUS`); we re-check for the same
        # reason apply() re-runs its gate — this is the safety boundary, and a
        # direct caller (script, test) must clear it on its own rather than on
        # a promise from a caller. The row read is needed here regardless: it
        # is where `applied_version`, the drift anchor below, comes from.
        proposal_row = self.db.get_proposal(proposal_id)
        applied_version = (proposal_row or {}).get("applied_version") if proposal_row else None
        if proposal_row is not None and proposal_row.get("status") not in (APPLIED_STATUS, None):
            # None means the DB helper returned no row — fall through to the
            # snapshot check which also handles "never applied" cleanly.
            #
            # U-132: apply() records the snapshot, the apply event and the
            # status+applied_version stamp in ONE transaction, so a row that
            # is not 'applied' is a proposal whose Apply genuinely never
            # committed — there is no half-written state left to recover from
            # and nothing here to reconcile. A status that is not 'applied' is
            # the final word.
            return self._rollback_blocked(
                proposal_id,
                f"proposal is '{proposal_row['status']}' — only an applied "
                "proposal can be rolled back",
            )

        # --- load snapshot -------------------------------------------------- #
        snap = self.db.fetch_snapshot_for_rollback(proposal_id)
        if not snap:
            return self._rollback_blocked(
                proposal_id, "no snapshot found — proposal was never applied"
            )

        # --- re-read the live source at rollback time ----------------------- #
        # Exactly as on the apply path, and through the same recorder: an engine
        # read error (deleted runnable, flaky engine) is a clean `failed`
        # outcome, never an unhandled adapter exception.
        try:
            live = await self.adapter.get_source(self.runnable)
        except Exception as exc:  # noqa: BLE001 — read-path guard: flaky engine must not crash the host
            return self._record_read_failure(
                exc, verb=_ROLLBACK, zone=self.apply_zone,
                proposal_id=proposal_id, session=_NO_UNIT_OF_WORK,
            )

        # --- idempotency: nothing to revert --------------------------------- #
        if live.content == snap["source"]:
            log.info(
                "[%s] rollback: proposal=%s already at snapshot state — no-op",
                self.name, proposal_id,
            )
            return ApplyOutcome(
                status="no_op", zone=self.apply_zone, zone_basis=_ROLLBACK.zone_basis,
                proposal_id=proposal_id,
                reason="already at snapshot state — no write needed",
            )

        # --- drift detection ------------------------------------------------ #
        # `applied_version` is the stamp apply() committed alongside
        # status='applied'. If it's set and the live version differs, a third
        # party changed the runnable after our apply. It can only be NULL for a
        # legacy row predating migration 009 or a version-less engine — in
        # which case there is no anchor to compare and the parent-hash anchor
        # on the restore write below is the remaining guard.
        if applied_version and live.version and live.version != applied_version:
            if not force:
                log.warning(
                    "[%s] rollback: proposal=%s drift detected — live=%s applied=%s",
                    self.name, proposal_id, live.version, applied_version,
                )
                return ApplyOutcome(
                    status="conflict", zone=self.apply_zone,
                    zone_basis=_ROLLBACK.zone_basis, proposal_id=proposal_id,
                    reason=(
                        f"runnable changed since apply (live={live.version!r}, "
                        f"applied={applied_version!r}) — rollback would revert a "
                        "newer change; pass force=True to override"
                    ),
                )
            # Forced: snapshot the current live state first so the force itself
            # is reversible, then proceed.
            log.warning(
                "[%s] rollback: proposal=%s force=True overriding drift "
                "live=%s applied=%s",
                self.name, proposal_id, live.version, applied_version,
            )
            self.db.snapshot_before_apply(
                module_id=self.module_id,
                proposal_id=proposal_id,
                source=live.content,
                engine_adapter=self.engine_adapter_name,
                runnable_ref=self.runnable_ref,
                language=live.language or None,
                schema=live.schema or None,
                version=live.version or None,
            )

        # --- build the restore Proposal with full fidelity ------------------ #
        # Language and schema come from the snapshot (what was live at Apply
        # time). base_version anchors the write to the current live head so the
        # engine validates the chain and we don't silently race another write.
        restore = Proposal(
            runnable_ref=snap["runnable_ref"],
            content=snap["source"],
            language=snap.get("language") or "",
            schema=snap.get("schema"),
            base_version=live.version,          # anchor to the current head
            summary="maestro rollback",
            deployment_message=(
                f"Maestro rollback of proposal {proposal_id}"
                + (" (forced)" if force else "")
            ),
        )

        try:
            res: ApplyResult = await self.adapter.write_source(restore)
        except EngineConflict as exc:
            # Race between our live re-read and the write — do NOT retry. The
            # proposal stays `applied` (see `_WriteVerb.stamps_status`) so the
            # operator can re-read and try again.
            return self._record_outcome(
                verb=_ROLLBACK,
                session=_NO_UNIT_OF_WORK,
                status="conflict",
                zone=self.apply_zone,
                proposal_id=proposal_id,
                summary=(
                    "rollback conflict: engine refused the write for proposal "
                    f"{proposal_id}"
                ),
                reason="rollback write rejected (stale-anchor race) — re-read and retry",
                # The anchor the engine refused, and the head we read just
                # before the write lost the race to it.
                payload={"base_version": exc.base_version,
                         "live_version": live.version},
            )
        except Exception as exc:  # noqa: BLE001 — guard: never crash host on flaky engine
            # §4.3: log the TYPE only — exception messages may embed credentials.
            log.warning(
                "[%s] rollback: write_source raised %s", self.name, type(exc).__name__
            )
            return self._record_outcome(
                verb=_ROLLBACK,
                session=_NO_UNIT_OF_WORK,
                status="failed",
                zone=self.apply_zone,
                proposal_id=proposal_id,
                summary=f"rollback failed: {type(exc).__name__}",
                reason=f"rollback write_source failed: {type(exc).__name__}",
            )

        # One unit of work, like the Apply's own record: a proposal that says
        # 'rolled_back' always has the event that explains it.
        with self.db.transaction() as s:
            self.db.update_proposal_status(proposal_id, "rolled_back", session=s)
            self.db.append_event(
                module_id=self.module_id,
                kind="apply",
                payload={"rollback_of": proposal_id, "new_version": res.new_version,
                         # U-05: `confirmed` is recorded verbatim (not derived from
                         # `force`) — a direct caller that forces without also
                         # passing confirmed=True truthfully logs confirmed=False.
                         "forced": force, "confirmed": confirmed},
                summary=f"rolled back proposal {proposal_id}",
                session=s,
            )
        log.info(
            "[%s] rollback: proposal=%s -> version=%s force=%s",
            self.name, proposal_id, res.new_version, force,
        )
        return ApplyOutcome(
            status=APPLIED_STATUS, zone=self.apply_zone, zone_basis=_ROLLBACK.zone_basis,
            proposal_id=proposal_id, new_version=res.new_version,
            reason="rolled back" + (" (forced)" if force else ""),
        )

    # ===================================================================== #
    # Convenience: the full self-healing chain (Watch -> Diagnose -> Propose)
    # ===================================================================== #
    async def handle_failure(self, event: FailureEvent) -> dict:
        """The end-to-end Green loop the host calls on a failure event.

        Watch -> Diagnose -> Propose. STOPS before Apply: Apply is gated and
        requires an explicit approval round-trip through the host (no silent
        autonomous writes). Returns the artifact + outcome for the host to
        surface in the UI/channel.
        """
        watched = await self.watch(event)
        event_id = watched["event_id"]
        diag = await self.diagnose(event, event_id=event_id)
        artifact = await self.propose(diag, event_id=event_id)

        # Pre-flight THE SAME gate apply() enforces, so the host knows whether
        # to auto-apply (green) or surface for approval (yellow) or report
        # blocked (red). A pre-flight is a look, not an Apply: a block found
        # here records NOTHING — the proposal was only just drafted and has yet
        # to be put to a human, so it stays open. Only when the gate says
        # "proceed" does this become a real (green, autonomous) Apply.
        #
        # apply() then re-runs the gate rather than trusting this verdict. That
        # is deliberate: apply() is the safety boundary and every caller must
        # clear it on its own, not on a promise from a caller. The decision is
        # pure, so evaluating it twice costs nothing and can't disagree.
        decision = self._gate(artifact, approved=False)
        outcome = (
            await self.apply(artifact, approved=False)
            if decision.proceed
            else self._gate_outcome(decision, artifact.proposal_id)
        )
        return {
            "module_id": self.module_id,
            "agent": self.name,
            "event_id": event_id,
            "diagnosis": diag,
            "proposal": artifact,
            "apply": outcome,  # status in {queued, blocked, applied(green)}
            "impact": artifact.impact,
            "impact_reasons": artifact.impact_reasons,
            "effective_zone": outcome.zone,  # the zone apply() actually enforced
        }

    # ===================================================================== #
    # internal: adapter access (capability-aware, degrades, never crashes)
    # ===================================================================== #
    def _has(self, cap: Capability) -> bool:
        return cap in self._caps

    # ===================================================================== #
    # internal: governance — effective zone + per-change impact classifier
    # ===================================================================== #
    def _effective_zone(self, impact: str) -> str:
        """The zone the Apply gate actually enforces — delegates to the
        module-level `effective_zone` so gate and read surface share ONE
        formula (see its docstring)."""
        return effective_zone(self.apply_zone, impact)

    def _gate(self, artifact: ProposalArtifact, *, approved: bool) -> GateDecision:
        """THE GATE for this Module: engine capability, then governance.

        Capability first and deliberately: an engine with no WRITE_SOURCE is
        Propose-only, and no zone or approval can make it writable — so it
        blocks whatever the zone says. Everything after that is pure
        governance, and lives in `gate.gate_apply` where it is testable
        without an agent.

        Pure: reads no engine and writes no row, so both callers can consult
        it — `apply()` to enforce it, `handle_failure()` to pre-flight it.
        """
        if not self._has(Capability.WRITE_SOURCE):
            return GateDecision(
                zone=self._effective_zone(artifact.impact),
                status=BLOCKED,
                reason=f"{self.engine_adapter_name} is Propose-only (no WRITE_SOURCE)",
            )
        return gate_apply(
            ceiling=self.apply_zone,
            impact=artifact.impact,
            impact_verdict=artifact.impact_verdict,
            approved=approved,
        )

    @staticmethod
    def _gate_outcome(decision: GateDecision, proposal_id: int | None) -> ApplyOutcome:
        """A gate verdict as an outcome, WITHOUT recording it (nothing written)."""
        if decision.status is None:
            # A verdict that proceeds has no outcome yet — the Apply decides it.
            raise ValueError("gate decision proceeds — there is no outcome to report")
        return ApplyOutcome(
            status=decision.status, zone=decision.zone,
            proposal_id=proposal_id, reason=decision.reason,
        )

    def _rollback_blocked(self, proposal_id: int, reason: str) -> ApplyOutcome:
        """A rollback a guard stopped before anything was read or written.

        Nothing is recorded, deliberately — the same reasoning as the QUEUED
        half of the Apply gate (`GateDecision.terminal`): the proposal's own
        status already describes it truthfully (the engine is Propose-only, or
        the Module is red-ceilinged, or the proposal was never applied), so
        there is no new terminal fact to write down and nothing for a caller
        to reconcile.
        """
        return ApplyOutcome(
            status=BLOCKED, zone=self.apply_zone, zone_basis=_ROLLBACK.zone_basis,
            proposal_id=proposal_id, reason=reason,
        )

    def _record_outcome(
        self,
        *,
        verb: _WriteVerb,
        session: Any,
        status: str,
        zone: str,
        proposal_id: int | None,
        summary: str,
        reason: str,
        snapshot_id: int | None = None,
        payload: dict | None = None,
    ) -> ApplyOutcome:
        """Durably record ONE non-success outcome of a write verb, and return it.

        Every way an Apply OR a Rollback can end short of success records the
        same things in the same order — an `apply` event carrying the status,
        the proposal's status where that status is the proposal's final word
        (`_WriteVerb.stamps_status`), and the outcome the caller gets back —
        so they are written here once and cannot drift apart branch by branch,
        let alone verb by verb. `payload` adds the branch-specific keys (the
        read-failure kind, the versions a conflict lost the race to);
        everything else is common.

        `session` is the unit of work this belongs to: where a verb runs one
        (apply, U-132) the status stamp, the event and the snapshot all commit
        together. Rollback records outside a transaction, as it always has,
        and passes None.
        """
        if verb.stamps_status:
            # Only while the proposal is still open. An Apply that lost a race
            # must not write over the one that landed: 'applied' is what makes a
            # rollback possible. The event below still records this attempt.
            self.db.update_proposal_status(
                proposal_id, status, expected=OPEN_STATUSES, session=session
            )
        self.db.append_event(
            module_id=self.module_id,
            kind="apply",
            payload={
                verb.payload_key: proposal_id,
                "status": status,
                **({"snapshot_id": snapshot_id} if snapshot_id is not None else {}),
                **(payload or {}),
            },
            summary=summary,
            session=session,
        )
        return ApplyOutcome(
            status=status, zone=zone, zone_basis=verb.zone_basis,
            proposal_id=proposal_id, snapshot_id=snapshot_id, reason=reason,
        )

    def _record_read_failure(
        self,
        exc: BaseException,
        *,
        verb: _WriteVerb,
        zone: str,
        proposal_id: int | None,
        session: Any,
    ) -> ApplyOutcome:
        """Record a source read that failed, for whichever verb was reading.

        Both verbs re-read the live source before they write, and both must
        turn a read error into a clean `failed` outcome rather than an
        unhandled adapter exception the host would turn into a header-less 500
        (which reads in the browser as an opaque "NetworkError"). Nothing has
        been written to the engine on either path when this fires.

        The classification is the operator's, not a safety distinction: a
        runnable that is GONE is permanent and means re-onboard or archive,
        while an engine error is transient and means try again. It is recorded
        as a stable machine value in the durable record because the two are
        otherwise indistinguishable after the fact.
        """
        failure = self._classify_read_failure(exc)
        # §4.3: log the TYPE only — exception messages may embed credentials/URLs.
        log.warning(
            "[%s] %s: get_source raised %s (%s)",
            self.name, verb.name, type(exc).__name__, failure.kind,
        )
        return self._record_outcome(
            verb=verb,
            session=session,
            status="failed",
            zone=zone,
            proposal_id=proposal_id,
            summary=f"{verb.name} failed: {failure.summary}",
            reason=failure.reason,
            payload={"read_failure": failure.kind},
        )

    async def _safe_history(self, *, limit: int, failures_only: bool = False) -> list:
        if not self._has(Capability.HISTORY):
            return []
        try:
            return await self.adapter.get_run_history(
                self.runnable, limit=limit, failures_only=failures_only
            )
        except NotSupported:
            return []
        except Exception as e:  # noqa: BLE001 — diagnosis must not crash on a flaky engine
            log.warning("[%s] get_run_history failed: %s", self.name, e)
            return []

    def _classify_read_failure(self, exc: BaseException) -> _ReadFailure:
        """Name a failed source read: which kind, and what to tell the operator.

        The only branch is on the seam's own type — never on a status code, and
        never on the exception's text — so an engine that speaks no HTTP is
        classified exactly as well as Windmill is. `RunnableNotFound` is the
        adapter saying the runnable is gone; anything else is the engine failing
        to answer, which a retry may fix.

        §4.3: the text returned here is OUR words. Neither the engine's message
        nor the adapter's own `detail` crosses into it — both are persisted to
        events and rendered in the cockpit, and an engine error body can echo
        credentials back. For the generic case the exception TYPE is the most
        that travels, which is what makes a timeout distinguishable from a
        connection reset without quoting the engine.
        """
        if isinstance(exc, RunnableNotFound):
            return _ReadFailure(
                kind=READ_FAILURE_MISSING,
                summary="the runnable no longer exists in the engine",
                reason=(
                    f"runnable {self.runnable_ref!r} no longer exists in "
                    f"{self.engine_adapter_name} — re-onboard or archive this Module"
                ),
            )
        return _ReadFailure(
            kind=READ_FAILURE_ENGINE,
            summary="could not read the runnable source from the engine",
            reason=(
                f"could not read runnable source from {self.engine_adapter_name}: "
                f"{type(exc).__name__}"
            ),
        )

    async def _safe_source(self) -> Source | None:
        if not self._has(Capability.READ_SOURCE):
            return None
        try:
            return await self.adapter.get_source(self.runnable)
        except NotSupported:
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] get_source failed: %s", self.name, e)
            return None

    # ===================================================================== #
    # internal: per-Module memory (DESIGN.md §8) — ALWAYS scoped by module_id
    # ===================================================================== #
    def _recall(self, query: str, k: int = 5) -> list[dict]:
        """Recall prior similar failures + fixes for THIS Module only.

        Scoped by self.module_id via the db helper; there is no code path that
        could read another Module's memory. Degrades silently if embedding or
        the vector store is unavailable (diagnosis still works, just colder)."""
        try:
            vec = self._embed(query, "query")
            hits = self.db.memory_search(module_id=self.module_id, embedding=vec, k=k)
            if hits:
                self.db.memory_touch_recall(self.module_id, [h["id"] for h in hits])
            return hits
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] memory recall failed: %s", self.name, e)
            return []

    def _remember(self, *, kind: str, content: str) -> None:
        """Store a memory item for THIS Module only (scoped by module_id)."""
        try:
            vec = self._embed(content, "document")
            self.db.memory_upsert(
                module_id=self.module_id, kind=kind, content=content, embedding=vec
            )
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] memory upsert failed: %s", self.name, e)

    # ===================================================================== #
    # internal: the drafting LLM call (rendering lives in agents/prompts.py)
    # ===================================================================== #
    async def _draft_fixed_source(self, diagnosis: Diagnosis, source: Source | None) -> str:
        """Turn a diagnosis into a full proposed source (what write_source gets).

        Uses the STRONG/coder tier. If there is no source to edit (no
        READ_SOURCE), returns the fix sketch as a placeholder so the rationale
        still carries the change for a human to apply by hand.
        """
        if source is None:
            return diagnosis.suggested_fix
        prompt = draft_fix_prompt(
            runnable_ref=self.runnable_ref,
            source_content=source.content,
            fix_sketch=diagnosis.suggested_fix,
            global_context=self._global_context(),
        )
        propose_tier = self._tier("propose")
        result = await asyncio.to_thread(
            self.compute.complete,
            system=self.persona, user=prompt.text, tier=propose_tier, max_tokens=2000,
        )
        # Propose persists a proposal, not a timeline event — so its LLM call has
        # no natural event to ride. Record it on a dedicated telemetry event so
        # /costs and /metrics aggregate it exactly like diagnose/converse (U-24).
        self._record_llm_event(result, "propose", propose_tier)
        return _strip_fences(result.text) or source.content


# --------------------------------------------------------------------------- #
# small pure helpers (no I/O — trivially testable)
# --------------------------------------------------------------------------- #
def _llm_meta(result: Any, verb: str, tier: str) -> dict:
    """Structured record of ONE ComputeProvider.complete() call for cost/usage
    accounting (U-24). Stored under an event's payload['llm'] so a single SQL
    SUM over payload->'llm' aggregates spend per Module + fleet-total. Fields are
    coerced to plain JSON types (ints/float) so psycopg2's Json() serialises
    them cleanly regardless of the provider's numeric types."""
    return {
        "verb": verb,
        "tier": tier,
        "model": result.model,
        "input_tokens": int(result.input_tokens or 0),
        "output_tokens": int(result.output_tokens or 0),
        "cost_usd": float(result.cost_usd or 0.0),
        "duration_ms": int(result.duration_ms or 0),
    }


def _default_embed(text: str, mode: str = "document") -> list[float]:
    """Default embedder = the memory system's nomic-embed-text (768-dim)."""
    from memory.ollama import embed as _e
    return _e(text, mode)


def _parse_json(text: str) -> dict:
    try:
        return json.loads(text)
    except Exception:
        # best-effort: extract the first {...} block
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                return {}
        return {}


def _clamp01(x: Any) -> float:
    try:
        return max(0.0, min(1.0, float(x)))
    except Exception:
        return 0.0


def _unified_diff(old: str, new: str, ref: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{ref}",
            tofile=f"b/{ref}",
        )
    )


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines)
    return t
