#!/usr/bin/env python3
"""U-20 eval — does per-Module memory recall sharpen the next diagnosis?

Runs the SAME failure through a real ModuleAgent twice, with a REAL LLM
(Ollama: qwen chat + nomic embeddings — nothing mocked) and a real Postgres
memory store, and proves the memory loop end-to-end:

  run 1 (cold):  no prior memory -> diagnose -> the agent remembers the
                 episode (FAILURE / ROOT CAUSE / FIX SKETCH).
  run 2 (warm):  the same failure -> recall surfaces run 1's episode ->
                 the diagnosis prompt carries it -> propose() cites it as
                 "[memory #id]" in the rationale ("seen before"), and that id
                 is a row the cockpit memory panel serves (db.memory_recent).

Deterministic assertions (exit 0 iff ALL hold — LLM *quality* deltas like
confidence are reported but never asserted, they'd be flaky):
  A1  run 1 recalls nothing (store is empty).
  A2  run 2 recalls >= 1 memory row.
  A3  the top recalled row is run 1's episode for THIS failure, ranked
      ABOVE a seeded unrelated distractor memory (discrimination, not just
      a single-row store returning its only row).
  A4  run 2's proposal rationale cites it: "Seen before" + "[memory #id]".
  A5  every cited id is served by memory_recent(module_id) — the exact
      feed behind GET /modules/{id}/memory (the U-14 memory panel).
  A6  recall bumped the row's recall stats (recall_count >= 1), so the
      panel shows the row WAS used, not just stored.

Isolation: a THROWAWAY database is created on the configured Postgres server
(DATABASE_URL from env or infra/.env), the migration chain builds the schema,
and the database is dropped afterwards. The live dev DB is never touched.

Usage:  python scripts/eval_memory_diagnosis.py
Needs:  live Postgres (DATABASE_URL / infra/.env) + live Ollama
        (OLLAMA_BASE, default http://localhost:11434) with the models from
        agents/llm.py pulled.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402
import psycopg2  # noqa: E402

FAILURE_ERROR = (
    "KeyError: 'amount' in transform_row — payload row missing the 'amount' "
    "field (upstream schema change?)"
)

BUGGY_SOURCE = """\
def transform_row(row):
    # normalize one payment row for the report
    return {
        "id": row["id"],
        "amount_usd": row["amount"] / 100.0,
        "when": row["ts"],
    }

def main(rows):
    return [transform_row(r) for r in rows]
