#!/usr/bin/env python3
"""U-06 — prove the GREEN auto-apply loop end-to-end against a LIVE local Windmill.

This is the thesis proof for Maestro: a real failure on a green-zoned Module is
ingested, diagnosed and fixed *autonomously* — the fix is written to the live
engine with no human approval — and can then be rolled back to the seeded source.

The loop proven here (DESIGN.md §11, ROADMAP U-06), every stage asserted:

    seed buggy runnable in Windmill   (write_source against live engine)
      -> provision a green Module row for it
      -> induce a REAL failure         (execute the seeded source, capture the error)
      -> failure reaches the host      (POST /module/failure webhook -> failure_queue)
      -> drainer Watch->Diagnose->Propose  (real Ollama coder model)
      -> impact classifies GREEN
      -> AUTO-APPLIES via the Windmill API  (no approval — green ceiling)
      -> the runnable now succeeds      (runtime check on the live-fetched source)
      -> rollback                        (restore the seeded source live)
      -> source restored                 (verify live source == seeded buggy)

Self-provisioning: the proof OWNS every fixture it runs on. Each run mints a
run id and creates its own Windmill runnable, its own green Module row and its
own failure_queue rows under that id, then deletes all three on the way out
(pass GREEN_LOOP_KEEP=1 to leave them behind for post-mortem). It therefore
depends on NO pre-existing database row and passes on a fresh checkout — which
is the point: the proof used to bind to one long-lived shared Module, and when
a human archived that row the registry stopped building its agent and the proof
could never pass again (#167). Concurrent runs never collide, and rows orphaned
by a killed run are swept on the next run.

Sharing the queue with the dev host
-----------------------------------
What a run cannot own is the `failure_queue` table: every process pointed at
the database claims from it, and the dev stack runs a Maestro host of its own
(`infra/docker-compose.yml`, :8002) that has been up far longer than this run.
A claimer whose registry predates this run's Module finds no route and drops
the row, and the delivery is simply lost. So the proof reloads that host's
registry after provisioning (`reload_coresident_host`) — whoever wins the claim
then has an agent for the Module — and if a delivery is lost anyway it says so
and redelivers under a new job id rather than waiting out its budget.

Environment executor note
-------------------------
The "runnable succeeds / fails" runtime checks run the *exact source fetched
back from live Windmill*. They prefer Windmill's own executor; if this Windmill
deployment cannot execute the script (e.g. NATIVE_MODE workers that cannot run
python3 dependency jobs), the check transparently falls back to executing that
same live source in a local interpreter and says so in the transcript. Every
Maestro<->Windmill API interaction (read, auto-apply write, version chain,
rollback write) is always against the live engine.

Env (defaults in parentheses):
  WINDMILL_BASE_URL   (http://localhost:8000)
  WINDMILL_WORKSPACE  (ironman)
  WINDMILL_TOKEN      REQUIRED — mint with:  wmill user create-token
  DATABASE_URL        (falls back to the maestro compose DSN on localhost:5432)
  GREEN_LOOP_RUN_ID   (random hex)   — names this run's Module/runnable/job ids
  GREEN_LOOP_PATH     (u/maestro_ci/green_loop_proof_<run id>) — reusing an
                      existing runnable this way opts OUT of deleting it
  GREEN_LOOP_KEEP     (unset)  — 1/true to skip teardown (post-mortem)
  GREEN_LOOP_PORT     (a free port)  — port the proof host binds
  GREEN_LOOP_HOST_LOG_LEVEL (WARNING) — log level for the proof's host subprocess
  GREEN_LOOP_ATTEMPTS (3)  — loop runs allowed before a non-green draft fails
  GREEN_LOOP_ATTEMPT_TIMEOUT_S (240) / GREEN_LOOP_BUDGET_S (480) — per-attempt
                      and total ceilings on the drainer+LLM wait
  OLLAMA_BASE         (http://localhost:11434)

Run:   WINDMILL_TOKEN=... python scripts/green_loop_proof.py
Exit:  0 on full success, non-zero on the first failed transition.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import NoReturn

import httpx
import psycopg2.extras

_REPO = pathlib.Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
# Compose DSN (also hardcoded in orchestrator/tests as the live-DB default).
_DEFAULT_DSN = (
    "postgresql://maestro:4d0ece4e37af0605001ae74291d906a6837c801e827f9c9d"
    "@localhost:5432/maestro"
)


def _resolve_database_url() -> str:
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    # The worktree has no infra/.env; fall back to the main checkout's, then DSN.
    for env_file in (_REPO / "infra" / ".env",
                     _REPO.parents[2] / "infra" / ".env"):
        try:
            for line in env_file.read_text().splitlines():
                if line.startswith("DATABASE_URL="):
                    return line.partition("=")[2].strip()
        except OSError:
            continue
    return _DEFAULT_DSN


WM_BASE = os.environ.get("WINDMILL_BASE_URL", "http://localhost:8000").rstrip("/")
WM_WS = os.environ.get("WINDMILL_WORKSPACE", "ironman")
WM_TOKEN = os.environ.get("WINDMILL_TOKEN", "")


def free_port() -> int:
    """An unused loopback port, asked of the kernel rather than assumed.

    The proof used to bind a fixed 8088. A second proof (or any other host) on
    the same machine then answered the readiness probe, the run adopted THAT
    host — whose registry knows nothing of this run's Module — and the proof
    spent its whole budget waiting for a proposal that host was never going to
    draft. The port is machine-wide shared state; like the Module row, the run
    now gets its own.
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


