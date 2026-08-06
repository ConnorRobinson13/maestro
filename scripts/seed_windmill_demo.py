#!/usr/bin/env python3
"""Wire a LIVE Windmill demo for the Maestro cockpit.

Creates (or reuses) a demo python script in the configured Windmill workspace,
Module-ifies it in Maestro, and seeds one PENDING proposal anchored to the
script's current live version. In the cockpit you can then **Approve** (writes
the fix to real Windmill) and **Roll back** (restores it) — exercising the Step 5
Apply/Snapshot/Rollback path against a real engine, no LLM required.

Env (or defaults):
  WINDMILL_BASE_URL   default http://localhost:8000
  WINDMILL_WORKSPACE  default ironman
  WINDMILL_TOKEN      REQUIRED — mint one with:  wmill user create-token
  DEMO_PATH           default u/admin/maestro_demo_charge (override to match a
                      writable path for your token's user, e.g. u/<you>/... )

    WINDMILL_TOKEN=... python scripts/seed_windmill_demo.py
"""
from __future__ import annotations

import asyncio
import difflib
import os
import pathlib
import sys

_REPO = pathlib.Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from adapters.base import Proposal, Runnable  # noqa: E402
from adapters.windmill import WindmillAdapter, WindmillConfig  # noqa: E402
from maestro import db  # noqa: E402
from orchestrator.agents.impact import ImpactVerdict  # noqa: E402

BUGGY = (
    "def main(rows: list):\n"
    '    # demo: raises KeyError when a row is missing "amount"\n'
    '    return {"total": sum(r["amount"] for r in rows)}\n'
)
FIXED = (
    "def main(rows: list):\n"
    "    # maestro fix: guard the missing key\n"
    '    return {"total": sum(r.get("amount", 0) for r in rows)}\n'
)


def _diff(a: str, b: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(a.splitlines(True), b.splitlines(True),
                             fromfile=f"a/{path}", tofile=f"b/{path}")
    )


async def main() -> None:
    base = os.environ.get("WINDMILL_BASE_URL", "http://localhost:8000").rstrip("/")
    ws = os.environ.get("WINDMILL_WORKSPACE", "ironman")
    token = os.environ.get("WINDMILL_TOKEN")
    path = os.environ.get("DEMO_PATH", "u/admin/maestro_demo_charge")
    if not token:
        sys.exit("WINDMILL_TOKEN is required — mint one with: wmill user create-token")

    adapter = WindmillAdapter(WindmillConfig(base_url=base, workspace=ws, token=token))
    run = Runnable(ref=path, kind="script", name="Maestro Demo — Charge")

    # 1) ensure the demo script exists (create the buggy v1 if missing)
    try:
        src = await adapter.get_source(run)
        print(f"reusing existing script {path} @ version {src.version}")
    except Exception as e:  # noqa: BLE001 — first-run: script doesn't exist yet
        print(f"creating demo script {path} ({type(e).__name__}) ...")
        await adapter.write_source(Proposal(
            runnable_ref=path, content=BUGGY, language="python3",
            summary="Maestro demo — charge report", deployment_message="maestro demo seed",
        ))
        src = await adapter.get_source(run)
        print(f"created {path} @ version {src.version}")

    # 2) Module-ify it — yellow ceiling so Approve is a manual gate you click
    m = db.create_module(
        name="Maestro Demo — Charge", engine_adapter="windmill",
        runnable_ref=path, composer_name="Demo", apply_zone="yellow",
    )
    print(f"module {m['id']} -> {path} (apply_zone=yellow)")

    # 3) seed a PENDING proposal anchored to the LIVE version (so Apply's
    #    optimistic-concurrency anchor is real and Rollback has a true baseline)
    p = db.insert_proposal(
        module_id=m["id"], diff=_diff(src.content, FIXED, path),
        rationale="Guard the missing 'amount' key so a row without it no longer KeyErrors.",
        confidence=0.9, new_content=FIXED, base_version=src.version,
        impact="green", impact_reasons=[], impact_verdict=ImpactVerdict.ASSESSED,
    )
    print(f"proposal {p['id']} pending (base_version={src.version})")
    await adapter.aclose()

    print("\n--- next: give the HOST the Windmill env so the Demo agent LOADS ---")
    print(f"  put WINDMILL_WORKSPACE={ws} and your WINDMILL_TOKEN in infra/.env, then:")
    print("    docker compose -f infra/docker-compose.yml up -d host")
    print(f"  (the composed host reaches Windmill in-stack; this script used {base})")
    print("\n--- then the cockpit (it talks to the host on :8002 by default) ---")
    print("  cd frontend && npm run dev")
    print("open http://localhost:3000 -> Fleet -> the 'Maestro Demo — Charge' module")
    print("  -> its pending proposal. It's a YELLOW module, so Approve is two steps:")
    print("  'Approve…' -> tick 'I have reviewed the diff and impact' -> 'Confirm & apply'")
    print("  -> then 'Roll back' to restore the pre-apply snapshot")


if __name__ == "__main__":
    asyncio.run(main())
