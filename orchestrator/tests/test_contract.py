"""Tests for the frozen API/WS contract (U-02).

Freezes `orchestrator/host/app.py` + `orchestrator/host/events.py` against two
committed artifacts — `orchestrator/host/openapi.json` (schema snapshot) and
`orchestrator/host/CONTRACT.md` (endpoint + WS-event catalog) — and against
`frontend/src/lib/types.ts`'s `MaestroEvent` union. A failing assertion here
means the contract drifted — regenerate the snapshot and update CONTRACT.md
(see CONTRACT.md's "Regenerating the snapshot" section).

No live DB/adapters are needed: `create_app()` only wires routes at build
time; the fakes below exist purely so `HostDeps`/`AgentRegistry` construction
succeeds (no route is ever invoked).
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from orchestrator.host.app import HostDeps, create_app
from orchestrator.host.events import EVENT_TYPES, EventHub

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_HOST_DIR = _REPO_ROOT / "orchestrator" / "host"
_OPENAPI_SNAPSHOT = _HOST_DIR / "openapi.json"
_CONTRACT_MD = _HOST_DIR / "CONTRACT.md"
_FRONTEND_TYPES = _REPO_ROOT / "frontend" / "src" / "lib" / "types.ts"

_DRIFT_HINT = "regenerate the snapshot and update CONTRACT.md"


class _FakeRegistry:
    """Minimal registry stub — enough for create_app(); no route is invoked."""

    def __len__(self) -> int:
        return 0

    def get_by_module_id(self, module_id: int):
        return None

    def get_by_runnable(self, engine: str, ref: str, workspace=None):
        return None

    def get_by_name(self, name: str):
        return None

    def load(self) -> int:
        return 0

    def reload(self) -> int:
        return 0


def _build_app():
    """Build the app the same way CONTRACT.md's regeneration snippet does."""
    deps = HostDeps(db=object(), registry=_FakeRegistry(), hub=EventHub())
    return create_app(deps)


def _current_schema() -> dict:
    return _build_app().openapi()


# ============================================================================ #
# (a) OpenAPI schema drift
# ============================================================================ #
def test_openapi_schema_matches_snapshot():
    """Regenerate the schema from the app object and diff it against the snapshot."""
    current = _current_schema()
    committed = json.loads(_OPENAPI_SNAPSHOT.read_text())
    assert current == committed, (
        f"OpenAPI schema drifted from the committed snapshot ({_OPENAPI_SNAPSHOT}) — "
        f"{_DRIFT_HINT}."
    )


# ============================================================================ #
# (b) WS event-name parity: host code <-> EVENT_TYPES <-> frontend union
# ============================================================================ #
def _broadcast_event_types_from_source() -> set[str]:
    """Collect every WS `type` literal from the host's broadcast call sites.

    Regex over app.py + drainer.py: every emitted envelope (including the `/ws`
    handler's hard-coded `hello`) is a plain `{"type": "<literal>", ...}` dict
    literal with no f-strings/variables, so a source-level regex is a
    faithful, dependency-free way to enumerate the emitted event names.
    """
    pattern = re.compile(r'\{"type":\s*"([a-zA-Z_][a-zA-Z0-9_]*)"')
    names: set[str] = set()
    for path in (_HOST_DIR / "app.py", _HOST_DIR / "drainer.py"):
        names |= set(pattern.findall(path.read_text()))
    return names


def test_event_types_constant_matches_broadcast_call_sites():
    """`events.EVENT_TYPES` must not drift from the actual broadcast() call sites."""
    from_source = _broadcast_event_types_from_source()
    assert from_source == set(EVENT_TYPES), (
        "orchestrator/host/events.py's EVENT_TYPES frozenset drifted from the "
        f"broadcast() call sites in app.py/drainer.py (source={sorted(from_source)}, "
        f"EVENT_TYPES={sorted(EVENT_TYPES)}) — {_DRIFT_HINT}."
    )


def _frontend_event_types() -> set[str]:
    """Parse the `MaestroEvent` discriminated union's `type` literals from types.ts."""
    # Normalise CRLF -> LF first: a Windows/WSL checkout may materialise this
    # file with CRLF line endings, which would otherwise break the `;\n` anchor.
    text = _FRONTEND_TYPES.read_text().replace("\r\n", "\n")
    match = re.search(r"export type MaestroEvent =\s*(.*?);\n", text, re.DOTALL)
    assert match is not None, f"could not find the `MaestroEvent` union in {_FRONTEND_TYPES}"
    union_body = match.group(1)
    return set(re.findall(r'type:\s*"([a-zA-Z_][a-zA-Z0-9_]*)"', union_body))


def test_ws_event_types_match_frontend_union():
    """The host's WS event names must equal frontend/src/lib/types.ts's MaestroEvent union."""
    frontend_types = _frontend_event_types()
    assert frontend_types == set(EVENT_TYPES), (
        "WS event names drifted between the host (orchestrator/host/events.py's "
        f"EVENT_TYPES={sorted(EVENT_TYPES)}) and frontend/src/lib/types.ts's "
        f"MaestroEvent union (types.ts={sorted(frontend_types)}) — {_DRIFT_HINT}."
    )


def test_broadcast_rejects_unknown_event_type():
    """`EventHub.broadcast()` must raise on an event `type` outside EVENT_TYPES.

    This makes EVENT_TYPES runtime-authoritative (not just a doc comment): a
    typo'd or forgotten-to-register broadcast `type` fails loudly at the call
    site instead of silently reaching WS clients.
    """
    hub = EventHub()
    with pytest.raises(ValueError):
        hub.broadcast({"type": "not_a_real_event", "data": {}})


# ============================================================================ #
# (c) Every route the app exposes appears in CONTRACT.md
# ============================================================================ #
def _routes_from_schema(schema: dict) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for path, methods in schema["paths"].items():
        for method in methods:
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                pairs.add((method.upper(), path))
    return pairs


def _routes_in_contract_md() -> set[tuple[str, str]]:
    """Parse `| METHOD | `path` | ... |` rows out of CONTRACT.md's endpoint table."""
    text = _CONTRACT_MD.read_text()
    return {
        (method, path)
        for method, path in re.findall(r"\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`", text)
    }


def test_every_route_documented_in_contract_md():
    """Every HTTP route the app exposes must appear in CONTRACT.md's endpoint table."""
    schema_routes = _routes_from_schema(_current_schema())
    documented = _routes_in_contract_md()
    missing = schema_routes - documented
    assert not missing, f"Routes missing from CONTRACT.md: {sorted(missing)} — {_DRIFT_HINT}."
