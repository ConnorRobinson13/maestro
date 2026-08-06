"""maestro.schema_guard — is the database's schema the one this code expects?

The host used to boot happily against a database missing migrations: `/health`
answered 200 while every route touching a newer table 500'd, and a dogfood
session spent an afternoon chasing what looked like two code bugs. A green
`/health` is the thing an operator trusts, so it must not be able to coexist
with a schema mismatch.

This module compares the migration set the CODE ships
(``infra/postgres/migrations/*.sql``) against the versions the DATABASE records
in ``maestro.schema_migrations``, both read through :mod:`maestro.migrate`, and
turns the comparison into one of five states:

  ``ok``          every shipped migration is applied;
  ``behind``      the database is missing migrations this code needs — the
                  blocking case: routes will 500 on the missing columns;
  ``ahead``       the database records migrations this build does not ship —
                  usually a stale process running old code (incident cause #1);
  ``drift``       an applied migration's file changed on disk since;
  ``unavailable`` the database could not be read at all.

Enforcement is a separate decision from detection. ``check()`` reads
``MAESTRO_SCHEMA_GUARD``:

  ``strict`` (default) — raise :class:`SchemaMismatch` when the database is
      BEHIND, which aborts host startup. ``ahead``/``drift``/``unavailable``
      log loudly but still boot: refusing there would strand the operator with
      no host at all, and none of them means "the code's queries cannot run".
  ``warn``  — never refuse; log every non-ok state at ERROR.
  ``off``   — skip the check entirely (state reads as ``unchecked``).

The state is also surfaced on ``GET /health`` so the drift is visible without
reading logs. Read-only throughout: inspecting a database must never be the
thing that creates its schema.
"""

from __future__ import annotations

import logging
import os
import pathlib
from dataclasses import dataclass
from typing import Literal

import psycopg2

from maestro import migrate
from maestro.migrate import DEFAULT_MIGRATIONS_DIR, Migration

log = logging.getLogger(__name__)

GUARD_ENV = "MAESTRO_SCHEMA_GUARD"
Mode = Literal["strict", "warn", "off"]
MODES: tuple[Mode, ...] = ("strict", "warn", "off")
DEFAULT_MODE: Mode = "strict"

Status = Literal["ok", "behind", "ahead", "drift", "unavailable", "unchecked"]

# Statuses that mean "we know the schema matches" (or deliberately did not look).
_OK_STATUSES = ("ok", "unchecked")


class SchemaMismatch(RuntimeError):
    """The database schema is behind the code. Raised to refuse startup."""


@dataclass(frozen=True)
class SchemaState:
    """The outcome of one comparison — a headline plus everything it saw."""

    status: Status
    applied: str | None = None       # highest version recorded in the database
    expected: str | None = None      # highest version this code ships
    pending: tuple[str, ...] = ()    # shipped but never applied
    ahead: tuple[str, ...] = ()      # applied but not shipped by this code
    drifted: tuple[str, ...] = ()    # applied, but the file changed since
    detail: str = ""                 # one human sentence, safe to log or return

    @property
    def ok(self) -> bool:
        return self.status in _OK_STATUSES


UNCHECKED = SchemaState(
    status="unchecked",
    detail="schema version was not checked",
)


def _vnum(version: str) -> int:
    """Numeric sort key for a version string; unparseable sorts first."""
    try:
        return int(version)
    except ValueError:
        return -1


def _highest(versions) -> str | None:
    return max(versions, key=_vnum, default=None)


# ── the comparison (pure — no database) ──────────────────────────────────────

