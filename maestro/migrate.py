"""maestro.migrate — minimal versioned migration runner (U-21, ROADMAP Phase E).

Applies pending ``infra/postgres/migrations/*.sql`` files in version order and
records each applied version in ``maestro.schema_migrations``. Re-running is a
no-op: a recorded version is never executed again.

Usage:
    python -m maestro.migrate            # apply all pending migrations
    python -m maestro.migrate --status   # show applied/pending — strictly
                                         # read-only (works even before the
                                         # tracking table exists)
    python -m maestro.migrate --dir D    # migrations directory override
    python -m maestro.migrate --database-url URL   # env/infra .env override

Design notes:
  * The tracking table lives in the ``maestro`` schema; the runner creates the
    schema and table itself (idempotently) before anything else, so it works on
    an empty database — 004's own ``CREATE SCHEMA IF NOT EXISTS maestro`` then
    no-ops.
  * Each migration runs in ITS OWN transaction together with the row that
    records it, so a failing migration rolls back completely and is never
    marked applied — the next run resumes exactly there.
  * Baselining a database whose migrations were applied by hand (the pre-U-21
    reality: 001–011 went in via psql, no tracking table) needs no special
    mode: every migration in the chain is internally idempotent
    (IF NOT EXISTS / ON CONFLICT / guarded DO blocks — enforced as policy in
    000_bootstrap.sql), so the first runner invocation harmlessly re-executes
    them and records the whole chain.
  * A recorded migration whose file has since changed on disk (checksum drift)
    produces a loud warning, never a re-run — history is append-only.
  * The DSN is NEVER printed: it can carry a password. Connection failures
    report only the exception type name (mirrors the §4.3 never-log-secrets
    discipline); per-migration SQL errors print the database's message, which
    identifies the failing statement and contains no credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import re
import sys
from dataclasses import dataclass

import psycopg2

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_MIGRATIONS_DIR = _REPO_ROOT / "infra" / "postgres" / "migrations"

# NNN_snake_or-kebab-name.sql — the numeric prefix is the version key.
_FILENAME_RE = re.compile(r"^(\d{3,})_[A-Za-z0-9_-]+\.sql$")


class MigrationError(Exception):
    """A problem with the migration set or its application."""


# pg_advisory_lock key serializing concurrent runner invocations —
# the bytes of "maestro" as a bigint. Any stable value works; it just must not
# collide with other advisory locks on the same server (none are used today).
_ADVISORY_LOCK_KEY = int.from_bytes(b"maestro", "big")


@dataclass(frozen=True)
class Migration:
    version: str  # zero-padded numeric prefix, e.g. "004"
    filename: str  # e.g. "004_maestro_schema.sql"
    path: pathlib.Path
    checksum: str  # sha256 of the exact bytes in `sql`
    # Loaded ONCE at discovery: the checksum and the executed SQL come from the
    # same read, so a file edited mid-run can't record a checksum for bytes
    # that were never executed.
    sql: str


# ── discovery (pure — unit-testable without a database) ──────────────────────

def discover(directory: pathlib.Path | str = DEFAULT_MIGRATIONS_DIR) -> list[Migration]:
    """Return the migration set for a directory, version-ordered.

    Raises MigrationError on a non-conforming ``*.sql`` filename or a duplicate
    version number (compared NUMERICALLY, so "005" and "0005" collide) — both
    are authoring mistakes that must fail loudly before anything touches the
    database.
    """
    directory = pathlib.Path(directory)
    if not directory.is_dir():
        raise MigrationError(f"migrations directory not found: {directory}")

    migrations: list[Migration] = []
    seen: dict[int, str] = {}  # numeric version -> filename
    for path in sorted(directory.glob("*.sql")):
        m = _FILENAME_RE.match(path.name)
        if not m:
            raise MigrationError(
                f"migration filename {path.name!r} does not match NNN_name.sql"
            )
        version = m.group(1)
        if int(version) in seen:
            raise MigrationError(
                f"duplicate migration version {version}: "
                f"{seen[int(version)]} and {path.name}"
            )
        seen[int(version)] = path.name
        raw = path.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        migrations.append(
            Migration(version, path.name, path, checksum, raw.decode("utf-8"))
        )

    migrations.sort(key=lambda mig: (int(mig.version), mig.filename))
    return migrations


def pending(migrations: list[Migration], applied: dict[str, str]) -> list[Migration]:
    """Migrations not yet recorded. ``applied`` maps version -> checksum.

    Pending means "any unrecorded version", NOT "> max applied": a file added
    later with a LOWER number than something already applied still runs (out of
    its natural order, on the next invocation). Number new migrations above the
    current maximum.
    """
    return [m for m in migrations if m.version not in applied]


def drifted(migrations: list[Migration], applied: dict[str, str]) -> list[Migration]:
    """Recorded migrations whose file changed on disk since being applied."""
    return [
        m for m in migrations
        if m.version in applied and applied[m.version] != m.checksum
    ]


# ── database side ─────────────────────────────────────────────────────────────

def _database_url(override: str | None = None) -> str:
    if override:
        return override
    # Reuse maestro.db's infra/.env loader so both entry points agree on the DSN.
    from maestro.db import _load_env

    _load_env()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise MigrationError(
            "DATABASE_URL is not set (env or infra/.env) and --database-url "
            "was not given"
        )
    return url


def ensure_tracking(conn) -> None:
    """Create the maestro schema + schema_migrations table if absent."""
    with conn.cursor() as cur:
        cur.execute("CREATE SCHEMA IF NOT EXISTS maestro")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS maestro.schema_migrations (
              version    TEXT        PRIMARY KEY,
              filename   TEXT        NOT NULL,
              checksum   TEXT        NOT NULL,
              applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    conn.commit()


def applied_versions(conn) -> dict[str, str]:
    """version -> recorded checksum, for every applied migration."""
    with conn.cursor() as cur:
        cur.execute("SELECT version, checksum FROM maestro.schema_migrations")
        return {row[0]: row[1] for row in cur.fetchall()}


def _applied_or_empty(conn) -> dict[str, str]:
    """Like applied_versions, but a missing tracking table reads as "nothing
    applied" instead of provisioning it — keeps --status strictly read-only.

    An untouched database has no ``maestro`` SCHEMA either, which Postgres
    reports as invalid_schema_name rather than undefined_table; both mean the
    same thing here."""
    try:
        return applied_versions(conn)
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.InvalidSchemaName):
        conn.rollback()
        return {}


def applied_state(database_url: str | None = None) -> dict[str, str]:
    """version -> recorded checksum, read over a connection of our own.

    The read-only counterpart of ``apply_all`` for callers that only want to
    KNOW the database's schema version (the host's startup guard, #145) rather
    than change it: a database with no tracking table reads as "nothing
    applied" instead of being provisioned. Raises MigrationError if the
    database cannot be reached.
    """
    conn = _connect(database_url)
    try:
        return _applied_or_empty(conn)
    finally:
        conn.close()


def apply_migration(conn, migration: Migration) -> None:
    """Execute one migration and record it, atomically (single transaction)."""
    with conn.cursor() as cur:
        cur.execute(migration.sql)
        cur.execute(
            """
            INSERT INTO maestro.schema_migrations (version, filename, checksum)
            VALUES (%s, %s, %s)
            """,
            (migration.version, migration.filename, migration.checksum),
        )
    conn.commit()


def apply_all(
    database_url: str | None = None,
    directory: pathlib.Path | str = DEFAULT_MIGRATIONS_DIR,
    echo=print,
) -> int:
    """Apply every pending migration. Returns how many were applied."""
    migrations = discover(directory)
    if not migrations:
        echo(f"no migrations found in {directory}")
        return 0

    conn = _connect(database_url)
    try:
        # Serialize concurrent runners: without this, two simultaneous
        # invocations race on the same version and the loser dies on the
        # tracking-table PK (harmless but confusing). Session-scoped lock —
        # released automatically when the connection closes.
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (_ADVISORY_LOCK_KEY,))
        conn.commit()
        ensure_tracking(conn)
        applied = applied_versions(conn)
        for m in drifted(migrations, applied):
            echo(
                f"WARNING: {m.filename} changed on disk after being applied "
                "(checksum drift) — NOT re-running; history is append-only"
            )
        todo = pending(migrations, applied)
        if not todo:
            echo(f"up to date — {len(applied)} applied, nothing pending")
            return 0
        for m in todo:
            try:
                apply_migration(conn, m)
            except psycopg2.Error as exc:
                conn.rollback()
                # The DB message names the failing statement; it carries no
                # credentials (the DSN is never echoed).
                raise MigrationError(
                    f"{m.filename} failed and was rolled back: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            echo(f"applied {m.filename}")
        echo(f"done — {len(todo)} applied, {len(applied)} previously applied")
        return len(todo)
    finally:
        conn.close()


def status(
    database_url: str | None = None,
    directory: pathlib.Path | str = DEFAULT_MIGRATIONS_DIR,
    echo=print,
) -> int:
    """Print applied/pending/drift state. Returns the pending count.

    Strictly READ-ONLY — inspecting a database (even one with no tracking
    table yet) must not be the thing that creates the maestro schema.
    """
    migrations = discover(directory)
    applied = applied_state(database_url)

    drift = {m.version for m in drifted(migrations, applied)}
    todo = pending(migrations, applied)
    for m in migrations:
        if m.version in drift:
            state = "applied (CHECKSUM DRIFT)"
        elif m.version in applied:
            state = "applied"
        else:
            state = "pending"
        echo(f"{m.version}  {state:<24} {m.filename}")
    echo(f"{len(applied)} applied, {len(todo)} pending")
    return len(todo)


def _connect(database_url: str | None):
    url = _database_url(database_url)
    try:
        conn = psycopg2.connect(url)
        # Pin unqualified names to public. Historically migrations were
        # hand-applied via psql where no `maestro` schema existed yet, so
        # unqualified DDL (000's agent_registry) resolved to public. The runner
        # creates the maestro schema up front for its tracking table, and the
        # DB user is named `maestro` too — under the default search_path
        # ("$user", public) that would silently retarget unqualified DDL into
        # maestro.*, diverging from every hand-applied database.
        with conn.cursor() as cur:
            cur.execute("SET search_path TO public")
        conn.commit()
        return conn
    except psycopg2.Error as exc:
        # Type name only: an OperationalError on a malformed DSN can echo the
        # DSN — which may embed a password — back in its message.
        raise MigrationError(
            f"could not connect to the database ({type(exc).__name__}) — "
            "check DATABASE_URL / --database-url"
        ) from exc


# ── CLI ───────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m maestro.migrate",
        description=(
            "Apply pending infra/postgres/migrations/*.sql in version order, "
            "recording each in maestro.schema_migrations. Re-run = no-op."
        ),
        epilog=(
            "With no flags, applies everything pending. Safe on a database "
            "whose migrations were applied by hand: the chain is idempotent, "
            "so the first run re-executes it harmlessly and records versions."
        ),
    )
    parser.add_argument(
        "--status", action="store_true",
        help="show applied/pending migrations without changing anything",
    )
    parser.add_argument(
        "--dir", default=str(DEFAULT_MIGRATIONS_DIR), metavar="DIR",
        help="migrations directory (default: %(default)s)",
    )
    parser.add_argument(
        "--database-url", default=None, metavar="URL",
        help="connection URL (default: DATABASE_URL from env or infra/.env)",
    )
    args = parser.parse_args(argv)

    try:
        if args.status:
            status(args.database_url, args.dir)
        else:
            apply_all(args.database_url, args.dir)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
