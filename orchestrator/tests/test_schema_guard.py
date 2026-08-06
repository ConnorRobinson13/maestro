"""Startup schema-version guard (#145) — unit tests + live-DB proof.

The unit half exercises the pure comparison (code's migration set vs the
versions recorded in ``maestro.schema_migrations``) and the enforcement modes,
with no database. The integration half proves the read against real Postgres:
an empty throwaway database reads as BEHIND, and reads as OK once the migration
runner has been through it.
"""

from __future__ import annotations

import logging
import pathlib

import psycopg2
import pytest

from maestro import migrate, schema_guard
from maestro.migrate import Migration
from maestro.schema_guard import SchemaMismatch, SchemaState
from orchestrator.host import serialize


def _mig(version: str, checksum: str = "abc") -> Migration:
    return Migration(
        version=version,
        filename=f"{version}_thing.sql",
        path=pathlib.Path(f"{version}_thing.sql"),  # unused by the comparison
        checksum=checksum,
        sql="SELECT 1;",
    )


# ── the pure comparison ──────────────────────────────────────────────────────

class TestEvaluate:
    def test_all_applied_is_ok(self):
        migs = [_mig("001"), _mig("002")]
        state = schema_guard.evaluate(migs, {"001": "abc", "002": "abc"})
        assert state.status == "ok"
        assert state.ok is True
        assert state.applied == "002"
        assert state.expected == "002"
        assert state.pending == ()

    def test_unapplied_migration_reads_as_behind(self):
        migs = [_mig("001"), _mig("002"), _mig("003")]
        state = schema_guard.evaluate(migs, {"001": "abc"})
        assert state.status == "behind"
        assert state.ok is False
        assert state.pending == ("002", "003")
        assert state.applied == "001"
        assert state.expected == "003"

    def test_behind_detail_names_the_missing_versions_and_the_fix(self):
        state = schema_guard.evaluate([_mig("001"), _mig("002")], {"001": "abc"})
        assert "002" in state.detail
        assert "maestro.migrate" in state.detail

    def test_empty_database_is_behind_not_ok(self):
        state = schema_guard.evaluate([_mig("001")], {})
        assert state.status == "behind"
        assert state.applied is None

    def test_recorded_version_the_code_does_not_ship_reads_as_ahead(self):
        # The stale-process case: the DB has a migration this build never saw.
        state = schema_guard.evaluate([_mig("001")], {"001": "abc", "002": "def"})
        assert state.status == "ahead"
        assert state.ok is False
        assert state.ahead == ("002",)
        assert state.applied == "002"
        assert state.expected == "001"

    def test_checksum_drift_reads_as_drift(self):
        state = schema_guard.evaluate([_mig("001", checksum="new")], {"001": "old"})
        assert state.status == "drift"
        assert state.ok is False
        assert state.drifted == ("001",)

    def test_behind_outranks_ahead_and_drift(self):
        # Pending work is the blocking condition; it must win the headline.
        migs = [_mig("001", checksum="new"), _mig("002")]
        state = schema_guard.evaluate(migs, {"001": "old", "009": "x"})
        assert state.status == "behind"
        # …but nothing is lost: the other findings still ride along.
        assert state.drifted == ("001",)
        assert state.ahead == ("009",)

    def test_versions_compare_numerically_not_as_strings(self):
        migs = [_mig("002"), _mig("010")]
        state = schema_guard.evaluate(migs, {"002": "abc", "010": "abc"})
        assert state.applied == "010"
        assert state.expected == "010"

    def test_no_migrations_at_all_is_ok(self):
        state = schema_guard.evaluate([], {})
        assert state.status == "ok"
        assert state.applied is None and state.expected is None


