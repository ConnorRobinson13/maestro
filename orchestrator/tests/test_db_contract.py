"""What every stand-in for `maestro.db` must do — the data layer's contract.

The host tests run against a double (`FakeDb`, in test_host_app.py): roughly 180
tests that never touch Postgres. The double used to hand-copy the real helpers'
invariants — re-archiving keeps the original timestamp, create is idempotent on
name, reopening a proposal clears the review stamp — with comments saying as
much. Nothing kept the copy true. The SQL could change and every one of those
tests would keep passing against a stale mirror.

So the invariants live here, once, as scenarios, and each one is executed twice:

  * against the double, with no database at all, and
  * against the real `maestro.db` on a live Postgres (`integration`).

The double is no longer trusted to mirror the data layer; it is made to satisfy
the same contract, and drift on either side fails a test rather than passing
quietly. `TestTheDoubleSpeaksTheSameLanguage` covers the other half of the seam
— that the double can be CALLED the way the real helpers are, so a signature
change cannot slip past the host tests either.

Two things are deliberately out of scope. The contract states behaviour a caller
above the seam depends on, not SQL shape (that is pinned in test_db_helpers.py
and its siblings). And it does not model isolation: the double has no
transactions, so atomicity is asserted where it can be, against a real database
(test_db_snapshots.py).
"""

from __future__ import annotations

import inspect
import re
import uuid
from pathlib import Path

import pytest

from maestro import db as mdb
from maestro.db import transaction

from .conftest import pg_skip_reason
from .test_host_app import FakeDb

# ============================================================================ #
# The contract
# ============================================================================ #
# Each scenario takes the data layer under test and a source of unique module
# names (the real one shares a live database with everything else).


def create_is_idempotent_on_name(db, new_name):
    """A second create with a taken name returns the row that is already there.

    The host's POST /modules leans on this: a duplicate must resolve to the
    existing Module, not a second row and not an overwrite of the first.
    """
    name = new_name()
    first = db.create_module(
        name=name, engine_adapter="fake", runnable_ref="u/test/first",
        composer_name="Bach",
    )
    second = db.create_module(
        name=name, engine_adapter="fake", runnable_ref="u/test/second",
        composer_name="Mahler",
    )

    assert second["id"] == first["id"], "a taken name must resolve to the same row"
    assert second["runnable_ref"] == first["runnable_ref"], (
        "the second create must not overwrite what the first stored"
    )


def archiving_stamps_the_time_and_hides_the_module(db, new_name):
    module = _a_module(db, new_name)

    row = db.set_module_archived(module["id"], True)

    assert row is not None and row["archived_at"] is not None
    assert module["id"] not in _ids(db.list_modules()), (
        "an archived Module drops off the board — that is what makes its agent dormant"
    )
    assert module["id"] in _ids(db.list_archived_modules())
    assert module["id"] in _ids(db.list_modules(include_archived=True))


def re_archiving_keeps_the_original_timestamp(db, new_name):
    """Archiving twice is a no-op, not a re-stamp: the Settings list orders by
    archived_at, so a repeat call must not jump the row to the top."""
    module = _a_module(db, new_name)

    first = db.set_module_archived(module["id"], True)
    again = db.set_module_archived(module["id"], True)

    assert again is not None
    assert again["archived_at"] == first["archived_at"]


def unarchiving_clears_the_timestamp_and_restores_the_module(db, new_name):
    module = _a_module(db, new_name)
    db.set_module_archived(module["id"], True)

    row = db.set_module_archived(module["id"], False)

    assert row is not None and row["archived_at"] is None
    assert module["id"] in _ids(db.list_modules())
    assert module["id"] not in _ids(db.list_archived_modules())


def archiving_a_module_that_does_not_exist_is_none(db, new_name):
    """Not an exception — the host turns None into a 404."""
    assert db.set_module_archived(-1, True) is None


def reviewing_a_proposal_stamps_the_review_time(db, new_name):
    pid = _a_proposal(db, new_name)

    db.update_proposal_status(pid, "approved")

    row = db.get_proposal(pid)
    assert row["status"] == "approved"
    assert row["reviewed_at"] is not None


def reopening_a_proposal_clears_the_review_stamp(db, new_name):
    """U-15: the ledger must never show a pending row that claims to have
    already been reviewed."""
    pid = _a_proposal(db, new_name)
    db.update_proposal_status(pid, "rejected")

    db.update_proposal_status(pid, "pending")

    row = db.get_proposal(pid)
    assert row["status"] == "pending"
    assert row["reviewed_at"] is None


