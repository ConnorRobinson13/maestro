"""Make repo root importable, stub heavy live dependencies, and share the
recording connection pool the data-layer tests drive.

compute.py imports `from agents import llm` (the repo-root agents/llm.py). In
the test environment that import can fail if the orchestrator/agents/ subpackage
shadows the root namespace package. We stub agents.llm with a minimal fake so
unit tests never need a live Ollama or Claude key.
"""

import os
import re
import sys
import types
from pathlib import Path

import pytest

# repo root on the path FIRST
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _stub_agents_llm() -> None:
    """Inject a minimal stub of agents.llm into sys.modules.

    compute.py reads LOCAL_GENERAL, LOCAL_CODER, CLAUDE_CHEAP, CLAUDE_STRONG,
    OLLAMA_BASE and calls call_local / call_claude. All are replaced with
    lightweight fakes so the module imports cleanly without hitting the network.
    """
    from dataclasses import dataclass

    @dataclass
    class _LLMResult:
        text: str = ""
        model: str = "stub"
        cost_usd: float = 0.0
        input_tokens: int = 0
        output_tokens: int = 0
        duration_ms: int = 0

    stub = types.ModuleType("agents.llm")
    stub.LOCAL_GENERAL = "stub-general"
    stub.LOCAL_CODER = "stub-coder"
    stub.CLAUDE_CHEAP = "stub-claude-cheap"
    stub.CLAUDE_STRONG = "stub-claude-strong"
    stub.OLLAMA_BASE = "http://localhost:11434"
    stub.call_local = lambda **kw: _LLMResult(text=kw.get("user", ""))
    stub.call_claude = lambda **kw: _LLMResult(text=kw.get("user", ""))

    # Ensure the parent `agents` namespace is registered first so the submodule
    # assignment works whether or not agents/__init__.py exists at the root.
    if "agents" not in sys.modules:
        parent = types.ModuleType("agents")
        parent.__path__ = [str(Path(_REPO_ROOT) / "agents")]
        sys.modules["agents"] = parent

    sys.modules["agents.llm"] = stub
    # Also attach to the parent so `from agents import llm` resolves.
    sys.modules["agents"].llm = stub  # type: ignore[attr-defined]


_stub_agents_llm()


# ============================================================================ #
# The recording connection pool — one fake for every data-layer test file
# ============================================================================ #
# Every helper in `maestro.db` reaches Postgres through `maestro.db.pool`, so a
# pool whose connections record statements instead of executing them is enough
# to drive the whole data layer without a database. One copy lives here because
# three test files need it (the module/event/proposal batch, the memory/queue/
# cost batch, and the snapshot batch) and a fourth copy would be one too many.


class RecordingCursor:
    """Cursor stand-in: records what was executed, answers from canned state."""

    def __init__(self, conn):
        self._conn = conn

    @property
    def rowcount(self) -> int:
        """How many rows the last UPDATE claims to have moved — the queue's
        transitions read this to decide True/False."""
        return self._conn.rowcount

    def execute(self, sql, params=None):
        self._conn.statements.append((sql, params))

    def fetchone(self):
        return dict(self._conn.row) if self._conn.rows else None

    def fetchall(self):
        return [dict(self._conn.row)] if self._conn.rows else []

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RecordingConn:
    """psycopg2-connection stand-in: records lifecycle calls and statements."""

    def __init__(self, state: dict):
        self.closed = 0
        self.autocommit = False
        self._state = state
        self.statements: list[tuple] = []
        self.calls: list[str] = []

    @property
    def row(self) -> dict:
        return self._state["row"]

    @property
    def rows(self) -> bool:
        """Whether the canned row is there to be read at all — False is an
        empty table (no near-duplicate, no such id)."""
        return self._state["rows"]

    @property
    def rowcount(self) -> int:
        return self._state["rowcount"]

    def cursor(self, *args, **kwargs):
        return RecordingCursor(self)

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")
        self.closed = 1


@pytest.fixture()
def recording_pool(monkeypatch):
    """Build a real ConnectionPool whose connections are recorders.

    Returns a factory so each test module can name the canned row its helpers
    read off (`get_global_context` wants `content`, the memory reads want `sim`,
    the queue reads want `status` …). The pool's own logic is untouched — only
    `_connect` is replaced — and `get_pool` is redirected to it, so a helper
    that opens a unit of work of its own lands here too.
    """
    from maestro.db import pool as dbpool

    def _make(row: dict | None = None, size: int = 4):
        made: list[RecordingConn] = []
        # Shared and mutable, so a test can dictate what the database "says"
        # before the helper under test opens its connection: which row comes
        # back, whether any row comes back at all, and how many rows an UPDATE
        # moved.
        state = {"row": dict(row or {"id": 1}), "rows": True, "rowcount": 1}

        def _connect(url):
            conn = RecordingConn(state)
            made.append(conn)
            return conn

        monkeypatch.setattr(dbpool, "_connect", _connect)
        p = dbpool.ConnectionPool("postgresql://fake/db", size=size)
        p.made = made  # type: ignore[attr-defined]
        p.state = state  # type: ignore[attr-defined]
        monkeypatch.setattr(dbpool, "get_pool", lambda url=None: p)
        return p

    return _make


def norm_sql(sql: str) -> str:
    """Collapse the SQL's column alignment so an assertion can quote it plainly."""
    return re.sub(r"[ \t]+", " ", sql)


def statements_of(conn) -> list[tuple]:
    """Every (sql, params) executed on a connection, minus the liveness ping."""
    return [(norm_sql(s), p) for s, p in conn.statements if s.strip() != "SELECT 1"]


def sql_of(conn) -> str:
    """Every statement executed on a connection, as one blob."""
    return "\n".join(s for s, _ in statements_of(conn))


def params_of(conn) -> list:
    """The parameter tuple of every statement executed on a connection."""
    return [p for _, p in statements_of(conn)]


def pg_skip_reason() -> str:
    """Why the live-database tests cannot run, or "" when they can.

    Evaluated at import time by the `integration` classes that need Postgres:

        _PG_SKIP_REASON = pg_skip_reason()

        @pytest.mark.integration
        @pytest.mark.skipif(bool(_PG_SKIP_REASON), reason=_PG_SKIP_REASON)
    """
    import psycopg2

    from maestro.db import pool as dbpool

    try:
        dbpool._load_env()
        if not os.environ.get("DATABASE_URL"):
            return "DATABASE_URL is unset (copy infra/.env.example to infra/.env)"
        psycopg2.connect(os.environ["DATABASE_URL"]).close()
        return ""
    except Exception as exc:  # noqa: BLE001 — any trouble reaching it is a skip
        return (
            "Maestro Postgres unreachable (start infra: "
            f"docker compose -f infra/docker-compose.yml up -d) — {exc}"
        )
