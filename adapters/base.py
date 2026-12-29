"""The EngineAdapter interface — five methods mapped to the five verbs.

DESIGN.md §3 (five verbs) and §4.1 (engine adapter). The interface is the
product: the core (agent runtime, governance, UI) depends *only* on this
module. Engine specifics (Windmill, n8n, Temporal, ...) live in concrete
subclasses.

Graceful degradation (§4.1): an engine that cannot implement a method loses
only the corresponding verb. The mechanism is explicit and introspectable so
the runtime can downgrade an agent cleanly (e.g. no `write_source` -> the
Module is Propose-only). See `Capability`, `NotSupported`, and
`EngineAdapter.capabilities()`.

Failure vocabulary: the seam declares the failures the core must *branch* on,
so the core never has to recognise an engine's transport. Three exist —
`NotSupported` (this engine cannot back the verb), `EngineConflict` (the write
was refused because the runnable moved) and `RunnableNotFound` (the runnable
being read is gone). Everything else stays an ordinary exception the core
degrades on generically. The pairing is deliberate: on each side of the seam
there is exactly one *permanent* outcome the operator must act on differently
from a bad-day engine, and it is the engine — not the core — that knows which
happened.

Watch protocol: the poll path is three declared members — `poll_failures()`,
`seed_cursor()` and the `watch_cursor` property — not conventions the host
discovers by reflection. They share one contract, stated once here and
enforced by every implementation:

    A poll cursor is an ISO-8601 timestamp string (UTC, engine-reported job
    start time) whose LEXICOGRAPHIC order is its CHRONOLOGICAL order.

The host compares cursors as plain strings (`a > b` means "a is later") and
seeds them from `MAX(occurred_at)` in the failure queue, so an engine that
returns any other cursor format — an opaque token, a numeric offset, a local
non-padded timestamp — breaks Watch silently: it either re-emits failures
forever or skips them. Adapters normalise to ISO-8601 before returning.
"""

from __future__ import annotations

import enum
from abc import ABC
from dataclasses import dataclass, field
from typing import Any


# --------------------------------------------------------------------------- #
# Capabilities & degradation
# --------------------------------------------------------------------------- #
class Capability(str, enum.Enum):
    """One capability per adapter method, named after the verb it powers.

    The runtime introspects `EngineAdapter.capabilities()` to decide which
    verbs an agent may perform. A missing capability disables exactly one verb;
    everything else keeps working.
    """

    WATCH = "watch"              # poll_failures + cursor (poll path)
    WATCH_PUSH = "watch_push"    # engine can push to the host webhook (push path)
    HISTORY = "history"          # get_run_history  (Diagnose / Converse)
    READ_SOURCE = "read_source"  # get_source       (Diagnose / Propose)
    INVOKE = "invoke"            # invoke           (Converse)
    WRITE_SOURCE = "write_source"  # write_source   (Apply)
    DISCOVER = "discover"        # list_runnables   (onboarding; not a verb)


# Capability -> the method that provides it. Used by capabilities() to probe
# which methods a subclass actually overrode.
_CAPABILITY_METHOD = {
    Capability.WATCH: "poll_failures",
    Capability.HISTORY: "get_run_history",
    Capability.READ_SOURCE: "get_source",
    Capability.INVOKE: "invoke",
    Capability.WRITE_SOURCE: "write_source",
    Capability.DISCOVER: "list_runnables",
}


class NotSupported(NotImplementedError):
    """Raised by an adapter method the engine cannot back.

    Carries the `Capability` so the runtime can translate "this engine has no
    write_source" into "this Module is Propose-only" without string matching.
    """

    def __init__(self, capability: Capability, engine: str = "", detail: str = ""):
        self.capability = capability
        self.engine = engine
        msg = f"{engine or 'engine'} does not support {capability.value}"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