def applying_stamps_the_version_alongside_the_status(db, new_name):
    """The Apply record is complete in one write, so a crash cannot leave a
    proposal that is 'applied' but cannot say to what."""
    pid = _a_proposal(db, new_name)

    db.update_proposal_status(pid, "applied", applied_version="v42")

    row = db.get_proposal(pid)
    assert row["status"] == "applied"
    assert row["applied_at"] is not None
    assert row["applied_version"] == "v42"


def a_terminal_status_with_no_stamp_touches_no_timestamp(db, new_name):
    """'rolled_back' (and the agent's 'failed'/'conflict') record a status and
    nothing else — an Apply that did not land must not look reviewed."""
    pid = _a_proposal(db, new_name)

    db.update_proposal_status(pid, "rolled_back")

    row = db.get_proposal(pid)
    assert row["status"] == "rolled_back"
    assert row["reviewed_at"] is None and row["applied_at"] is None


def every_way_an_apply_can_stop_is_storable(db, new_name):
    """#3: the enum once lacked these, so a stopped Apply raised instead of
    being recorded."""
    for status in ("blocked", "conflict", "failed"):
        pid = _a_proposal(db, new_name)
        db.update_proposal_status(pid, "approved")

        db.update_proposal_status(pid, status)

        row = db.get_proposal(pid)
        assert row["status"] == status
        assert row["reviewed_at"] is not None, "the human decision is still on record"


def a_status_moves_only_from_where_the_caller_expects(db, new_name):
    pid = _a_proposal(db, new_name)
    db.update_proposal_status(pid, "applied", applied_version="v2")

    assert not db.update_proposal_status(pid, "rejected", expected={"pending", "approved"})
    row = db.get_proposal(pid)
    assert row["status"] == "applied" and row["reviewed_at"] is None

    assert db.update_proposal_status(pid, "rolled_back", expected={"applied"})
    assert db.get_proposal(pid)["applied_version"] == "v2"


def moving_a_proposal_that_does_not_exist_is_false(db, new_name):
    assert not db.update_proposal_status(-1, "rejected")


def an_unknown_proposal_status_is_refused(db, new_name):
    pid = _a_proposal(db, new_name)

    with pytest.raises(ValueError):
        db.update_proposal_status(pid, "nonsense")

    assert db.get_proposal(pid)["status"] == "pending"


def llm_telemetry_stays_off_the_operator_timeline(db, new_name):
    """Propose records one event per LLM call for cost accounting (U-24). They
    are spend bookkeeping, not timeline material — a synthetic row between every
    diagnosis and its proposal — so `list_events` hides them unless asked."""
    module = _a_module(db, new_name)
    db.append_event(
        module_id=module["id"], kind="health", summary="propose llm call",
        payload={"llm_call": True, "llm": {"cost_usd": 0.01}},
    )
    db.append_event(module_id=module["id"], kind="diagnosis", summary="the root cause")

    timeline = db.list_events(module["id"])
    assert [e["summary"] for e in timeline] == ["the root cause"]

    everything = db.list_events(module["id"], include_telemetry=True)
    assert len(everything) == 2


CONTRACT = [
    create_is_idempotent_on_name,
    archiving_stamps_the_time_and_hides_the_module,
    re_archiving_keeps_the_original_timestamp,
    unarchiving_clears_the_timestamp_and_restores_the_module,
    archiving_a_module_that_does_not_exist_is_none,
    reviewing_a_proposal_stamps_the_review_time,
    reopening_a_proposal_clears_the_review_stamp,
    applying_stamps_the_version_alongside_the_status,
    a_terminal_status_with_no_stamp_touches_no_timestamp,
    every_way_an_apply_can_stop_is_storable,
    a_status_moves_only_from_where_the_caller_expects,
    moving_a_proposal_that_does_not_exist_is_false,
    an_unknown_proposal_status_is_refused,
    llm_telemetry_stays_off_the_operator_timeline,
]


def _a_module(db, new_name) -> dict:
    return db.create_module(
        name=new_name(), engine_adapter="fake", runnable_ref="u/test/contract",
        composer_name="Bach",
    )


def _a_proposal(db, new_name) -> int:
    module = _a_module(db, new_name)
    return db.insert_proposal(
        module_id=module["id"], diff="d", rationale="r", confidence=0.5
    )["id"]


def _ids(rows) -> set:
    return {r["id"] for r in rows}


# ============================================================================ #
# 1. The double
# ============================================================================ #


@pytest.fixture()
def double():
    return FakeDb()


@pytest.fixture()
def double_name():
    counter = iter(range(1, 1000))
    return lambda: f"contract-module-{next(counter)}"