class TestHealthPayload:
    """The wire shape lives in the host's serialize module (one contract, one
    place) — this only checks it renders a state faithfully."""

    def test_serialized_state_is_json_shaped(self):
        state = schema_guard.evaluate([_mig("001"), _mig("002")], {"001": "abc"})
        payload = serialize.schema_state(state)
        assert payload["status"] == "behind"
        assert payload["applied"] == "001"
        assert payload["expected"] == "002"
        assert payload["pending"] == ["002"]  # lists, not tuples
        assert isinstance(payload["detail"], str)

    def test_unchecked_state_is_ok_and_says_so(self):
        assert schema_guard.UNCHECKED.status == "unchecked"
        assert schema_guard.UNCHECKED.ok is True
        assert serialize.schema_state(schema_guard.UNCHECKED)["applied"] is None


# ── enforcement ──────────────────────────────────────────────────────────────

def _fixed_reader(state: SchemaState):
    return lambda **_kwargs: state


BEHIND = SchemaState(
    status="behind", applied="001", expected="002", pending=("002",),
    detail="database is BEHIND the code",
)
OK = SchemaState(status="ok", applied="002", expected="002", detail="up to date")
AHEAD = SchemaState(
    status="ahead", applied="003", expected="002", ahead=("003",),
    detail="database is AHEAD of the code",
)
UNAVAILABLE = SchemaState(status="unavailable", detail="could not read schema state")


class TestCheck:
    def test_strict_mode_refuses_when_the_database_is_behind(self, monkeypatch):
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(BEHIND))
        with pytest.raises(SchemaMismatch, match="BEHIND"):
            schema_guard.check(mode="strict")

    def test_strict_mode_is_the_default(self, monkeypatch):
        monkeypatch.delenv(schema_guard.GUARD_ENV, raising=False)
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(BEHIND))
        with pytest.raises(SchemaMismatch):
            schema_guard.check()

    def test_env_var_selects_the_mode(self, monkeypatch):
        monkeypatch.setenv(schema_guard.GUARD_ENV, "warn")
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(BEHIND))
        state = schema_guard.check()
        assert state.status == "behind"  # returned, not raised

    def test_warn_mode_logs_loudly_instead_of_refusing(self, monkeypatch, caplog):
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(BEHIND))
        with caplog.at_level(logging.ERROR):
            state = schema_guard.check(mode="warn")
        assert state is BEHIND
        assert any(r.levelno >= logging.ERROR for r in caplog.records)
        assert "BEHIND" in caplog.text

    def test_off_mode_never_touches_the_database(self, monkeypatch):
        def _explode(**_kwargs):
            raise AssertionError("read_state must not be called when the guard is off")

        monkeypatch.setattr(schema_guard, "read_state", _explode)
        assert schema_guard.check(mode="off") is schema_guard.UNCHECKED

    def test_unknown_mode_falls_back_to_strict(self, monkeypatch, caplog):
        monkeypatch.setenv(schema_guard.GUARD_ENV, "whatever")
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(BEHIND))
        with caplog.at_level(logging.WARNING), pytest.raises(SchemaMismatch):
            schema_guard.check()
        assert "whatever" in caplog.text

    def test_ok_state_passes_quietly(self, monkeypatch, caplog):
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(OK))
        with caplog.at_level(logging.DEBUG):
            state = schema_guard.check(mode="strict")
        assert state is OK
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_strict_mode_warns_but_boots_when_the_database_is_ahead(self, monkeypatch, caplog):
        # Code behind DB is drift worth shouting about, but refusing to boot
        # would strand an operator with no host at all.
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(AHEAD))
        with caplog.at_level(logging.ERROR):
            state = schema_guard.check(mode="strict")
        assert state is AHEAD
        assert "AHEAD" in caplog.text

    def test_unreachable_database_warns_but_does_not_refuse(self, monkeypatch, caplog):
        monkeypatch.setattr(schema_guard, "read_state", _fixed_reader(UNAVAILABLE))
        with caplog.at_level(logging.ERROR):
            state = schema_guard.check(mode="strict")
        assert state.status == "unavailable"
        assert state.ok is False

    def test_check_passes_the_dsn_and_directory_through(self, monkeypatch):
        seen = {}

        def _reader(**kwargs):
            seen.update(kwargs)
            return OK

        monkeypatch.setattr(schema_guard, "read_state", _reader)
        schema_guard.check(mode="strict", database_url="postgres://x", directory="/tmp/m")
        assert seen == {"database_url": "postgres://x", "directory": "/tmp/m"}