def evaluate(migrations: list[Migration], applied: dict[str, str]) -> SchemaState:
    """Compare a migration set against ``version -> checksum`` from the database.

    Precedence is deliberate: ``behind`` outranks everything because it is the
    only state that stops the code's own queries from running. The other
    findings still ride along on the returned state, so nothing is lost.
    """
    shipped = {m.version for m in migrations}
    pending = tuple(m.version for m in migrate.pending(migrations, applied))
    drifted = tuple(m.version for m in migrate.drifted(migrations, applied))
    ahead = tuple(sorted((v for v in applied if v not in shipped), key=_vnum))

    expected = _highest(shipped)
    applied_max = _highest(applied)

    if pending:
        status = "behind"
        detail = (
            f"database is BEHIND the code — {len(pending)} migration(s) never applied: "
            f"{', '.join(pending)} (apply them with `python -m maestro.migrate`)"
        )
    elif ahead:
        status = "ahead"
        detail = (
            f"database is AHEAD of the code — it records {len(ahead)} migration(s) this "
            f"build does not ship: {', '.join(ahead)} (this process is probably running "
            "stale code)"
        )
    elif drifted:
        status = "drift"
        detail = (
            f"{len(drifted)} applied migration(s) changed on disk since being applied: "
            f"{', '.join(drifted)} — the database may not match what the code assumes"
        )
    else:
        status = "ok"
        detail = (
            f"schema up to date — {len(applied)} migration(s) applied"
            + (f", highest {applied_max}" if applied_max else "")
        )

    return SchemaState(
        status=status,
        applied=applied_max,
        expected=expected,
        pending=pending,
        ahead=ahead,
        drifted=drifted,
        detail=detail,
    )


# ── the read (touches the database, read-only) ───────────────────────────────

def read_state(
    database_url: str | None = None,
    directory: pathlib.Path | str = DEFAULT_MIGRATIONS_DIR,
) -> SchemaState:
    """Read the database's schema state. Never raises — an unreadable database
    (or an unusable migrations directory) becomes ``unavailable``, because a
    guard that crashes on a transient DB blip is worse than the drift it looks
    for."""
    try:
        migrations = migrate.discover(directory)
    except migrate.MigrationError as exc:
        # A code-side authoring mistake (bad filename, duplicate version) or a
        # missing migrations directory — nothing to do with the database, so
        # say so rather than blaming the connection.
        return SchemaState(
            status="unavailable",
            detail=f"could not read this build's migration set: {exc}",
        )

    try:
        applied = migrate.applied_state(database_url)
    except migrate.MigrationError as exc:
        # The runner's messages are credential-free by construction (it never
        # echoes the DSN), so this is safe to log and to return over HTTP.
        return SchemaState(
            status="unavailable",
            detail=f"could not read the database's schema version: {exc}",
        )
    except psycopg2.Error as exc:
        # A connection that OPENS but whose read fails (revoked privileges, a
        # server shutting down mid-query). MigrationError covers only the
        # connect step, and an escape here would abort startup even in `warn`.
        return SchemaState(
            status="unavailable",
            detail=(
                "could not read the database's schema version: "
                f"{type(exc).__name__}"
            ),
        )
    return evaluate(migrations, applied)


# ── enforcement ──────────────────────────────────────────────────────────────

def _resolve_mode(mode: str | None) -> Mode:
    resolved = (mode or os.environ.get(GUARD_ENV) or DEFAULT_MODE).strip().lower()
    for known in MODES:
        if resolved == known:
            return known
    log.warning(
        "[schema] %s=%r is not one of %s — falling back to %r",
        GUARD_ENV, resolved, ", ".join(MODES), DEFAULT_MODE,
    )
    return DEFAULT_MODE


def check(
    mode: str | None = None,
    *,
    database_url: str | None = None,
    directory: pathlib.Path | str = DEFAULT_MIGRATIONS_DIR,
) -> SchemaState:
    """Read the schema state, log it, and enforce the configured mode.

    Returns the state. Raises :class:`SchemaMismatch` only in ``strict`` mode
    against a database that is BEHIND the code — that exception is what refuses
    host startup.
    """
    resolved = _resolve_mode(mode)
    if resolved == "off":
        log.warning(
            "[schema] version guard DISABLED (%s=off) — a schema mismatch will not be "
            "detected and /health will not report one", GUARD_ENV,
        )
        return UNCHECKED

    state = read_state(database_url=database_url, directory=directory)
    if state.ok:
        log.info("[schema] %s", state.detail)
        return state

    # Loud, banner-shaped: this is the message that should end an "everything's
    # down" debugging session in ten seconds rather than an afternoon.
    log.error("=" * 72)
    log.error("[schema] SCHEMA MISMATCH — %s", state.detail)
    log.error(
        "[schema] code expects %s, database has %s",
        state.expected or "(no migrations)", state.applied or "(nothing applied)",
    )
    log.error("=" * 72)

    if resolved == "strict" and state.status == "behind":
        raise SchemaMismatch(state.detail)
    return state