class EngineConflict(Exception):
    """Raised by `write_source` when the engine refused the write as stale.

    This is the seam's lost-update signal, and the *only* thing the core reads
    to distinguish "the newer revision was deliberately not overwritten" from
    "the write failed and might be worth retrying". Engines signal staleness in
    whatever way they signal anything — Windmill rejects a mismatched
    `parent_hash` with HTTP 409, another engine might return a CAS failure or a
    gRPC ABORTED — and each adapter translates its own dialect into this type.
    The core branches on the type, never on a status code, so an engine that
    speaks no HTTP keeps full conflict detection.

    The contract for a raiser: the proposed content did NOT land, and whatever
    revision the engine now holds is intact.

    Carries the stale-revision context: which runnable, and the `base_version`
    anchor the engine rejected. It deliberately does NOT carry the engine's
    current revision — most engines only say "no" — and the runtime does not
    need it from here: on both write paths it has just re-read the live source
    itself, so it records the live version from its own knowledge. Per §4.3
    `detail` is for a short adapter-authored note; never put a raw engine
    response body in it.
    """

    def __init__(
        self,
        runnable_ref: str,
        *,
        base_version: str | None = None,
        engine: str = "",
        detail: str = "",
    ):
        self.runnable_ref = runnable_ref
        self.base_version = base_version
        self.engine = engine
        self.detail = detail
        msg = (
            f"{engine or 'engine'} refused the write to {runnable_ref!r}: "
            f"it changed since revision {base_version!r}"
        )
        if detail:
            msg += f" — {detail}"
        super().__init__(msg)


class RunnableNotFound(LookupError):
    """Raised by a read method when the runnable does not exist in the engine.

    This is the seam's read-side counterpart to `EngineConflict`: the one thing
    the core must be able to tell apart from "the read failed". A missing
    runnable is PERMANENT — the Module points at something the engine no longer
    has, so it needs re-onboarding onto a new ref or archiving — while every
    other read failure (an unreachable engine, an expired token, a 500) is
    transient and worth a retry. The two look identical from the core's side
    unless the adapter says which happened, and only the engine knows.

    Engines signal absence in their own dialect — Windmill answers a read for a
    deleted script with HTTP 404, another engine might return an empty result
    or a gRPC NOT_FOUND — and each adapter translates that into this type. The
    core branches on the type, never on a status code, so an engine that speaks
    no HTTP stays fully diagnosable.

    The contract for a raiser: the runnable is genuinely absent, not merely
    unreadable. An engine that is down, refusing the credentials, or timing out
    has NOT told us the runnable is gone — raising this for those would tell an
    operator to re-onboard a Module whose runnable is fine.

    Per §4.3 `detail` is for a short adapter-authored note; never put a raw
    engine response body in it (a 404 body can echo request content back).
    """

    def __init__(self, runnable_ref: str, *, engine: str = "", detail: str = ""):
        self.runnable_ref = runnable_ref
        self.engine = engine
        self.detail = detail
        msg = f"{engine or 'engine'} has no runnable {runnable_ref!r}"
        if detail:
            msg += f" — {detail}"
        super().__init__(msg)


# --------------------------------------------------------------------------- #
# Engine-neutral data shapes (the contract carried across the seam)
# --------------------------------------------------------------------------- #
@dataclass
class Runnable:
    """An engine-neutral handle to a script/flow in some engine.

    `ref` is the opaque identifier the *engine* understands (for Windmill, the
    script path). The core stores `ref` in `modules.runnable_ref` and never
    interprets it. `kind` distinguishes script vs flow for engines that care.
    """

    ref: str
    kind: str = "script"            # "script" | "flow" | engine-specific
    name: str = ""
    summary: str = ""
    engine_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunRecord:
    """One past execution of a runnable (read-only history for Diagnose)."""

    id: str
    runnable_ref: str
    success: bool
    started_at: str | None = None   # ISO-8601 string as the engine reports it
    duration_ms: int | None = None
    error: str | None = None        # error text/result if the run failed
    result: Any = None                 # successful result payload, if any
    engine_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class FailureEvent:
    """A failure surfaced by `poll_failures` (or the push webhook) — Watch's payload.

    Routed to an agent by Module identity (which runnable failed), per §5.

    `occurred_at` is the engine's own clock for when the run failed, in the
    same ISO-8601 form as the poll cursor: the host stores it and seeds the
    cursor from `MAX(occurred_at)` on restart, so the two must be comparable.

    `workspace` is where in the engine the run happened. The same `runnable_ref`
    may exist in several workspaces, so it is part of the failure's identity.
    None means the source did not say.
    """

    runnable_ref: str
    job_id: str
    error: str
    occurred_at: str | None = None   # ISO-8601, see the module docstring
    engine_meta: dict[str, Any] = field(default_factory=dict)
    workspace: str | None = None