PORT = int(os.environ.get("GREEN_LOOP_PORT") or 0) or free_port()
HOST = f"http://127.0.0.1:{PORT}"

# Every fixture this run creates is named from one run id, so a run owns its
# rows unambiguously: it can delete exactly what it made, two runs never
# collide, and nothing it touches predates it. The name prefix is the proof's
# namespace — it deliberately does NOT match the old shared row ("Maestro CI —
# Green Loop Proof", now archived), because `create_module` is idempotent on
# name and colliding with it would silently hand back that archived, agentless
# row (#167).
MODULE_NAME_PREFIX = "Maestro CI — Green Loop Proof (run "
JOB_ID_NAMESPACE = "green-loop-"
RUN_ID = os.environ.get("GREEN_LOOP_RUN_ID") or uuid.uuid4().hex[:8]


def run_identity(run_id: str) -> tuple[str, str, str]:
    """(module name, runnable path, failure-queue job-id prefix) for one run."""
    return (
        f"{MODULE_NAME_PREFIX}{run_id})",
        f"u/maestro_ci/green_loop_proof_{run_id}",
        f"{JOB_ID_NAMESPACE}{run_id}-",
    )


def _env_path_override() -> str | None:
    """An operator-supplied runnable path, if any. Supplying one means the
    runnable is theirs, not ours, so teardown leaves it alone."""
    return os.environ.get("GREEN_LOOP_PATH") or None


def _keep_fixtures() -> bool:
    """GREEN_LOOP_KEEP=1 — skip teardown so a failed run can be inspected."""
    return os.environ.get("GREEN_LOOP_KEEP", "").strip().lower() in ("1", "true", "yes")


MODULE_NAME, _DEFAULT_PATH, JOB_PREFIX = run_identity(RUN_ID)
PATH = _env_path_override() or _DEFAULT_PATH

# The seeded bug: an off-by-one index. Deterministically raises IndexError, and
# the fix is trivially derivable, body-only, adds no new call-identifiers, no
# imports, no signature change -> the impact classifier reaches GREEN and a
# green-ceiling Module auto-applies it. `main` takes no args so the runtime
# check needs no engine-specific argument wiring.
BUGGY = (
    "def main():\n"
    "    items = [10, 20, 30]\n"
    "    # return the last item of the list\n"
    '    return {"last": items[3]}\n'
)
# Expected correct behaviour after the fix (items[2] or items[-1] -> 30). Used
# only to assert runtime CORRECTNESS of whatever fix the LLM produces, never to
# constrain the LLM's exact text.
EXPECT_RESULT = {"last": 30}
EXPECT_ERROR_TYPE = "IndexError"

# How many times the proof will run the loop before calling a non-green draft a
# failure, how long one attempt may take, and the ceiling on all of them.
# One warm attempt is ~10-15s; the first can be ~90s while the 14B model loads.
LOOP_ATTEMPTS = int(os.environ.get("GREEN_LOOP_ATTEMPTS", "3"))
ATTEMPT_TIMEOUT_S = float(os.environ.get("GREEN_LOOP_ATTEMPT_TIMEOUT_S", "240"))
LOOP_BUDGET_S = float(os.environ.get("GREEN_LOOP_BUDGET_S", "480"))
# Below this much budget left, another attempt cannot say anything meaningful.
MIN_ATTEMPT_S = 20.0


# --------------------------------------------------------------------------- #
# Transcript / staging
# --------------------------------------------------------------------------- #
class ProofError(Exception):
    """A transition assertion failed — the loop is not proven."""


class NonGreenProposal(Exception):
    """The drafted fix was classified non-green, so it will never auto-apply.

    Not (necessarily) a failed proof: the gate holding a low-confidence
    diagnosis is correct behaviour, and the local model's confidence varies run
    to run. The caller re-runs the loop a bounded number of times before
    calling it a failure.
    """

    def __init__(self, proposal: dict):
        super().__init__(f"proposal {proposal.get('id')} impact={proposal.get('impact')}")
        self.proposal = proposal


class FailureNotDelivered(Exception):
    """The enqueued failure was drained by someone other than our agent.

    `maestro.failure_queue` is shared by every process pointed at the database
    — a second host, or the suite's own live-DB claim tests. A claimer whose
    registry has no agent for this run's Module drops the row as unrouted, and
    the delivery is simply lost: nothing about the loop was proven either way,
    so the caller redelivers under a new job id.
    """

    def __init__(self, job_id: str):
        super().__init__(f"failure {job_id} was drained by another claimer")
        self.job_id = job_id


class Stages:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self._t0 = time.time()

    def _emit(self, text: str) -> None:
        print(text, flush=True)
        self.lines.append(text)

    def stage(self, n: str, title: str) -> None:
        self._emit(f"\n=== STAGE {n}: {title} ===")

    def ok(self, msg: str) -> None:
        self._emit(f"  [PASS] {msg}")

    def info(self, msg: str) -> None:
        self._emit(f"  [info] {msg}")

    def fail(self, msg: str) -> NoReturn:
        self._emit(f"  [FAIL] {msg}")
        raise ProofError(msg)

    def check(self, cond: bool, ok_msg: str, fail_msg: str) -> None:
        if cond:
            self.ok(ok_msg)
        else:
            self.fail(fail_msg)


