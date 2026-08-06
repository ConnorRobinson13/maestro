"""Unit cover for the green-loop proof's SELF-PROVISIONING seam (#167).

The U-06 proof used to bind itself to one long-lived shared row — a Module
named "Maestro CI — Green Loop Proof" in the dev database. When a human
archived that row the registry loader (correctly) stopped building its agent,
so the failure the proof enqueued was never routed and the proof could never
pass again, on any checkout.

The fix is that the proof OWNS the fixtures it runs on: it provisions a Module
and a runnable under a per-run identity, proves the loop, and deletes both. The
functions below are that ownership, tested here without a database, a Windmill
or an LLM — the live end-to-end run stays in `test_green_loop_integration.py`.
"""

from __future__ import annotations

import contextlib
import importlib.util
import pathlib
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

_REPO = pathlib.Path(__file__).resolve().parents[2]


def _load_proof():
    """Import scripts/green_loop_proof.py by path (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(
        "green_loop_proof", _REPO / "scripts" / "green_loop_proof.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


proof = _load_proof()


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class _FakeCursor:
    def __init__(self, rowcount: int = 1, row: dict | None = None):
        self.rowcount = rowcount
        self._row = row

    def fetchone(self):
        return self._row


class _FakeSession:
    def __init__(self, db: _FakeDb):
        self._db = db

    def execute(self, sql, params=None):
        self._db.statements.append((" ".join(sql.split()), params))
        if self._db.raise_on_sql and self._db.raise_on_sql in sql:
            raise RuntimeError("database said no")
        return _FakeCursor(self._db.rowcount)


class _FakeDb:
    """Stand-in for `maestro.db` — records create_module + raw statements."""

    def __init__(self, module_row: dict | None = None, *, rowcount: int = 1):
        self.module_row = module_row or {
            "id": 5,
            "name": "m",
            "apply_zone": "green",
            "runnable_ref": "u/maestro_ci/green_loop_proof_abc123",
            "archived_at": None,
        }
        self.created: dict | None = None
        self.statements: list[tuple] = []
        self.rowcount = rowcount
        self.raise_on_sql: str | None = None

    def create_module(self, **kwargs):
        self.created = kwargs
        return dict(self.module_row)

    @contextlib.contextmanager
    def transaction(self):
        yield _FakeSession(self)


class _FakeWindmill:
    def __init__(self, *, raises: bool = False):
        self.deleted: list[str] = []
        self._raises = raises

    def delete(self, path: str) -> bool:
        self.deleted.append(path)
        if self._raises:
            raise httpx.ConnectError("windmill is gone")
        return True


@pytest.fixture()
def st():
    """A real Stages transcript — quiet enough to use in a unit test."""
    return proof.Stages()


def _sql(db: _FakeDb) -> str:
    return "\n".join(s for s, _ in db.statements)


# --------------------------------------------------------------------------- #
# Per-run identity
# --------------------------------------------------------------------------- #
class TestRunIdentity:
    def test_every_run_gets_its_own_module_name_path_and_job_prefix(self):
        a = proof.run_identity("aaa111")
        b = proof.run_identity("bbb222")
        assert a != b
        for field_a, field_b in zip(a, b, strict=True):
            assert field_a != field_b
            assert "aaa111" in field_a and "bbb222" in field_b

    def test_the_module_name_can_never_be_the_shared_legacy_row(self):
        """#167: the archived shared row is named without a run suffix. The
        proof must never resolve to it — `create_module` is idempotent on name,
        so colliding would silently hand back that archived row."""
        name, _path, _prefix = proof.run_identity("abc123")
        assert name != "Maestro CI — Green Loop Proof"
        assert name.startswith(proof.MODULE_NAME_PREFIX)

    def test_the_live_run_identity_is_wired_to_the_module_globals(self):
        name, path, prefix = proof.run_identity(proof.RUN_ID)
        assert proof.MODULE_NAME == name
        assert proof.JOB_PREFIX == prefix
        # PATH is the run's own unless an operator pointed the run at theirs
        # (GREEN_LOOP_PATH), which is the one thing teardown must not delete.
        assert proof.PATH == (proof._env_path_override() or path)


# --------------------------------------------------------------------------- #
# Provisioning
# --------------------------------------------------------------------------- #
class TestProvisionModule:
    def test_creates_a_green_windmill_module_for_the_run(self, st):
        db = _FakeDb()
        row = proof.provision_module(
            st, db, name="Proof (run abc123)", path="u/maestro_ci/green_loop_proof_abc123"
        )
        assert row["id"] == 5
        assert db.created == {
            "name": "Proof (run abc123)",
            "engine_adapter": "windmill",
            "runnable_ref": "u/maestro_ci/green_loop_proof_abc123",
            "composer_name": "GreenLoop",
            "apply_zone": "green",
            "compute_config": {"provider": "ollama"},
        }

    def test_refuses_an_archived_row(self, st):
        """The #167 failure mode, caught loudly at provisioning instead of as a
        240s timeout waiting for an agent that was never built."""
        db = _FakeDb({"id": 77, "apply_zone": "green", "runnable_ref": "p",
                      "archived_at": "2026-07-19T22:29:39Z"})
        with pytest.raises(proof.ProofError, match="archived"):
            proof.provision_module(st, db, name="n", path="p")

    def test_refuses_a_row_that_is_not_green(self, st):
        db = _FakeDb({"id": 9, "apply_zone": "yellow", "runnable_ref": "p",
                      "archived_at": None})
        with pytest.raises(proof.ProofError, match="apply_zone"):
            proof.provision_module(st, db, name="n", path="p")

    def test_refuses_a_row_pointing_at_a_different_runnable(self, st):
        db = _FakeDb({"id": 9, "apply_zone": "green", "runnable_ref": "other",
                      "archived_at": None})
        with pytest.raises(proof.ProofError, match="runnable_ref"):
            proof.provision_module(st, db, name="n", path="p")


# --------------------------------------------------------------------------- #
# Teardown
# --------------------------------------------------------------------------- #
class TestTeardown:
    def test_removes_the_module_its_queue_rows_and_the_runnable(self, st):
        db, wm = _FakeDb(), _FakeWindmill()
        proof.teardown(st, db, wm, module_id=5, module_name="Proof (run abc)",
                       job_prefix="green-loop-abc-", runnable_ref="u/x/gl_abc",
                       runnable_path="u/x/gl_abc")
        sql = _sql(db)
        assert "DELETE FROM maestro.failure_queue" in sql
        assert "DELETE FROM maestro.modules" in sql
        assert ("green-loop-abc-%", "u/x/gl_abc") in [p for _, p in db.statements]
        assert wm.deleted == ["u/x/gl_abc"]

    def test_deletes_only_the_row_it_provisioned(self, st):
        """Identity AND name — so a mis-set module_id can never delete someone
        else's Module out of the shared dev database."""
        db, wm = _FakeDb(), _FakeWindmill()
        proof.teardown(st, db, wm, module_id=5, module_name="Proof (run abc)",
                       job_prefix="green-loop-abc-", runnable_ref="u/x/gl_abc",
                       runnable_path=None)
        module_delete = [
            (s, p) for s, p in db.statements if "DELETE FROM maestro.modules" in s
        ]
        assert len(module_delete) == 1
        sql, params = module_delete[0]
        assert "id = %s" in sql and "name = %s" in sql
        assert params == (5, "Proof (run abc)")

    def test_leaves_a_runnable_it_did_not_create(self, st):
        db, wm = _FakeDb(), _FakeWindmill()
        proof.teardown(st, db, wm, module_id=5, module_name="n",
                       job_prefix="p-", runnable_ref="u/x/gl", runnable_path=None)
        assert wm.deleted == []
        assert "DELETE FROM maestro.modules" in _sql(db)

    def test_keep_flag_leaves_everything_in_place(self, st, monkeypatch):
        monkeypatch.setenv("GREEN_LOOP_KEEP", "1")
        db, wm = _FakeDb(), _FakeWindmill()
        proof.teardown(st, db, wm, module_id=5, module_name="n",
                       job_prefix="p-", runnable_ref="u/x/gl", runnable_path="u/x/gl")
        assert db.statements == []
        assert wm.deleted == []

    def test_is_best_effort_and_never_raises(self, st):
        """Teardown runs in a `finally` — an exception here would mask the real
        proof failure it is cleaning up after."""
        db, wm = _FakeDb(), _FakeWindmill(raises=True)
        db.raise_on_sql = "DELETE FROM maestro.failure_queue"
        proof.teardown(st, db, wm, module_id=5, module_name="n",
                       job_prefix="p-", runnable_ref="u/x/gl", runnable_path="u/x/gl")
        # The queue delete blew up, but the module delete still ran.
        assert "DELETE FROM maestro.modules" in _sql(db)

    def test_tolerates_never_having_provisioned_a_module(self, st):
        """The proof can fail before stage 2 — teardown still cleans the rest."""
        db, wm = _FakeDb(), _FakeWindmill()
        proof.teardown(st, db, wm, module_id=None, module_name="n",
                       job_prefix="p-", runnable_ref="u/x/gl", runnable_path="u/x/gl")
        assert "DELETE FROM maestro.modules" not in _sql(db)
        assert wm.deleted == ["u/x/gl"]