@pytest.mark.parametrize("scenario", CONTRACT, ids=lambda s: s.__name__)
class TestTheDoubleSatisfiesTheContract:
    def test_scenario(self, scenario, double, double_name):
        scenario(double, double_name)


# ============================================================================ #
# 2. The double's call surface
# ============================================================================ #


class TestTheDoubleSpeaksTheSameLanguage:
    """A behavioural contract is only half of it: the host reaches the double
    through the same calls it makes against `maestro.db`, so a helper that
    gained, lost or renamed a parameter must fail here rather than in
    production. Only the helpers the double actually stands in for are checked
    — it is not required to cover the whole module."""

    def _shared(self):
        for name, fake in vars(FakeDb).items():
            if name.startswith("_") or not inspect.isfunction(fake):
                continue
            real = getattr(mdb, name, None)
            if real is None or not inspect.isfunction(real):
                continue
            yield name, real, fake

    def test_the_double_stands_in_for_something(self):
        assert [n for n, _, _ in self._shared()], "no helper matched — is the double still a db?"

    def test_every_parameter_the_real_helper_takes_is_accepted(self):
        missing = {}
        for name, real, fake in self._shared():
            fake_params = inspect.signature(fake).parameters
            if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in fake_params.values()):
                continue  # **fields — accepts anything by construction
            absent = [
                p
                for p in inspect.signature(real).parameters
                if p not in fake_params
            ]
            if absent:
                missing[name] = absent
        assert missing == {}, f"the double cannot be called the way the real helper can: {missing}"

    def test_parameters_the_real_helper_defaults_are_optional_on_the_double(self):
        """A caller that omits an argument the data layer defaults must not
        blow up against the double — that difference would hide a route bug."""
        required = {}
        for name, real, fake in self._shared():
            fake_params = inspect.signature(fake).parameters
            offenders = [
                p.name
                for p in inspect.signature(real).parameters.values()
                if p.default is not inspect.Parameter.empty
                and p.name in fake_params
                and fake_params[p.name].default is inspect.Parameter.empty
            ]
            if offenders:
                required[name] = offenders
        assert required == {}, f"optional on the real helper, required on the double: {required}"


# ============================================================================ #
# 3. The real data layer — live Postgres
# ============================================================================ #


class TestTheStatusVocabularyMatchesTheSchema:
    """`PROPOSAL_STATUSES` is what the code and the doubles trust, so it must be
    what the migrations create. Read from the SQL: this needs no database."""

    def test_migrations_and_code_agree(self):
        migrations = Path(__file__).resolve().parents[2] / "infra/postgres/migrations"
        # Comments out first: the rollback notes quote DDL that never runs.
        sql = "\n".join(
            line.split("--")[0]
            for f in sorted(migrations.glob("*.sql"))
            for line in f.read_text().splitlines()
        )
        created = re.search(r"TYPE maestro\.proposal_status AS ENUM \(([^)]*)\)", sql)
        added = re.findall(
            r"ALTER TYPE maestro\.proposal_status ADD VALUE IF NOT EXISTS '(\w+)'", sql
        )
        in_schema = set(re.findall(r"'(\w+)'", created.group(1))) | set(added)

        assert in_schema == mdb.PROPOSAL_STATUSES


_PG_SKIP_REASON = pg_skip_reason()


@pytest.fixture()
def real_name():
    """Unique names, remembered so the rows they create can be removed again —
    the dev database is shared."""
    made: list[str] = []

    def _new() -> str:
        name = f"__test_u135_contract_{uuid.uuid4().hex[:8]}"
        made.append(name)
        return name

    yield _new

    with transaction() as s:
        ids = [
            r["id"]
            for r in s.execute(
                "SELECT id FROM maestro.modules WHERE name = ANY(%s)", (made,)
            ).fetchall()
        ]
        if ids:
            s.execute("DELETE FROM maestro.snapshots WHERE module_id = ANY(%s)", (ids,))
            s.execute("DELETE FROM maestro.events WHERE module_id = ANY(%s)", (ids,))
            s.execute("DELETE FROM maestro.proposals WHERE module_id = ANY(%s)", (ids,))
            s.execute("DELETE FROM maestro.modules WHERE id = ANY(%s)", (ids,))


@pytest.mark.integration
@pytest.mark.skipif(bool(_PG_SKIP_REASON), reason=_PG_SKIP_REASON)
@pytest.mark.parametrize("scenario", CONTRACT, ids=lambda s: s.__name__)
class TestTheRealDataLayerSatisfiesTheContract:
    def test_scenario(self, scenario, real_name):
        scenario(mdb, real_name)
