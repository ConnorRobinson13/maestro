"""U-21 migration runner — unit tests (offline) + fresh-DB integration proof.

Unit half exercises the pure discovery/planning layer and the CLI surface with
no database. Integration half (marked) creates a THROWAWAY database on the
live server per test — never the populated dev `maestro` DB — and proves:

  * a FRESH (empty) database + `apply_all` yields the full maestro.* schema
    with every version recorded in maestro.schema_migrations;
  * re-run = no-op (nothing re-executed, applied_at untouched);
  * a database whose migrations were HAND-APPLIED via psql (the pre-U-21
    reality — no tracking table) baselines cleanly on the first runner pass;
  * a failing migration rolls back atomically and is never recorded.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import uuid

import psycopg2
import pytest

from maestro.migrate import (
    DEFAULT_MIGRATIONS_DIR,
    Migration,
    MigrationError,
    apply_all,
    discover,
    drifted,
    main,
    pending,
)

_REPO = pathlib.Path(__file__).resolve().parents[2]


# ── unit: discovery + planning (no database) ─────────────────────────────────

def _write(directory: pathlib.Path, name: str, sql: str = "SELECT 1;") -> None:
    (directory / name).write_text(sql, encoding="utf-8")


class TestDiscover:
    def test_orders_by_numeric_version_not_string(self, tmp_path):
        # "010" < "002" as strings would be wrong; numeric ordering is required.
        _write(tmp_path, "010_later.sql")
        _write(tmp_path, "002_early.sql")
        _write(tmp_path, "000_first.sql")
        versions = [m.version for m in discover(tmp_path)]
        assert versions == ["000", "002", "010"]

    def test_rejects_nonconforming_filename(self, tmp_path):
        _write(tmp_path, "notes.sql")
        with pytest.raises(MigrationError, match="does not match"):
            discover(tmp_path)

    def test_rejects_duplicate_version(self, tmp_path):
        _write(tmp_path, "004_one.sql")
        _write(tmp_path, "004_two.sql")
        with pytest.raises(MigrationError, match="duplicate"):
            discover(tmp_path)

    def test_rejects_numerically_equal_versions(self, tmp_path):
        # "005" and "0005" are int-equal — allowing both would make version
        # identity ambiguous (string-keyed tracking vs numeric ordering).
        _write(tmp_path, "005_one.sql")
        _write(tmp_path, "0005_two.sql")
        with pytest.raises(MigrationError, match="duplicate"):
            discover(tmp_path)

    def test_missing_directory_is_an_error(self, tmp_path):
        with pytest.raises(MigrationError, match="not found"):
            discover(tmp_path / "nope")

    def test_checksum_tracks_content(self, tmp_path):
        _write(tmp_path, "001_a.sql", "SELECT 1;")
        first = discover(tmp_path)[0].checksum
        _write(tmp_path, "001_a.sql", "SELECT 2;")
        assert discover(tmp_path)[0].checksum != first

    def test_real_repo_chain_discovers_cleanly(self):
        # The committed chain must always parse: unique versions, 000 bootstrap
        # first (fresh-DB prerequisites), global_context (011) present.
        migrations = discover(DEFAULT_MIGRATIONS_DIR)
        assert migrations[0].filename == "000_bootstrap.sql"
        assert any(m.filename == "011_global_context.sql" for m in migrations)
        assert len(migrations) >= 12


class TestPlanning:
    def _mig(self, version: str, checksum: str = "c") -> Migration:
        return Migration(
            version, f"{version}_x.sql", pathlib.Path(f"{version}_x.sql"),
            checksum, "SELECT 1;",
        )

    def test_pending_excludes_applied(self):
        migs = [self._mig("001"), self._mig("002"), self._mig("003")]
        todo = pending(migs, {"001": "c", "002": "c"})
        assert [m.version for m in todo] == ["003"]

    def test_drift_is_checksum_mismatch_on_applied_only(self):
        migs = [self._mig("001", "new"), self._mig("002", "same")]
        drift = drifted(migs, {"001": "old", "002": "same"})
        assert [m.version for m in drift] == ["001"]
        # A pending migration can't drift — nothing recorded to compare against.
        assert drifted(migs, {}) == []


class TestCli:
    def test_help_exits_zero_offline(self):
        # `--help` must smoke-run with no database anywhere near it.
        proc = subprocess.run(
            [sys.executable, "-m", "maestro.migrate", "--help"],
            cwd=str(_REPO), capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0
        assert "schema_migrations" in proc.stdout

    def test_bad_dir_returns_one(self, capsys):
        assert main(["--dir", "/nonexistent/migrations"]) == 1
        assert "not found" in capsys.readouterr().err

    def test_connect_failure_never_echoes_the_dsn(self, capsys):
        # The DSN can embed a password; a failed connect must not leak it.
        url = "postgresql://user:sup3rsecret@127.0.0.1:1/db"
        assert main(["--database-url", url]) == 1
        err = capsys.readouterr().err
        assert "sup3rsecret" not in err
        assert "could not connect" in err


# ── integration: throwaway databases on the live server ─────────────────────

def _admin_url() -> str | None:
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
    """A fresh, empty database on the live server; dropped afterwards.

    Never touches the populated dev DB: work happens only in the new database.
    """
    admin = _admin_url()
    if admin is None:
        pytest.skip("no reachable DATABASE_URL — integration test needs live Postgres")
    dbname = f"maestro_migrate_test_{uuid.uuid4().hex[:10]}"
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


def _q(url: str, sql: str, params=None):
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()


_EXPECTED_TABLES = {
    "modules", "events", "proposals", "snapshots", "memory",
    "failure_queue", "global_context", "schema_migrations",
}


@pytest.mark.integration
class TestFreshDatabase:
    def test_full_apply_then_rerun_is_noop(self, throwaway_db):
        total = len(discover(DEFAULT_MIGRATIONS_DIR))

        applied = apply_all(database_url=throwaway_db, echo=lambda *_: None)
        assert applied == total

        # The expected maestro.* schema exists…
        tables = {r[0] for r in _q(
            throwaway_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'maestro'",
        )}
        assert _EXPECTED_TABLES <= tables

        # …and unqualified DDL landed in public, exactly as it did when these
        # files were hand-applied via psql. Without the runner pinning
        # search_path, the pre-created maestro schema + the `maestro` DB user
        # would retarget 000's agent_registry into maestro.* (a silent
        # duplicate on any hand-applied database).
        public_tables = {r[0] for r in _q(
            throwaway_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
        )}
        assert "agent_registry" in public_tables
        assert "agent_registry" not in tables

        # …including columns from the LATE migrations (007–013), proving the
        # whole chain ran, not just 004.
        cols = {r[0] for r in _q(
            throwaway_db,
            """
            SELECT table_name || '.' || column_name
            FROM information_schema.columns WHERE table_schema = 'maestro'
            """,
        )}
        for col in (
            "proposals.impact", "proposals.impact_verdict",
            "proposals.applied_version",
            "snapshots.version", "modules.engine_workspace",
            "failure_queue.occurred_at",
        ):
            assert col in cols, f"missing {col} — late migration did not run"

        # global_context single row seeded (011), pgvector installed (000).
        assert _q(throwaway_db, "SELECT count(*) FROM maestro.global_context") == [(1,)]
        assert _q(
            throwaway_db,
            "SELECT count(*) FROM pg_extension WHERE extname = 'vector'",
        ) == [(1,)]

        # Every version recorded exactly once.
        assert _q(
            throwaway_db, "SELECT count(*) FROM maestro.schema_migrations"
        ) == [(total,)]

        # Re-run: nothing pending, nothing re-stamped.
        stamps_before = _q(
            throwaway_db,
            "SELECT version, applied_at FROM maestro.schema_migrations ORDER BY version",
        )
        assert apply_all(database_url=throwaway_db, echo=lambda *_: None) == 0
        stamps_after = _q(
            throwaway_db,
            "SELECT version, applied_at FROM maestro.schema_migrations ORDER BY version",
        )
        assert stamps_after == stamps_before

    def test_partial_apply_resumes_where_it_stopped(self, throwaway_db, tmp_path):
        # Apply only 000–004, then add the rest to the SAME dir and re-run:
        # only the remainder executes.
        chain = discover(DEFAULT_MIGRATIONS_DIR)
        head = [m for m in chain if int(m.version) <= 4]
        tail = [m for m in chain if int(m.version) > 4]
        for m in head:
            shutil.copy(m.path, tmp_path / m.filename)
        assert apply_all(database_url=throwaway_db, directory=tmp_path,
                         echo=lambda *_: None) == len(head)

        for m in tail:
            shutil.copy(m.path, tmp_path / m.filename)
        assert apply_all(database_url=throwaway_db, directory=tmp_path,
                         echo=lambda *_: None) == len(tail)
        assert _q(
            throwaway_db, "SELECT count(*) FROM maestro.schema_migrations"
        ) == [(len(chain),)]

    def test_failing_migration_rolls_back_and_is_not_recorded(self, throwaway_db, tmp_path):
        _write(tmp_path, "001_good.sql", "CREATE TABLE good_t (id int);")
        # Partial effect (half_t) then an error: atomicity means half_t must
        # NOT survive and 002 must NOT be recorded.
        _write(
            tmp_path, "002_bad.sql",
            "CREATE TABLE half_t (id int); SELECT no_such_column FROM good_t;",
        )
        with pytest.raises(MigrationError, match="002_bad.sql failed"):
            apply_all(database_url=throwaway_db, directory=tmp_path,
                      echo=lambda *_: None)

        tables = {r[0] for r in _q(
            throwaway_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
        )}
        assert "good_t" in tables
        assert "half_t" not in tables, "failed migration left partial effects"
        assert _q(
            throwaway_db,
            "SELECT version FROM maestro.schema_migrations ORDER BY version",
        ) == [("001",)]


@pytest.mark.integration
class TestStatusReadOnly:
    def test_status_provisions_nothing(self, throwaway_db, capsys):
        # Inspecting a database that predates the tracking table must not be
        # the thing that creates the maestro schema (reviewer 🟡).
        from maestro.migrate import status

        total = len(discover(DEFAULT_MIGRATIONS_DIR))
        assert status(database_url=throwaway_db) == total
        assert "0 applied" in capsys.readouterr().out
        assert _q(
            throwaway_db,
            "SELECT count(*) FROM pg_namespace WHERE nspname = 'maestro'",
        ) == [(0,)]


@pytest.mark.integration
class TestHandAppliedBaseline:
    def test_hand_applied_db_baselines_on_first_run(self, throwaway_db):
        """The pre-U-21 reality: 000–011 went in via psql, no tracking table.

        The first runner pass must reconcile — the chain is idempotent, so it
        re-executes harmlessly and records every version; the second pass is a
        pure no-op. (This is exactly the state of the live dev DB.)
        """
        chain = discover(DEFAULT_MIGRATIONS_DIR)
        conn = psycopg2.connect(throwaway_db)
        try:
            with conn.cursor() as cur:
                for m in chain:  # simulate `psql < file` hand-application
                    cur.execute(m.sql)
            conn.commit()
        finally:
            conn.close()

        assert apply_all(database_url=throwaway_db, echo=lambda *_: None) == len(chain)
        assert _q(
            throwaway_db, "SELECT count(*) FROM maestro.schema_migrations"
        ) == [(len(chain),)]
        assert apply_all(database_url=throwaway_db, echo=lambda *_: None) == 0


@pytest.mark.integration
class TestModuleArchiveSql:
    """The real archive SQL (maestro.db.set_module_archived + the list filters)
    against live Postgres — the fake-db unit tests can't exercise the
    `WHERE archived_at IS NULL` idempotency or the timestamp-preservation branch."""

    def test_archive_unarchive_roundtrip_and_idempotency(self, throwaway_db, monkeypatch):
        apply_all(database_url=throwaway_db, echo=lambda *_: None)
        monkeypatch.setenv("DATABASE_URL", throwaway_db)
        from maestro import db as mdb

        m = mdb.create_module(
            name="arch-it", engine_adapter="windmill",
            runnable_ref="u/x/a", composer_name="Bach",
        )
        mid = m["id"]
        assert m["archived_at"] is None
        assert {r["id"] for r in mdb.list_modules()} == {mid}
        assert mdb.list_archived_modules() == []

        # archive → stamped, off the active list, on the archived list.
        a1 = mdb.set_module_archived(mid, True)
        assert a1["archived_at"] is not None
        ts = a1["archived_at"]
        assert mid not in {r["id"] for r in mdb.list_modules()}
        assert {r["id"] for r in mdb.list_archived_modules()} == {mid}
        assert mid in {r["id"] for r in mdb.list_modules(include_archived=True)}

        # re-archive is idempotent AND keeps the original timestamp.
        a2 = mdb.set_module_archived(mid, True)
        assert a2["archived_at"] == ts

        # unarchive clears it, restores to the active list.
        u = mdb.set_module_archived(mid, False)
        assert u["archived_at"] is None
        assert {r["id"] for r in mdb.list_modules()} == {mid}
        assert mdb.list_archived_modules() == []

        # unknown module → None (clean 404 upstream), never a stray row.
        assert mdb.set_module_archived(999999, True) is None
