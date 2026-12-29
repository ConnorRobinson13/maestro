# adapters — the engine seam (DESIGN.md §4.1)

The keystone of Maestro's build order. The core depends **only** on the abstract
`EngineAdapter`; each orchestration engine ships one concrete implementation.
New engines = new files here, nothing else.

## Layout
- `base.py` — `EngineAdapter` ABC + engine-neutral data shapes (`Runnable`,
  `RunRecord`, `Source`, `Proposal`, `FailureEvent`, `ApplyResult`) +
  the capabilities/degradation mechanism (`Capability`, `NotSupported`).
- `windmill.py` — `WindmillAdapter`, adapter #1, full five-verb over the
  Windmill REST API.
- `tests/` — mocked-HTTP unit tests (no live engine).

## The five methods → five verbs
(Watch also declares `seed_cursor` + `watch_cursor` — the poll cursor protocol, DESIGN.md §4.1.)
| Method | Verb | Windmill REST endpoint |
|---|---|---|
| `poll_failures` | Watch | poll `GET jobs/completed/list?success=false&started_after=` |
| `get_run_history` | Diagnose/Converse | `GET jobs/completed/list?script_path_exact=` |
| `get_source` | Diagnose/Propose | `GET scripts/get/p/{path}` |
| `invoke` | Converse | `POST jobs/run_wait_result/p/{path}` |
| `write_source` | Apply | `POST scripts/create` (`parent_hash` = native versioning) |
| `list_runnables` | onboarding | `GET scripts/list` (flows are left out: they cannot be read) |

## Graceful degradation
Subclasses override only the methods their engine backs. `capabilities()`
introspects which were overridden; an un-overridden method raises `NotSupported`
carrying its `Capability`. No `write_source` → no `WRITE_SOURCE` capability →
the Module is Propose-only. The runtime gates verbs off `capabilities()`.

## Auth
`WindmillConfig` takes `base_url`, `workspace`, `token`. Resolve the token from
the secrets store by handle upstream (§4.3) — never inline or log it. Token is
sent as a Bearer header and is kept out of the adapter's `repr`.

## Tests
```
cd adapters && python3 -m pytest -v
```