# --------------------------------------------------------------------------- #
# Windmill REST (sync)
# --------------------------------------------------------------------------- #
class Windmill:
    def __init__(self, base: str, workspace: str, token: str) -> None:
        self._c = httpx.Client(
            base_url=f"{base}/api/w/{workspace}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )

    def close(self) -> None:
        self._c.close()

    def get_source(self, path: str) -> tuple[str, str] | None:
        """Return (content, hash) for the live script, or None if it doesn't exist."""
        r = self._c.get(f"/scripts/get/p/{path}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        j = r.json()
        return j.get("content", ""), str(j.get("hash"))

    def write(self, path: str, content: str, parent_hash: str | None = None) -> str:
        """Create a new script version; returns the new hash. parent_hash chains it."""
        body: dict = {
            "path": path,
            "content": content,
            "language": "python3",
            "summary": "maestro green-loop proof",
            "description": "",
        }
        if parent_hash:
            body["parent_hash"] = parent_hash
        r = self._c.post("/scripts/create", json=body)
        r.raise_for_status()
        return r.text.strip().strip('"')

    def delete(self, path: str) -> bool:
        """Permanently remove the script (and its version chain) at `path`.

        Teardown for a runnable this proof created. Returns False when it was
        already gone (404) — deleting twice is not an error.
        """
        r = self._c.post(f"/scripts/delete/p/{path}")
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True

    def try_execute(self, path: str, budget_s: float = 12.0) -> tuple[str, object]:
        """Attempt to run the script on Windmill's OWN executor (bounded).

        Returns ("ok", result) | ("fail", error_str) | ("unavailable", reason).
        "unavailable" means this Windmill cannot execute the job in-budget (e.g.
        NATIVE_MODE workers cannot run python3) — the caller falls back to a
        local runtime check on the same source.
        """
        try:
            r = self._c.post(f"/jobs/run/p/{path}", json={})
            if r.status_code >= 400:
                return "unavailable", f"run rejected: HTTP {r.status_code}"
            job_id = r.text.strip().strip('"')
        except httpx.HTTPError as e:
            return "unavailable", f"run error: {type(e).__name__}"
        deadline = time.time() + budget_s
        while time.time() < deadline:
            g = self._c.get(f"/jobs_u/completed/get/{job_id}")
            if g.status_code == 200:
                j = g.json()
                if j.get("success") is True:
                    return "ok", j.get("result")
                err = j.get("result")
                return "fail", json.dumps(err) if err is not None else "job failed"
            time.sleep(1.0)
        return "unavailable", "job did not complete in budget (executor stalled)"


# --------------------------------------------------------------------------- #
# Local runtime check (executes the exact live source in-process)
# --------------------------------------------------------------------------- #
def _exec_main(source: str) -> tuple[bool, object, str]:
    ns: dict = {}
    try:
        exec(compile(source, "<runnable>", "exec"), ns)  # noqa: S102 — proving the runnable runs
        return True, ns["main"](), ""
    except Exception as e:  # noqa: BLE001 — we WANT to observe the runtime error
        return False, None, f"{type(e).__name__}: {e}"


def runtime_check(
    st: Stages, wm: Windmill, path: str, source: str, *, expect_success: bool,
) -> None:
    """Assert the runnable's runtime behaviour, using Windmill if it can execute,
    else a local interpreter on the same live source (documented fallback)."""
    mode, payload = wm.try_execute(path)
    if mode == "unavailable":
        st.info(f"Windmill executor unavailable ({payload}); "
                f"running the live source in a local interpreter")
        ok, result, err = _exec_main(source)
        via = "local interpreter (on live Windmill source)"
    else:
        ok = mode == "ok"
        result, err = (payload, "") if ok else (None, str(payload))
        via = "Windmill executor"
    if expect_success:
        st.check(
            ok and result == EXPECT_RESULT,
            f"runnable SUCCEEDS via {via}: main() -> {result!r}",
            f"expected success -> {EXPECT_RESULT!r} via {via}, got ok={ok} "
            f"result={result!r} err={err!r}",
        )
    else:
        st.check(
            (not ok) and EXPECT_ERROR_TYPE in err,
            f"runnable FAILS via {via} as expected: {err}",
            f"expected an {EXPECT_ERROR_TYPE} via {via}, got ok={ok} "
            f"result={result!r} err={err!r}",
        )


# --------------------------------------------------------------------------- #
# Host subprocess
# --------------------------------------------------------------------------- #
class ProofHost:
    """Runs the real Maestro host (orchestrator.host.main:app) on PORT."""

    def __init__(self, env: dict, log_path: pathlib.Path) -> None:
        self._env = env
        self._log = log_path
        self._proc: subprocess.Popen | None = None

    @staticmethod
    def port_is_taken(url: str = HOST) -> bool:
        """Is something ALREADY serving on our port? If so this run must not
        start — adopting a stranger's host is how a 4-minute mystery timeout
        happens instead of an instant, honest error."""
        try:
            httpx.get(f"{url}/health", timeout=1.5)
        except httpx.HTTPError:
            return False
        return True

    def start(self, st: Stages) -> None:
        if self.port_is_taken():
            st.fail(f"something is already serving :{PORT} — this proof needs a host "
                    f"of its own (unset GREEN_LOOP_PORT to take a free one)")
        self._logf = self._log.open("w")
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "orchestrator.host.main:app",
             "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
            cwd=str(_REPO), env=self._env,
            stdout=self._logf, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 40
        while time.time() < deadline:
            if self._proc.poll() is not None:
                st.fail(f"host exited early (rc={self._proc.returncode}); see {self._log}")
            with contextlib.suppress(httpx.HTTPError):
                r = httpx.get(f"{HOST}/health", timeout=2.0)
                if r.status_code == 200:
                    st.ok(f"host up on :{PORT} — {r.json()}")
                    return
            time.sleep(0.5)
        st.fail(f"host did not become healthy in time; see {self._log}")

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=10)
            if self._proc.poll() is None:
                self._proc.kill()
        with contextlib.suppress(Exception):
            self._logf.close()


# --------------------------------------------------------------------------- #
# The proof
# --------------------------------------------------------------------------- #
def run_proof() -> int:
    st = Stages()
    st._emit("MAESTRO U-06 — GREEN AUTO-APPLY LOOP PROOF")
    st._emit(f"windmill={WM_BASE} workspace={WM_WS} path={PATH} host=:{PORT}")

    if not WM_TOKEN:
        st.fail("WINDMILL_TOKEN is required — mint one with: wmill user create-token")

    os.environ["DATABASE_URL"] = _resolve_database_url()
    import maestro.db as mdb  # imported AFTER DATABASE_URL is set

    wm = Windmill(WM_BASE, WM_WS, WM_TOKEN)
    host: ProofHost | None = None
    module_id: int | None = None
    # Set once we create the runnable ourselves — an operator-supplied
    # GREEN_LOOP_PATH is theirs to keep, so teardown never deletes it.
    our_runnable: str | None = None
    try:
        # -- STAGE 1: seed the buggy runnable live in Windmill ---------------- #
        st.stage("1", "seed buggy runnable in live Windmill (write_source)")
        existing = wm.get_source(PATH)
        if existing is None:
            seed_hash = wm.write(PATH, BUGGY)
            our_runnable = PATH
            st.ok(f"created {PATH} @ {seed_hash}")
        elif existing[0] == BUGGY:
            seed_hash = existing[1]
            st.ok(f"{PATH} already at buggy baseline @ {seed_hash}")
        else:
            seed_hash = wm.write(PATH, BUGGY, parent_hash=existing[1])
            st.ok(f"reset {PATH} to buggy baseline @ {seed_hash} (was {existing[1]})")
        live = wm.get_source(PATH)
        st.check(live is not None and live[0] == BUGGY,
                 "live source == seeded buggy source",
                 "live source does not match seeded buggy source")
        assert live is not None  # narrowed: st.check raises on failure
        seed_hash = live[1]

        # Quiesce the poll backstop for the proof window (see
        # _insert_poll_marker): the webhook is the Watch path under test, and a
        # poll tick would otherwise ingest this very write's dependency-job
        # failure and send the agent round an extra, unrequested loop.
        sweep_stale_runs(st, mdb)
        marker_id = _insert_poll_marker(mdb)
        st.info(f"poll cursor parked ahead of the run (failure_queue marker id="
                f"{marker_id}) — the startup poll tick ingests nothing")

        # -- STAGE 2: provision this run's GREEN Module ---------------------- #
        st.stage("2", "provision a green-zoned Module for the runnable")
        module = provision_module(st, mdb, name=MODULE_NAME, path=PATH)
        module_id = module["id"]
        reload_coresident_host(st)

        # -- STAGE 3: induce a REAL failure ---------------------------------- #
        st.stage("3", "induce a real failure by executing the seeded runnable")
        ok, _res, err = _exec_main(BUGGY)
        st.check((not ok) and EXPECT_ERROR_TYPE in err,
                 f"seeded runnable raises a real error: {err}",
                 f"seeded runnable did not raise {EXPECT_ERROR_TYPE}: ok={ok} err={err}")
        real_error = err

        # -- STAGE 4: start the host, deliver the failure via webhook -------- #
        st.stage("4", "start host + deliver failure via POST /module/failure")
        log_path = pathlib.Path(
            os.environ.get("GREEN_LOOP_HOST_LOG")
            or f"/tmp/green_loop_host_{RUN_ID}.log")
        host = ProofHost(_host_env(), log_path)
        host.start(st)

        # -- STAGE 5: drainer handles -> GREEN proposal -> AUTO-APPLIED ------ #
        # Each attempt is one whole loop: a fresh failure in, a drafted fix out.
        # A retry is not "run it until it works" — a non-green verdict on a
        # drafted fix is the governance gate doing its job (the local 14B model
        # sometimes returns a diagnosis under the confidence floor, and a
        # low-confidence diagnosis is red BY DESIGN). What the proof asserts is
        # that the loop CAN close autonomously, so it re-draws that sample a
        # bounded number of times and says so in the transcript.
        st.stage("5", "drainer Watch->Diagnose->Propose->GREEN->auto-apply")
        deadline = time.time() + LOOP_BUDGET_S
        prop = None
        job_id = ""
        last_reason = ""
        for attempt in range(1, LOOP_ATTEMPTS + 1):
            # Never open an attempt the budget cannot pay for — a 3-second wait
            # reported as "no proposal within 3s" reads like a stalled LLM when
            # what actually ran out was the ceiling on all the attempts.
            if deadline - time.time() < MIN_ATTEMPT_S:
                st.fail(f"the {LOOP_BUDGET_S:.0f}s budget for the whole loop ran out "
                        f"after {attempt - 1} attempt(s){last_reason}")
            job_id = f"{JOB_PREFIX}{uuid.uuid4().hex[:12]}"
            payload = {
                "path": PATH,
                "job_id": job_id,
                "error": {"message": real_error},
                "started_at": datetime.now(UTC).isoformat(),
                "workspace_id": WM_WS,
                "module_id": module_id,
            }
            r = httpx.post(f"{HOST}/module/failure", json=payload, timeout=10.0)
            st.check(r.status_code == 202 and r.json().get("queued") is True,
                     f"failure ENQUEUED (202): {r.json()}",
                     f"webhook did not enqueue: HTTP {r.status_code} {r.text}")
            st.info(f"attempt {attempt}/{LOOP_ATTEMPTS}: waiting for the drainer "
                    f"+ local LLM (diagnose then draft the fix)...")
            try:
                prop = _await_applied_proposal(
                    st, mdb, module["id"], job_id,
                    timeout_s=min(ATTEMPT_TIMEOUT_S, deadline - time.time()),
                )
                break
            except NonGreenProposal as e:
                last = e.proposal
                if attempt == LOOP_ATTEMPTS or time.time() >= deadline:
                    st.fail(f"proposal {last['id']} was classified impact="
                            f"{last['impact']} (reasons={last.get('impact_reasons')}) "
                            f"on the final attempt, so it waits for a human and will "
                            f"never auto-apply. The fix the local model drafted:\n"
                            f"{_indent(last.get('diff') or '')}")
                last_reason = (f"; the last drafted fix was impact={last['impact']} "
                               f"({last.get('impact_reasons')})")
                st.info(f"attempt {attempt} drafted a non-green fix (impact="
                        f"{last['impact']}, reasons={last.get('impact_reasons')}) — "
                        f"the gate is right to hold it; re-running the loop")
                seed_hash = reseed_if_moved(st, wm, PATH, seed_hash)
            except FailureNotDelivered:
                if attempt == LOOP_ATTEMPTS or time.time() >= deadline:
                    st.fail(f"every delivery ({LOOP_ATTEMPTS}) was drained by another "
                            f"claimer before this run's agent saw it — the failure "
                            f"queue is shared. Run the proof with no other Maestro "
                            f"host up and no concurrent live-DB test session.")
                last_reason = "; the last delivery was drained by another claimer"
                st.info(f"attempt {attempt}'s failure was drained by another claimer "
                        f"on this shared queue before our agent saw it (nothing was "
                        f"proven either way); redelivering")
                seed_hash = reseed_if_moved(st, wm, PATH, seed_hash)
        assert prop is not None  # narrowed: the loop returns a proposal or fails

        st.check(prop["impact"] == "green",
                 f"proposal {prop['id']} classified impact=GREEN "
                 f"(reasons={prop.get('impact_reasons')})",
                 f"proposal {prop['id']} impact={prop['impact']} — NOT green")
        st.check(prop["status"] == "applied",
                 f"proposal {prop['id']} AUTO-APPLIED with no approval "
                 f"(applied_version={prop.get('applied_version')})",
                 f"proposal {prop['id']} status={prop['status']} — not auto-applied")
        _assert_queue_handled(st, mdb, job_id)

        # -- STAGE 6: the auto-apply landed live in Windmill ----------------- #
        st.stage("6", "verify the fix landed live via the Windmill API")
        after = wm.get_source(PATH)
        applied_ver = prop.get("applied_version")
        st.check(after is not None and after[0] == prop["new_content"],
                 "live Windmill source == the proposal's fixed content",
                 "live source does not match the applied fix")
        assert after is not None  # narrowed: st.check raises on failure
        st.check(after[1] != seed_hash,
                 f"live version advanced past the seed ({seed_hash} -> {after[1]})",
                 f"live version did not advance from seed {seed_hash}")
        if applied_ver:
            st.check(str(after[1]) == str(applied_ver),
                     f"live version == recorded applied_version ({applied_ver})",
                     f"live version {after[1]} != applied_version {applied_ver}")
        st.info(f"applied diff:\n{_indent(prop['diff'])}")

        # -- STAGE 7: the runnable now SUCCEEDS ------------------------------ #
        st.stage("7", "verify the runnable now succeeds")
        runtime_check(st, wm, PATH, after[0], expect_success=True)

        # -- STAGE 8: rollback restores the seeded source -------------------- #
        st.stage("8", "rollback restores the seeded source (live write)")
        rb = _rollback(st, prop["id"])
        st.check(rb.status_code == 200 and rb.json().get("status") == "applied",
                 f"rollback applied: {rb.json()}",
                 f"rollback failed: HTTP {rb.status_code} {rb.text}")
        restored = wm.get_source(PATH)
        st.check(restored is not None and restored[0] == BUGGY,
                 "live Windmill source restored to the seeded buggy source",
                 "live source was NOT restored to the seeded buggy source")
        assert restored is not None  # narrowed: st.check raises on failure
        st.check(restored[1] != after[1],
                 f"rollback wrote a new version ({after[1]} -> {restored[1]})",
                 "rollback did not advance the version")

        # -- STAGE 9: restored runnable fails again -------------------------- #
        st.stage("9", "verify the restored runnable fails again (true restore)")
        runtime_check(st, wm, PATH, restored[0], expect_success=False)

        st._emit(f"\nGREEN LOOP PROVEN — all stages passed in "
                 f"{time.time() - st._t0:.0f}s.")
        return 0
    except ProofError:
        st._emit(f"\nPROOF FAILED after {time.time() - st._t0:.0f}s.")
        return 1
    except Exception as e:  # noqa: BLE001 — surface any unexpected failure with context
        st._emit(f"\n[ERROR] unexpected: {type(e).__name__}: {e}")
        return 2
    finally:
        # Stop the host FIRST: the drainer must not be alive while the rows it
        # works on are deleted underneath it.
        if host is not None:
            host.stop()
        with contextlib.suppress(Exception):
            st.stage("teardown", "delete this run's Module, queue rows and runnable")
            teardown(st, mdb, wm, module_id=module_id, module_name=MODULE_NAME,
                     job_prefix=JOB_PREFIX, runnable_ref=PATH,
                     runnable_path=our_runnable)
            if not _keep_fixtures():
                reload_coresident_host(st)
        wm.close()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _host_env() -> dict:
    env = dict(os.environ)
    env["WINDMILL_BASE_URL"] = WM_BASE
    env["WINDMILL_WORKSPACE"] = WM_WS
    env["WINDMILL_TOKEN"] = WM_TOKEN
    env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    env.setdefault("OLLAMA_BASE", os.environ.get("OLLAMA_BASE", "http://localhost:11434"))
    # Silence the poll backstop for the short proof window: the webhook is the
    # path under test, and a live poll would enqueue unrelated stale failures.
    env["WATCH_POLL_INTERVAL_S"] = "3600"
    env["MAESTRO_DRAINER_INTERVAL_S"] = "1"
    env["LOG_LEVEL"] = os.environ.get("GREEN_LOOP_HOST_LOG_LEVEL", "WARNING")
    return env


def reload_coresident_host(st, url: str = "") -> bool:
    """Tell the long-running dev host on this database to reload its registry.

    `infra/docker-compose.yml` runs one (`orchestrator`, :8002) and it has been
    up since long before this run. Every host pointed at the database claims
    from the SAME `maestro.failure_queue`, and a claimer whose registry predates
    this run's Module finds no route for it: it drops the row as unrouted and
    the delivery vanishes, leaving the proof waiting on a loop that will never
    run. Whoever wins the claim must therefore know the Module — so we make the
    same `POST /admin/reload` call the console makes when a Module is added
    (and again after teardown, so the deleted Module drops back out).

    Best-effort by design: no dev host, an authenticated one, or an old build
    without the route are all fine — the proof still runs, it just has to win
    the claim race, which the retry loop already covers.
    """
    url = (url or os.environ.get("MAESTRO_HOST_URL")
           or "http://localhost:8002").rstrip("/")
    try:
        r = httpx.post(f"{url}/admin/reload", timeout=10.0)
    except httpx.HTTPError as e:
        st.info(f"no co-resident host reachable at {url} ({type(e).__name__}) — "
                f"nothing else should be claiming from the queue")
        return False
    if r.status_code != 200:
        st.info(f"co-resident host at {url} refused a registry reload "
                f"(HTTP {r.status_code}) — it may claim this run's failure and "
                f"drop it as unrouted")
        return False
    st.ok(f"co-resident host at {url} reloaded — its registry now matches the "
          f"database (it drains the same shared queue)")
    return True


def provision_module(st, mdb, *, name: str, path: str) -> dict:
    """Create THIS run's green Module for `path` and assert it is usable.

    The name carries the run id, so the insert always creates a fresh row and
    the proof never inherits the state of a row someone else owns. The checks
    are the #167 guard: an archived row has no agent in the registry, so the
    failure would be ingested unrouted and the proof would sit out its whole
    budget waiting for a proposal nothing was ever going to draft. Fail here,
    loudly, in a second — not there, silently, in four minutes.
    """
    row = mdb.create_module(
        name=name,
        engine_adapter="windmill",
        runnable_ref=path,
        composer_name="GreenLoop",
        apply_zone="green",
        compute_config={"provider": "ollama"},
    )
    problems = []
    if row.get("archived_at") is not None:
        problems.append(
            f"archived at {row['archived_at']} — an archived Module is excluded "
            "from the registry, so no agent would ever handle its failure"
        )
    if row.get("apply_zone") != "green":
        problems.append(f"apply_zone={row.get('apply_zone')!r}, expected 'green'")
    if row.get("runnable_ref") != path:
        problems.append(f"runnable_ref={row.get('runnable_ref')!r}, expected {path!r}")
    if problems:
        st.fail(f"provisioned Module {row.get('id')} ({name!r}) is not usable: "
                + "; ".join(problems))
    st.ok(f"provisioned Module {row['id']} apply_zone=green -> {path}")
    return row


def teardown(
    st,
    mdb,
    wm,
    *,
    module_id: int | None,
    module_name: str,
    job_prefix: str,
    runnable_ref: str,
    runnable_path: str | None,
) -> None:
    """Delete everything this run created: queue rows, Module row, runnable.

    Runs in a `finally`, so every step is independent and best-effort — a
    teardown exception would mask the proof failure it is cleaning up after.
    The Module delete is keyed on (id, name) together so a mis-set id can never
    remove a row this run did not provision; its events, proposals, snapshots
    and memory go with it by ON DELETE CASCADE. `runnable_path=None` means the
    runnable was not ours to delete (GREEN_LOOP_PATH override, or we never got
    as far as creating it) — the queue rows are cleaned either way, matched on
    this run's job-id prefix AND on the runnable, since a co-resident host's
    poll can ingest the seed write's engine job under an engine-chosen job id
    (that row's module_id is nulled when the Module goes, so nothing else would
    ever collect it).
    """
    if _keep_fixtures():
        st.info(f"GREEN_LOOP_KEEP set — leaving Module {module_id} ({module_name!r}), "
                f"its {job_prefix}* queue rows and {runnable_path} in place")
        return

    def _step(what: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — teardown never masks the real failure
            st.info(f"teardown: {what} failed ({type(e).__name__}: {e})")

    def _drop_queue_rows() -> None:
        with mdb.transaction() as s:
            n = s.execute(
                "DELETE FROM maestro.failure_queue "
                "WHERE job_id LIKE %s OR runnable_ref = %s",
                (f"{job_prefix}%", runnable_ref),
            ).rowcount
        st.info(f"teardown: removed {n} failure_queue row(s) "
                f"({job_prefix}* / {runnable_ref})")

    def _drop_module() -> None:
        with mdb.transaction() as s:
            n = s.execute(
                "DELETE FROM maestro.modules WHERE id = %s AND name = %s",
                (module_id, module_name),
            ).rowcount
        st.info(f"teardown: removed {n} Module row(s) (id={module_id})")

    def _drop_runnable() -> None:
        gone = wm.delete(runnable_path)
        st.info(f"teardown: {'removed' if gone else 'no such'} runnable {runnable_path}")

    _step("failure_queue cleanup", _drop_queue_rows)
    if module_id is not None:
        _step("module cleanup", _drop_module)
    if runnable_path is not None:
        _step("runnable cleanup", _drop_runnable)


def sweep_stale_runs(st, mdb, *, older_than_hours: int = 6) -> None:
    """Best-effort: drop fixtures orphaned by a run that died before teardown.

    Namespaced by this proof's own naming AND age-bounded, so it can only ever
    remove the proof's own leavings and never a run currently in flight. The
    name pattern cannot match the pre-existing shared row, whose name has no
    "(run …)" suffix. Windmill scripts orphaned this way are left alone —
    deleting engine objects on a heuristic is not worth the blast radius.
    """
    try:
        with mdb.transaction() as s:
            mods = s.execute(
                "DELETE FROM maestro.modules "
                "WHERE name LIKE %s AND created_at < NOW() - (%s * INTERVAL '1 hour')",
                (f"{MODULE_NAME_PREFIX}%", older_than_hours),
            ).rowcount
            rows = s.execute(
                "DELETE FROM maestro.failure_queue "
                "WHERE job_id LIKE %s AND occurred_at < NOW() - (%s * INTERVAL '1 hour')",
                (f"{JOB_ID_NAMESPACE}%", older_than_hours),
            ).rowcount
        if mods or rows:
            st.info(f"swept {mods} stale proof Module(s) and {rows} stale queue row(s) "
                    f"older than {older_than_hours}h")
    except Exception as e:  # noqa: BLE001 — housekeeping never fails the proof
        st.info(f"stale-run sweep skipped ({type(e).__name__}: {e})")


def _insert_poll_marker(mdb, *, lead_minutes: int = 2) -> int:
    """Park the poll cursor AHEAD of the proof window with a marker row.

    The host seeds its poll cursor from MAX(occurred_at) over stored failures
    and Windmill dates a job by its `started_at`, so a marker stamped NOW()
    only suppresses engine noise that has *already started*. That is not
    enough: writing the seed script queues a dependency job which fails under
    this deployment's NATIVE_MODE workers, and it can start well after the
    write — landing inside the proof window, naming OUR runnable, and sending
    the agent round a second, unrequested loop that fixes the source before the
    webhook failure under test is ever handled (the real attempt then diagnoses
    already-correct code: "empty diff" -> red -> no auto-apply).

    Dating the marker a few minutes into the future parks the cursor past the
    whole run, so the one startup tick ingests nothing at all — the webhook is
    the only Watch path in play, which is exactly what this proof is about. The
    row is this run's own (job-id namespaced, pre-'handled', deleted at
    teardown), and the lead is deliberately small — it only has to cover the
    host's one startup tick — so a proof that dies without tearing down cannot
    hold another host's cursor in the future for long.
    """
    with mdb.transaction() as s:
        row = s.execute(
            """
            INSERT INTO maestro.failure_queue
              (engine, module_id, runnable_ref, job_id, raw_payload, occurred_at, status)
            VALUES ('windmill', NULL, %s, %s, %s,
                    NOW() + (%s * INTERVAL '1 minute'), 'handled')
            RETURNING id
            """,
            (PATH, f"{JOB_PREFIX}marker-{uuid.uuid4().hex[:12]}",
             psycopg2.extras.Json({"marker": "green_loop_proof poll-cursor marker"}),
             lead_minutes),
        ).fetchone()
        return row["id"]


def _find_failure_event_id(mdb, module_id: int, job_id: str) -> int | None:
    """Find the Watch-verb failure event for OUR webhook delivery (by job_id)."""
    for ev in mdb.list_events(module_id, "failure", 20):
        if (ev.get("payload") or {}).get("job_id") == job_id:
            return ev["id"]
    return None


def _rollback(st, proposal_id: int, *, attempts: int = 3, pause_s: float = 4.0):
    """POST the rollback, retrying a write the engine refused outright.

    The rollback writes the seeded source back over the live script, and that
    write can lose a race against Windmill's own work on the same path — the
    dependency job every version kicks off, or a second fix from the dev host
    that shares this database. The engine reports that as an HTTP error and the
    lifecycle records a 'failed' rollback with nothing written, so retrying the
    same rollback is safe (it is the same restore, not a second one) and is
    usually enough. Returns the last response either way; the caller asserts.
    """
    r: httpx.Response = httpx.Response(500, text="rollback never attempted")
    for attempt in range(1, attempts + 1):
        r = httpx.post(f"{HOST}/proposals/{proposal_id}/rollback", timeout=30.0)
        body = r.json() if r.status_code == 200 else {}
        if body.get("status") == "applied":
            return r
        if attempt < attempts:
            st.info(f"rollback attempt {attempt} did not write "
                    f"({body.get('reason') or r.text[:120]}) — the engine was busy "
                    f"with this path; retrying in {pause_s:.0f}s")
            time.sleep(pause_s)
    return r


def reseed_if_moved(st, wm, path: str, seed_hash: str) -> str:
    """Put the buggy baseline back if the live source moved, and report it.

    Between attempts the source can already be correct — the dev host sharing
    this database may have run the loop on this Module itself. Diagnosing
    already-correct code produces an empty diff (classified red), so a retry
    that did not re-seed would just fail the same way three times. Returns the
    hash of the baseline the next attempt runs against.
    """
    live = wm.get_source(path)
    if live is not None and live[0] == BUGGY:
        return live[1]
    new_hash = wm.write(path, BUGGY, parent_hash=live[1] if live else None)
    st.info(f"the live source had moved off the buggy baseline (someone else "
            f"fixed it); re-seeded @ {new_hash} so the retry has a bug to find")
    return new_hash


def _queue_row_status(mdb, job_id: str) -> str | None:
    """The failure_queue row's status for `job_id` (None when it is gone)."""
    with mdb.transaction() as s:
        row = s.execute(
            "SELECT status FROM maestro.failure_queue WHERE job_id = %s", (job_id,)
        ).fetchone()
    return row["status"] if row else None


def _await_applied_proposal(
    st: Stages, mdb, module_id: int, job_id: str, timeout_s: float
) -> dict:
    """Wait for the drainer to handle OUR failure: first the Watch failure event
    (traced precisely by job_id), then the proposal anchored to that event, until
    it reaches a terminal state. Fails fast on a non-applied terminal status.

    A proposal that lands non-green is terminal too, even though its status is
    the perfectly ordinary 'pending': only green auto-applies, so a yellow/red
    one sits waiting for a human until the budget runs out. That raises
    `NonGreenProposal` immediately rather than burning the budget — the caller
    decides whether to re-draw the sample or call the proof failed.
    """
    deadline = time.time() + timeout_s
    event_id = None
    last_status = None
    while time.time() < deadline:
        if event_id is None:
            event_id = _find_failure_event_id(mdb, module_id, job_id)
            if event_id is not None:
                st.ok(f"failure event recorded by Watch (event_id={event_id})")
            elif _queue_row_status(mdb, job_id) in ("handled", "dead"):
                # Our row left the queue without our Module's Watch recording
                # it, so nothing is coming for this delivery. Someone else on
                # this database drained it — the queue is shared by every
                # process pointed at it (another host, or the suite's own
                # live-DB `claim_due_failures` tests), and a claimer whose
                # registry predates this run's Module finds no route and drops
                # the row. Nothing was proven or disproven, so this is
                # retryable: the caller redelivers under a new job id.
                raise FailureNotDelivered(job_id)
        if event_id is not None:
            for p in mdb.list_proposals(module_id, None, 10):
                if p.get("event_id") != event_id:
                    continue
                status = p["status"]
                if status != last_status:
                    st.info(f"proposal {p['id']}: status={status} impact={p['impact']}")
                    last_status = status
                if status == "applied":
                    return p
                if status in ("rejected", "failed", "conflict", "blocked"):
                    st.fail(f"proposal {p['id']} reached terminal status={status} "
                            f"(impact={p['impact']}, reasons={p.get('impact_reasons')})"
                            f" — green auto-apply did not occur")
                if p.get("impact") is not None and p["impact"] != "green":
                    # Terminal in practice: only green auto-applies, so a
                    # yellow/red proposal sits pending for a human forever.
                    # Raised, not failed, so the caller can re-draw the sample.
                    raise NonGreenProposal(p)
        time.sleep(2.0)
    st.fail(f"no auto-applied proposal for module {module_id} within {timeout_s}s "
            f"(job {job_id}) — check the LLM/drainer")


def _assert_queue_handled(st, mdb, job_id: str, timeout_s: float = 20.0) -> None:
    """The drainer stamps 'handled' just AFTER handle_failure returns, so allow a
    short window between observing the applied proposal and the stamp landing."""
    deadline = time.time() + timeout_s
    row = None
    while time.time() < deadline:
        with mdb.transaction() as s:
            row = s.execute(
                "SELECT status FROM maestro.failure_queue "
                "WHERE engine='windmill' AND job_id=%s",
                (job_id,)).fetchone()
        if row is not None and row["status"] == "handled":
            break
        time.sleep(1.0)
    st.check(row is not None and row["status"] == "handled",
             f"failure_queue row for {job_id} -> handled",
             f"failure_queue row for {job_id} is {row and row['status']} (expected handled)")


def _indent(text: str, prefix: str = "    | ") -> str:
    return "\n".join(prefix + ln for ln in (text or "").splitlines())


if __name__ == "__main__":
    raise SystemExit(run_proof())
