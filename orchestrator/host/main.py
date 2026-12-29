"""Entrypoint — builds the real-dependency Maestro host (DESIGN.md §9, §11 step 3).

This is the single process the `orchestrator` container runs (replacing the
legacy `orchestrator/main.py` uvicorn target). It wires the REAL dependencies:

  * `maestro.db`        — the sync psycopg2 query helpers (maestro schema);
  * `EnvSecretStore`    — resolves engine tokens by handle from the environment;
  * `AdapterFactory`    — builds engine adapters (Windmill) with resolved tokens;
  * `AgentRegistry`     — loads one ModuleAgent per Module row;
  * `Poller`            — the always-on Watch poll backstop;
  * `EventHub`          — the WebSocket delta stream.

Run (in-container):  uvicorn orchestrator.host.main:app --host 0.0.0.0 --port 8002

Module-level `app` is required by uvicorn. The dependency graph is built once
here at import time using real services; tests never import this module — they
call `create_app(HostDeps(...))` with fakes directly.
"""

from __future__ import annotations

import logging
import os
import pathlib
import sys

_REPO = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from maestro import db as maestro_db  # noqa: E402
from maestro import schema_guard  # noqa: E402
from maestro.db import failure_queue as fq  # noqa: E402

from .adapters import AdapterFactory  # noqa: E402
from .app import HostDeps, create_app  # noqa: E402
from .drainer import Drainer  # noqa: E402
from .events import EventHub  # noqa: E402
from .intake import FailureIntake  # noqa: E402
from .poller import Poller  # noqa: E402
from .registry import AgentRegistry  # noqa: E402
from .secrets import EnvSecretStore  # noqa: E402

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(levelname)s %(name)s: %(message)s",
)


def build_deps() -> HostDeps:
    secrets = EnvSecretStore()
    adapter_factory = AdapterFactory(secrets)
    registry = AgentRegistry(db=maestro_db, adapter_factory=adapter_factory)
    poll_interval = float(os.environ.get("WATCH_POLL_INTERVAL_S", "30"))
    # The poller stores failures and the drainer handles them, off the request path.
    intake = FailureIntake(registry, fq)
    poller = Poller(registry, intake, interval_s=poll_interval)
    hub = EventHub()
    drainer = Drainer(intake, fq, hub)
    return HostDeps(
        db=maestro_db,
        registry=registry,
        hub=hub,
        poller=poller,
        drainer=drainer,
        fq=fq,
        # The control plane (GET /runnables, POST /modules) builds discovery
        # adapters for workspaces that have no Module row yet — it needs the
        # factory directly, not just through the registry.
        adapter_factory=adapter_factory,
        # Startup schema-version guard (#145). Default MAESTRO_SCHEMA_GUARD=strict:
        # a database missing migrations this build needs refuses the boot rather
        # than half-working behind a green /health. `warn` logs instead; `off`
        # skips the check. `schema_status` is the read-only twin that keeps
        # /health honest while the process runs.
        schema_check=schema_guard.check,
        schema_status=schema_guard.read_state,
    )


app = create_app(build_deps())
