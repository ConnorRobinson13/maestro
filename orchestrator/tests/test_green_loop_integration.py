"""U-06 — green auto-apply loop, end-to-end against the LIVE local stack.

Drives the same proof as `scripts/green_loop_proof.py` (seed buggy runnable ->
green Module -> real failure -> webhook -> drainer Watch->Diagnose->Propose ->
GREEN impact -> auto-apply via the Windmill API -> runnable succeeds ->
rollback -> seeded source restored) by shelling out to the script, so the test
and the operator-runnable proof can never drift apart.

The proof provisions its own Module and runnable under a run id this test hands
it, so it depends on no pre-existing row in the (shared, dev) database and runs
on a fresh checkout. After a green run this test asserts the teardown was
complete — no Module row, no failure_queue rows, no Windmill script left over.

Requires the full local stack (docker compose -f infra/docker-compose.yml):
  * Postgres (maestro schema)          localhost:5432
  * Windmill                           localhost:8000
  * Ollama (qwen2.5-coder + nomic)     localhost:11434

Skips cleanly (with the missing dependency named) when any of these is absent,
so `pytest -m "not integration"` and CI without the stack are unaffected.

Select it with:  pytest -m integration -k green_loop
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys
import uuid

import httpx
import pytest

_REPO = pathlib.Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "green_loop_proof.py"

_PG_DSN = (
    "postgresql://maestro:4d0ece4e37af0605001ae74291d906a6837c801e827f9c9d"
    "@localhost:5432/maestro"
)
_WM_BASE = os.environ.get("WINDMILL_BASE_URL", "http://localhost:8000").rstrip("/")
_WM_WS = os.environ.get("WINDMILL_WORKSPACE", "ironman")
_OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://localhost:11434").rstrip("/")

# The proof runs a host subprocess and up to GREEN_LOOP_ATTEMPTS trips round the
# loop (two local-LLM calls each), under its own 480s internal budget. This is
# the outer ceiling on all of it — comfortably above that budget so the script's
# own bounded failure, with its transcript, is what a stuck run reports.
_PROOF_TIMEOUT_S = 900


def _stack_absent_reason() -> str | None:
    """Return a human-readable skip reason, or None when the full stack is up."""
    try:
        import psycopg2

        conn = psycopg2.connect(os.environ.get("DATABASE_URL") or _PG_DSN)
        conn.close()
    except Exception:
        return (
            "Maestro Postgres unreachable at localhost:5432 "
            "(start infra: docker compose -f infra/docker-compose.yml up -d)"
        )
    try:
        r = httpx.get(f"{_WM_BASE}/api/version", timeout=3.0)
        r.raise_for_status()
    except Exception:
        return f"Windmill unreachable at {_WM_BASE}"
    try:
        r = httpx.get(f"{_OLLAMA_BASE}/api/tags", timeout=3.0)
        r.raise_for_status()
    except Exception:
        return f"Ollama unreachable at {_OLLAMA_BASE} (Diagnose/Propose needs the local LLM)"
    return None


def _proof_module():
    """The proof script, imported by path (scripts/ is not a package), so this
    test reads its naming and its DSN resolution from the one source of both."""
    spec = importlib.util.spec_from_file_location("green_loop_proof", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _leftover_fixtures(proof, module_name: str, job_prefix: str) -> dict:
    """Rows the proof provisioned that survived its teardown (empty == clean).

    Resolved through the script's own `_resolve_database_url`, so this can only
    ever look in the database the proof actually wrote to — asking a different
    one would find nothing and pass for the wrong reason."""
    import psycopg2
    import psycopg2.extras

    conn = psycopg2.connect(proof._resolve_database_url())
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id FROM maestro.modules WHERE name = %s", (module_name,)
            )
            modules = [r["id"] for r in cur.fetchall()]
            cur.execute(
                "SELECT id FROM maestro.failure_queue WHERE job_id LIKE %s",
                (f"{job_prefix}%",),
            )
            queue = [r["id"] for r in cur.fetchall()]
    finally:
        conn.close()
    return {k: v for k, v in {"modules": modules, "failure_queue": queue}.items() if v}


def _windmill_token() -> str | None:
    """Resolve a Windmill token: env first, else mint one from the local dev
    stack's default superadmin (compose seeds admin@windmill.dev/changeme).
    Returns None when neither works — the test skips, never fails, on auth."""
    tok = os.environ.get("WINDMILL_TOKEN")
    if tok:
        return tok
    try:
        r = httpx.post(
            f"{_WM_BASE}/api/auth/login",
            json={"email": "admin@windmill.dev", "password": "changeme"},
            timeout=5.0,
        )
        if r.status_code == 200 and r.text.strip():
            return r.text.strip()
    except Exception:  # noqa: BLE001 — any auth trouble is a skip, not a failure
        pass
    return None


@pytest.mark.integration
def test_green_loop_end_to_end_live():
    """The U-06 acceptance proof: the green loop runs end-to-end, live."""
    reason = _stack_absent_reason()
    if reason:
        pytest.skip(reason)
    token = _windmill_token()
    if token is None:
        pytest.skip(
            "no WINDMILL_TOKEN in the environment and the local dev "
            "admin login was refused — set WINDMILL_TOKEN to run this proof"
        )

    # Name this run ourselves so we can verify, afterwards, that the proof
    # cleaned up every fixture it provisioned (#167).
    run_id = f"t{uuid.uuid4().hex[:7]}"
    proof = _proof_module()
    module_name, runnable_path, job_prefix = proof.run_identity(run_id)

    env = {**os.environ, "WINDMILL_TOKEN": token, "GREEN_LOOP_RUN_ID": run_id}
    proc = subprocess.run(  # noqa: S603 — fixed argv, our own script
        [sys.executable, str(_SCRIPT)],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=_PROOF_TIMEOUT_S,
    )
    transcript = proc.stdout + proc.stderr
    assert proc.returncode == 0, (
        "green_loop_proof.py exited non-zero "
        f"(rc={proc.returncode}). Transcript tail:\n"
        + "\n".join(transcript.splitlines()[-40:])
    )
    assert "GREEN LOOP PROVEN" in transcript

    # The proof provisions its own Module + runnable and must leave none of it
    # behind — that self-containment is what stops it depending on the state of
    # a shared database, which is how it came to be permanently red before.
    leftovers = _leftover_fixtures(proof, module_name, job_prefix)
    assert not leftovers, f"proof left fixtures behind: {leftovers}"
    gone = httpx.get(
        f"{_WM_BASE}/api/w/{_WM_WS}/scripts/get/p/{runnable_path}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10.0,
    )
    assert gone.status_code == 404, (
        f"proof left its runnable {runnable_path} in Windmill "
        f"(HTTP {gone.status_code})"
    )