@dataclass
class Source:
    """The source-as-code definition of a runnable (§6 source-as-code).

    `content` is the editable source. `version` is whatever the engine uses to
    identify *this* revision (Windmill: the script hash). The runtime snapshots
    the `Source` returned by `get_source` *before* an Apply, so rollback works
    identically across engines regardless of native versioning.
    """

    runnable_ref: str
    content: str
    language: str = ""
    version: str | None = None      # engine revision id (snapshot anchor)
    summary: str = ""
    description: str = ""
    schema: dict[str, Any] | None = None
    engine_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Proposal:
    """A change to apply via `write_source` — the Apply verb's input (§6).

    Carries the new full `content` plus optional `base_version` for optimistic
    concurrency: the adapter passes it as the engine's parent revision so an
    Apply built against a stale source is rejected rather than silently racing.
    A rejection surfaces as `EngineConflict`, never as an engine-native error.
    """

    runnable_ref: str
    content: str
    base_version: str | None = None   # version get_source returned (snapshot)
    summary: str = ""
    description: str = ""
    language: str = ""
    schema: dict[str, Any] | None = None
    deployment_message: str = ""


@dataclass
class ApplyResult:
    """Outcome of an Apply — the new revision the engine created."""

    runnable_ref: str
    new_version: str
    engine_meta: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# The interface