# --------------------------------------------------------------------------- #
# Stale-run sweep
# --------------------------------------------------------------------------- #
class TestSweepStaleRuns:
    def test_only_touches_rows_this_proof_names_and_only_when_old(self, st):
        db = _FakeDb()
        proof.sweep_stale_runs(st, db, older_than_hours=6)
        sql = _sql(db)
        params = [p for _, p in db.statements]
        assert "DELETE FROM maestro.modules" in sql
        assert "DELETE FROM maestro.failure_queue" in sql
        # Namespaced by the proof's own naming (both patterns derived from it,
        # never re-spelled), and age-bounded so a concurrent run is never swept.
        assert all(
            p[0] in (proof.MODULE_NAME_PREFIX + "%", proof.JOB_ID_NAMESPACE + "%")
            and p[1] == 6
            for p in params
        )
        # Both names come from the same constants the run identity is built
        # from, so a rename can never leave the sweep matching nothing.
        assert proof.JOB_PREFIX.startswith(proof.JOB_ID_NAMESPACE)
        assert proof.MODULE_NAME.startswith(proof.MODULE_NAME_PREFIX)
        assert "INTERVAL" in sql.upper()

    def test_never_matches_the_shared_legacy_module(self, st):
        db = _FakeDb()
        proof.sweep_stale_runs(st, db)
        like = [p[0] for _, p in db.statements if isinstance(p[0], str)]
        for pattern in like:
            if pattern.endswith("%") and pattern.startswith("Maestro"):
                # SQL LIKE: the shared row's name has no "(run " suffix, so the
                # prefix pattern cannot match it.
                assert not "Maestro CI — Green Loop Proof".startswith(pattern[:-1])

    def test_is_best_effort(self, st):
        db = _FakeDb()
        db.raise_on_sql = "DELETE"
        proof.sweep_stale_runs(st, db)  # must not raise