class TestReadState:
    def test_unreadable_database_is_unavailable_not_an_exception(self, monkeypatch):
        def _boom(_url=None):
            raise migrate.MigrationError("could not connect to the database (OperationalError)")

        monkeypatch.setattr(migrate, "applied_state", _boom)
        state = schema_guard.read_state()
        assert state.status == "unavailable"
        assert state.ok is False
        # The DSN is never echoed — only the runner's credential-free message.
        assert "OperationalError" in state.detail

    def test_a_failing_read_on_an_open_connection_is_unavailable_too(self, monkeypatch):
        # Connect succeeds, the SELECT does not (revoked privileges, server
        # shutting down). Escaping here would abort startup even in warn mode.
        def _boom(_url=None):
            raise psycopg2.errors.InsufficientPrivilege("permission denied")

        monkeypatch.setattr(migrate, "applied_state", _boom)
        state = schema_guard.read_state()
        assert state.status == "unavailable"
        assert "InsufficientPrivilege" in state.detail

    def test_a_broken_migration_set_blames_the_code_not_the_database(self, tmp_path):
        (tmp_path / "notes.sql").write_text("SELECT 1;", encoding="utf-8")
        state = schema_guard.read_state(directory=tmp_path)
        assert state.status == "unavailable"
        assert "this build's migration set" in state.detail

    def test_warn_mode_survives_a_failing_read(self, monkeypatch):
        def _boom(_url=None):
            raise psycopg2.errors.InsufficientPrivilege("permission denied")

        monkeypatch.setattr(migrate, "applied_state", _boom)
        assert schema_guard.check(mode="warn").status == "unavailable"


# ── integration: real Postgres, on throwaway databases only ──────────────────

def _admin_url() -> str | None:
    """A reachable DATABASE_URL, or None (skip). Mirrors test_migrate.py."""
    try:
        import os

        from maestro.db import _load_env

        _load_env()
        url = os.environ.get("DATABASE_URL")
        if not url:
            return None
        conn = psycopg2.connect(url)
        conn.close()
        return url
    except Exception:  # noqa: BLE001 — unreachable DB is a skip, not a failure
        return None


def _swap_dbname(url: str, dbname: str) -> str:
    base, _, _ = url.rpartition("/")
    return f"{base}/{dbname}"


@pytest.fixture()
def throwaway_db():
    """A brand-new empty database, dropped on teardown. NEVER the dev database."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("no reachable DATABASE_URL — integration test needs live Postgres")
    import uuid

    dbname = f"maestro_guard_test_{uuid.uuid4().hex[:10]}"
    conn = psycopg2.connect(admin)
    conn.autocommit = True  # CREATE/DROP DATABASE cannot run in a transaction
    with conn.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{dbname}"')
    try:
        yield _swap_dbname(admin, dbname)
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        conn.close()


@pytest.mark.integration
class TestAgainstLivePostgres:
    def test_empty_database_reads_as_behind_then_ok_after_migrating(self, throwaway_db):
        before = schema_guard.read_state(database_url=throwaway_db)
        assert before.status == "behind"
        assert before.applied is None
        assert len(before.pending) == len(migrate.discover())

        migrate.apply_all(database_url=throwaway_db, echo=lambda *_: None)

        after = schema_guard.read_state(database_url=throwaway_db)
        assert after.status == "ok", after.detail
        assert after.applied == after.expected

    def test_strict_check_refuses_against_an_unmigrated_database(self, throwaway_db):
        with pytest.raises(SchemaMismatch):
            schema_guard.check(mode="strict", database_url=throwaway_db)

    def test_reading_state_does_not_provision_anything(self, throwaway_db):
        schema_guard.read_state(database_url=throwaway_db)
        conn = psycopg2.connect(throwaway_db)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('maestro.schema_migrations')")
                assert cur.fetchone()[0] is None, (
                    "the guard must be strictly read-only — it created the tracking table"
                )
        finally:
            conn.close()