# --------------------------------------------------------------------------- #
class EngineAdapter(ABC):  # noqa: B024 — capability-based degradation: methods are optional, not abstract
    """The one small interface every orchestration engine implements.

    Subclasses override exactly the methods their engine can back. A method
    left unimplemented (or that raises `NotSupported`) disables only its verb.
    Discover which verbs are live via `capabilities()`.
    """

    #: Human label for logs/UI. Subclasses override.
    engine_name: str = "engine"

    #: Whether this engine can be configured to PUSH failures to the host's
    #: `POST /module/failure` webhook (e.g. Windmill's workspace/script error
    #: handler). Unlike the other capabilities this is not backed by an adapter
    #: method — the webhook receiver lives in the *host*, not the adapter — so it
    #: is a declared class attribute that `capabilities()` folds in as
    #: `Capability.WATCH_PUSH`. Adapters whose engine cannot push leave this
    #: False; the runtime then runs poll-only (DESIGN.md §4.1).
    supports_push: bool = False

    @property
    def workspace(self) -> str | None:
        """The engine workspace this adapter talks to, or None.

        A `runnable_ref` is only unique inside one, so the host needs it to tell
        two Modules on the same ref apart. None means the engine has no such
        partition, and a Module on it matches a failure from any workspace.
        """
        return None

    # -- Watch (poll path) --------------------------------------------------- #
    async def poll_failures(self) -> list[FailureEvent]:
        """Return the failures that are new since the last call (verb 1).

        The host drives this on its own clock (`orchestrator/host/poller.py`)
        as the always-on reconciliation backstop behind the push webhook, so
        an implementation must be *self-deduplicating*: it advances an internal
        cursor past every event it returns and never emits the same failure
        twice. Returning `[]` means "nothing new", never "I cannot poll".

        Overriding this is what advertises `Capability.WATCH`. An adapter whose
        engine has no readable run history does not override it: the default
        raises `NotSupported`, so the host reports a Module with no poll
        backstop instead of quietly watching nothing.

        The cursor those implementations keep is ISO-8601 and lexicographically
        ordered — see the module docstring for the full contract.
        """
        raise NotSupported(Capability.WATCH, self.engine_name)

    def seed_cursor(self, cursor: str | None) -> None:
        """Restore the poll cursor from durable storage (host restart).

        The host calls this once per adapter, before the first poll, with the
        newest failure timestamp it has already stored (`MAX(occurred_at)`), so
        polling resumes where the last process left off rather than re-scanning
        the adapter's lookback window. `None` means "nothing stored yet" and
        must leave the cursor untouched.

        Implementations MUST be monotonic: seeding may only move the cursor
        forward. A stale or out-of-order seed that rewound it would re-emit
        failures the queue already holds. Since cursors are ISO-8601 strings
        ordered lexicographically, that comparison is a plain `>`.

        Part of `Capability.WATCH`: an adapter that overrides `poll_failures`
        overrides this too. The default raises `NotSupported`.
        """
        raise NotSupported(Capability.WATCH, self.engine_name)

    @property
    def watch_cursor(self) -> str | None:
        """The poll position — the newest failure timestamp this adapter emitted.

        ISO-8601, comparable with `seed_cursor`'s argument and with a stored
        `FailureEvent.occurred_at` (module docstring). `None` means the adapter
        has not polled yet and has not been seeded, in which case the next poll
        starts from whatever lookback window the adapter defines.

        Unlike its two siblings this reads state rather than performing an
        operation, so the default answers instead of raising: "no position" is
        the truthful answer for an adapter that does not poll.
        """
        return None

    # -- Diagnose / Converse ------------------------------------------------- #
    async def get_run_history(
        self, runnable: Runnable, *, limit: int = 20, failures_only: bool = False
    ) -> list[RunRecord]:
        """Read recent run/error history for `runnable` (verbs 2 & 3)."""
        raise NotSupported(Capability.HISTORY, self.engine_name)

    # -- Diagnose / Propose -------------------------------------------------- #
    async def get_source(self, runnable: Runnable) -> Source:
        """Read the runnable's source-as-code definition (verbs 2 & 4).

        The returned `Source.version` is the snapshot anchor the runtime stores
        before an Apply (§6 reversibility).

        Raises `RunnableNotFound` when the engine says the runnable does not
        exist. Translating the engine's own absence signal into that type is
        part of implementing this method: the runtime re-reads the source
        immediately before every Apply and every rollback, so this is where a
        deleted runnable is discovered, and without the type the runtime cannot
        tell "this Module points at something that is gone" — permanent, needs
        re-onboarding or archiving — from "the engine is having a bad day",
        which wants a retry. Every other read failure stays an ordinary
        exception the runtime degrades on generically.
        """
        raise NotSupported(Capability.READ_SOURCE, self.engine_name)

    # -- Converse ------------------------------------------------------------ #
    async def invoke(self, runnable: Runnable, args: dict[str, Any]) -> RunRecord:
        """Run `runnable` with `args` and return the resulting run (verb 3)."""
        raise NotSupported(Capability.INVOKE, self.engine_name)

    # -- Apply --------------------------------------------------------------- #
    async def write_source(self, proposal: Proposal) -> ApplyResult:
        """Apply a Proposal as a new revision of the runnable (verb 5).

        Governance-gated upstream. Engines that cannot accept source edits do
        not override this -> their Modules are Propose-only.

        Raises `EngineConflict` when the engine refuses the write because the
        runnable moved past `proposal.base_version`. Translating the engine's
        own staleness signal into that type is part of implementing this
        method: without it the runtime cannot tell a prevented lost update
        from an ordinary transient write failure.
        """
        raise NotSupported(Capability.WRITE_SOURCE, self.engine_name)

    # -- Discovery (onboarding, not a verb) ---------------------------------- #
    async def list_runnables(self) -> list[Runnable]:
        """List the runnables this adapter can operate, for onboarding (§4.1).

        Discovery is automatic; Module-ification is opt-in. The runtime shows
        all of these; the user picks which become Modules. Default raises
        `NotSupported` (onboarding then falls back to manual ref entry).
        """
        raise NotSupported(Capability.DISCOVER, self.engine_name)

    # -- Introspection ------------------------------------------------------- #
    def capabilities(self) -> set[Capability]:
        """Return the capabilities this adapter actually backs.

        Probes which interface methods the subclass overrode. The runtime calls
        this to gate verbs per-Module: no WRITE_SOURCE -> Propose-only;
        no WATCH -> poll instead of subscribe; etc.
        """
        caps: set[Capability] = set()
        for cap, method_name in _CAPABILITY_METHOD.items():
            own = getattr(type(self), method_name, None)
            base = getattr(EngineAdapter, method_name, None)
            # Overridden on the subclass (or any class between it and the ABC)?
            if own is not None and own is not base:
                caps.add(cap)
        # WATCH_PUSH is declared, not method-probed (its receiver is the host
        # webhook, not an adapter method). Fold it in from the class attribute.
        if getattr(self, "supports_push", False):
            caps.add(Capability.WATCH_PUSH)
        return caps

    def supports(self, capability: Capability) -> bool:
        """True if `capability`'s verb is available on this adapter."""
        return capability in self.capabilities()