# --------------------------------------------------------------------------- #
# Re-seeding between attempts
# --------------------------------------------------------------------------- #
class _SeedWindmill:
    def __init__(self, content: str, seed_hash: str = "h1"):
        self.source = (content, seed_hash)
        self.writes: list[tuple] = []

    def get_source(self, path: str):
        return self.source

    def write(self, path: str, content: str, parent_hash: str | None = None) -> str:
        self.writes.append((path, content, parent_hash))
        self.source = (content, "h2")
        return "h2"


class TestReseedIfMoved:
    def test_leaves_an_untouched_baseline_alone(self, st):
        wm = _SeedWindmill(proof.BUGGY)
        assert proof.reseed_if_moved(st, wm, "u/x/gl", "h1") == "h1"
        assert wm.writes == []

    def test_puts_the_bug_back_when_someone_else_fixed_it(self, st):
        """The dev host on this database can run the loop on this Module too.
        Diagnosing already-correct code yields an empty diff (red), so a retry
        without re-seeding would fail identically every time."""
        wm = _SeedWindmill("def main():\n    return {'last': 30}\n")
        assert proof.reseed_if_moved(st, wm, "u/x/gl", "h1") == "h2"
        assert wm.writes == [("u/x/gl", proof.BUGGY, "h1")]


# --------------------------------------------------------------------------- #
# The co-resident dev host
# --------------------------------------------------------------------------- #
class TestReloadCoresidentHost:
    """The dev stack's own host drains the SAME failure_queue. If its registry
    predates this run's Module it claims the proof's failure, finds no route
    and drops it — so the proof asks it to reload before delivering."""

    def _serve(self, status: int):
        class _H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 — http.server's spelling
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):  # noqa: A002 — http.server's spelling
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    def test_reloads_the_registry_of_a_live_dev_host(self, st):
        srv, url = self._serve(200)
        try:
            assert proof.reload_coresident_host(st, url) is True
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_refusal_is_reported_but_not_fatal(self, st):
        """An authenticated or older dev host must not fail the proof — the
        redelivery loop already covers losing the claim race."""
        srv, url = self._serve(401)
        try:
            assert proof.reload_coresident_host(st, url) is False
        finally:
            srv.shutdown()
            srv.server_close()

    def test_no_dev_host_at_all_is_fine(self, st):
        assert proof.reload_coresident_host(
            st, f"http://127.0.0.1:{proof.free_port()}"
        ) is False