"""


def _fail(msg: str) -> None:
    print(f"FAIL  {msg}")
    sys.exit(1)


def _ok(msg: str) -> None:
    print(f"PASS  {msg}")


def _check_ollama() -> str:
    base = os.environ.get("OLLAMA_BASE", "http://localhost:11434")
    try:
        httpx.get(f"{base}/api/tags", timeout=5.0).raise_for_status()
    except Exception as e:  # noqa: BLE001
        _fail(f"Ollama not reachable at {base} ({type(e).__name__}) — this eval needs the live stack")
    return base


def _throwaway_db() -> tuple[str, str, psycopg2.extensions.connection]:
    """CREATE a fresh database on the configured server; return (url, name, admin conn)."""
    from maestro.db import _load_env

    _load_env()
    admin_url = os.environ.get("DATABASE_URL")
    if not admin_url:
        _fail("DATABASE_URL not set (env or infra/.env) — this eval needs live Postgres")
    try:
        admin = psycopg2.connect(admin_url)
    except psycopg2.Error as e:
        _fail(f"Postgres not reachable ({type(e).__name__}) — check DATABASE_URL")
    admin.autocommit = True
    dbname = f"maestro_eval_u20_{uuid.uuid4().hex[:10]}"
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{dbname}"')
    base, _, _ = admin_url.rpartition("/")
    return f"{base}/{dbname}", dbname, admin


class EvalAdapter:
    """Minimal engine adapter: one runnable, fixed buggy source, failing history."""

    engine_name = "eval-fake"

    def __init__(self):
        from adapters.base import Capability

        self._caps = {Capability.HISTORY, Capability.READ_SOURCE}

    def capabilities(self):
        return self._caps

    def supports(self, capability):
        return capability in self._caps

    async def get_run_history(self, runnable, *, limit=20, failures_only=False):
        from adapters.base import RunRecord

        return [
            RunRecord(
                id="run-1", runnable_ref=runnable.ref, success=False,
                started_at="2026-07-15T04:00:00Z", error=FAILURE_ERROR,
            )
        ]

    async def get_source(self, runnable):
        from adapters.base import Source

        return Source(
            runnable_ref=runnable.ref, content=BUGGY_SOURCE,
            language="python", version="v1",
        )


async def _run() -> None:
    ollama = _check_ollama()
    print(f"info  Ollama: {ollama}")

    url, dbname, admin = _throwaway_db()
    print(f"info  throwaway DB: {dbname}")
    try:
        from maestro.migrate import apply_all

        apply_all(url, echo=lambda *_: None)
        # maestro.db resolves DATABASE_URL per call — point it at the throwaway.
        os.environ["DATABASE_URL"] = url

        from adapters.base import FailureEvent
        from maestro import db as mdb
        from memory.ollama import embed
        from orchestrator.agents.compute import LocalOllamaProvider
        from orchestrator.agents.module_agent import ModuleAgent

        module = mdb.create_module(
            name="u20-eval", engine_adapter="eval-fake",
            runnable_ref="u/eval/payment_report", composer_name="Evaluator",
        )
        agent = ModuleAgent(
            module=module,
            adapter=EvalAdapter(),
            compute=LocalOllamaProvider(),
            db=mdb,
            embed=embed,
        )
        event = FailureEvent(
            runnable_ref="u/eval/payment_report", job_id="job-eval-1",
            error=FAILURE_ERROR, occurred_at="2026-07-15T04:00:00Z",
        )

        # ---- run 1: cold ------------------------------------------------- #
        print("info  run 1 (cold) — diagnosing…")
        diag1 = await agent.diagnose(event)
        print(f"info  run 1: confidence={diag1.confidence:.2f} recalled={len(diag1.recalled)}")
        if diag1.recalled:
            _fail(f"A1: cold run recalled {len(diag1.recalled)} rows from an empty store")
        _ok("A1: cold run recalled nothing (store empty)")

        # Seed a DISTRACTOR memory (unrelated failure) so run 2's top-rank is a
        # discrimination result, not a single-row store returning its only row
        # (top-k cosine has no similarity threshold — reviewer 🟡).
        distractor = (
            "FAILURE: TimeoutError: upstream vendor API timed out after 30s\n"
            "ROOT CAUSE: slow third-party endpoint during nightly batch\n"
            "FIX SKETCH: raise client timeout to 120s and add retry with backoff"
        )
        mdb.memory_upsert(
            module_id=module["id"], kind="episode", content=distractor,
            embedding=embed(distractor, "document"),
        )
        print("info  seeded 1 unrelated distractor memory")

        # ---- run 2: warm (same failure) ----------------------------------- #
        print("info  run 2 (warm) — same failure again…")
        diag2 = await agent.diagnose(event)
        print(f"info  run 2: confidence={diag2.confidence:.2f} recalled={len(diag2.recalled)}")
        if not diag2.recalled:
            _fail("A2: warm run recalled nothing — memory loop is broken")
        _ok(f"A2: warm run recalled {len(diag2.recalled)} row(s)")

        top = diag2.recalled[0]
        if "FAILURE:" not in top["content"] or "KeyError" not in top["content"]:
            _fail(
                "A3: top recall is not run 1's episode — recall failed to rank the "
                f"same-failure memory above the distractor: {top['content'][:120]!r}"
            )
        dist_sim = next(
            (h.get("sim", 0) for h in diag2.recalled if "TimeoutError" in h["content"]), None
        )
        _ok(
            f"A3: top recall IS run 1's episode, ranked above the distractor "
            f"(sim={top.get('sim', 0):.3f} vs distractor={dist_sim if dist_sim is not None else 'n/a'})"
        )

        artifact = await agent.propose(diag2)
        cited = f"[memory #{top['id']}]"
        if "Seen before" not in artifact.rationale or cited not in artifact.rationale:
            _fail(f"A4: rationale lacks the citation ({cited}):\n{artifact.rationale[:400]}")
        _ok(f"A4: proposal rationale cites {cited} under 'Seen before'")
        print("      --- rationale citation block ---")
        for line in artifact.rationale.splitlines():
            if "Seen before" in line or "[memory #" in line:
                print(f"      {line[:150]}")

        panel_rows = mdb.memory_recent(module_id=module["id"], limit=50)
        panel_ids = {r["id"] for r in panel_rows}
        cited_ids = {h["id"] for h in diag2.recalled[:3]}
        if not cited_ids <= panel_ids:
            _fail(f"A5: cited ids {cited_ids - panel_ids} missing from the memory panel feed")
        _ok(f"A5: all cited ids {sorted(cited_ids)} served by memory_recent (the cockpit panel feed)")

        top_row = next(r for r in panel_rows if r["id"] == top["id"])
        if (top_row.get("recall_count") or 0) < 1:
            _fail("A6: recall did not bump recall_count — panel can't show the memory was used")
        _ok(f"A6: recall stats bumped (recall_count={top_row['recall_count']})")

        print(
            f"info  confidence cold->warm: {diag1.confidence:.2f} -> {diag2.confidence:.2f} "
            "(reported, not asserted — LLM quality varies)"
        )
        print(
            "\nEVAL PASSED — the memory loop works end-to-end: the same failure "
            "recalls the prior episode (above a distractor) and the proposal cites it."
        )
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        admin.close()
        print(f"info  dropped throwaway DB {dbname}")


if __name__ == "__main__":
    asyncio.run(_run())