# --------------------------------------------------------------------------- #
# Waiting on the loop to close
# --------------------------------------------------------------------------- #
class _WaitDb:
    """The three reads the wait loop drives: events, proposals, queue status."""

    def __init__(self, proposal: dict, *, queue_status: str = "processing"):
        self._proposal = proposal
        self.queue_status = queue_status

    def list_events(self, _module_id, _kind, _limit):
        return [{"id": 42, "payload": {"job_id": "job-1"}}]

    def list_proposals(self, _module_id, _status, _limit):
        return [self._proposal]

    @contextlib.contextmanager
    def transaction(self):
        yield _QueueStatusSession(self.queue_status)


class _QueueStatusSession:
    def __init__(self, status: str):
        self._status = status

    def execute(self, _sql, _params=None):
        return _FakeCursor(1, {"status": self._status})


def _wait(st, db):
    return proof._await_applied_proposal(st, db, 7, "job-1", 5)


class TestAwaitAppliedProposal:
    def test_returns_the_applied_green_proposal(self, st):
        db = _WaitDb({"id": 1, "event_id": 42, "status": "applied", "impact": "green"})
        assert _wait(st, db)["id"] == 1

    def test_raises_on_a_non_green_draft_so_the_caller_can_retry(self, st):
        """A red/yellow proposal never auto-applies — waiting on it burns the
        whole budget for nothing. It is raised, not failed, because the local
        model's confidence varies and the proof re-draws the sample."""
        red = {"id": 2, "event_id": 42, "status": "pending", "impact": "red",
               "impact_reasons": ["low diagnosis confidence (<0.4)"], "diff": "-x\n+y"}
        db = _WaitDb(red)
        with pytest.raises(proof.NonGreenProposal) as e:
            _wait(st, db)
        assert e.value.proposal is red

    def test_reports_a_delivery_another_claimer_drained(self, st):
        """Our queue row gone 'handled' with no Watch event of ours means some
        other claimer on this shared database took it. Nothing was proven
        either way, so it is raised as retryable, not failed."""
        db = _WaitDb({"id": 3, "event_id": 42, "status": "pending", "impact": "green"},
                     queue_status="handled")
        db.list_events = lambda *a, **k: []  # our failure was never Watched
        with pytest.raises(proof.FailureNotDelivered) as e:
            _wait(st, db)
        assert e.value.job_id == "job-1"


# --------------------------------------------------------------------------- #
# Host port — the other piece of shared state a run must own
# --------------------------------------------------------------------------- #
class TestHostPort:
    def test_asks_the_kernel_for_a_port_instead_of_assuming_one(self):
        """Two concurrent proofs must not land on the same port: whoever came
        second would adopt the first one's host — a registry that has never
        heard of its Module — and wait out its whole budget."""
        a, b = proof.free_port(), proof.free_port()
        assert a != b
        for port in (a, b):
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))  # free means bindable

    def test_the_port_comes_from_the_kernel_not_a_well_known_number(self):
        """The old fixed 8088 is what let one run adopt another's host."""
        assert proof.free_port() != 8088
        assert proof.HOST.endswith(f":{proof.PORT}")

    def test_a_stranger_already_serving_the_port_is_detected_up_front(self):
        """Another host answering /health is a hard stop, not something to wait
        on for four minutes — which is exactly how #167's symptom looked."""
        class _Health(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 — http.server's spelling
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true, "agents": 1}')

            def log_message(self, format, *args):  # noqa: A002 — http.server's spelling
                pass  # keep the test output quiet

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            assert proof.ProofHost.port_is_taken(url) is True
        finally:
            srv.shutdown()
            srv.server_close()
        assert proof.ProofHost.port_is_taken(url) is False

    def test_a_port_nobody_is_serving_is_free(self):
        assert proof.ProofHost.port_is_taken(f"http://127.0.0.1:{proof.free_port()}") is False


# --------------------------------------------------------------------------- #
# Windmill.delete
# --------------------------------------------------------------------------- #
class TestWindmillDelete:
    def _wm(self, handler):
        wm = proof.Windmill("http://wm.test", "ws", "tok")
        wm._c = httpx.Client(
            base_url="http://wm.test/api/w/ws",
            transport=httpx.MockTransport(handler),
        )
        return wm

    def test_deletes_the_script_at_the_path(self):
        seen: list[httpx.Request] = []

        def handler(req):
            seen.append(req)
            return httpx.Response(200, text='"u/x/gl"')

        assert self._wm(handler).delete("u/x/gl") is True
        assert seen[0].method == "POST"
        assert seen[0].url.path == "/api/w/ws/scripts/delete/p/u/x/gl"

    def test_reports_false_when_the_script_is_already_gone(self):
        assert self._wm(lambda _req: httpx.Response(404)).delete("u/x/gl") is False
