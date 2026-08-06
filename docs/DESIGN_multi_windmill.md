# Design note — connecting additional Windmill instances (idea #3, deferred)

Status: **scope only, not built.** Captured during the 2026-07-19 dogfood pass.
Connor asked for "connect a new Windmill instance in settings, maybe with a
dropdown to look for one." This note scopes what that actually takes so we can
size and schedule it later. Nothing here is implemented.

## Where we are today (single-instance)

Maestro talks to exactly **one** Windmill, configured on the host via env:

- `WINDMILL_BASE_URL`, `WINDMILL_TOKEN`, `WINDMILL_WORKSPACE` (see
  `infra/docker-compose.yml` and `orchestrator/host/app.py`).
- A Module can override the **workspace** per-Module (`engine_workspace`,
  migration 010) — but the base URL + token are still the single host-global
  credential. `AdapterFactory.for_module()` builds a per-Module adapter from
  that one credential + the Module's workspace.

So "multiple workspaces on the same Windmill" already works. **"A different
Windmill server"** does not — there is no place to store a second base URL/token,
and nothing lets a Module point at one.

## Why this is a mini-project, not a settings toggle

Two honest constraints:

1. **Windmill instances are not network-discoverable.** There's no broadcast/mDNS
   to "look for" instances. The realistic "discovery" is: the operator pastes a
   base URL + token, we **test-connect** (call `/api/version` or list workspaces),
   and on success it becomes selectable. A convenience scan of common local ports
   (e.g. 8000/8080) is possible but low-value and easy to get wrong.
2. **It's multi-tenant credential state**, so it needs real storage, secret
   handling, and a per-Module (or per-workspace) binding — it touches the DB,
   the host, the adapter factory, and the cockpit.

## What a full build needs

- **Store** — new `maestro.engine_instances` table: `id, engine, name, base_url,
  secret_handle (NOT the raw token), created_at`. Tokens live behind the existing
  secret-handle indirection, never stored/served in plaintext (mirror the
  `secret_handle` pattern already used for Modules).
- **Migration** — additive; existing Modules bind to a default "host env" instance
  row so nothing breaks (same baseline-on-first-run approach as migration 010/012).
- **Host** — `GET/POST/DELETE /engine-instances` (operator-gated), each with a
  **test-connect** step before persist (422 on unreachable/bad token, never store
  an unverified instance). `AdapterFactory.for_module()` learns to resolve the
  Module's bound instance (base URL + token) instead of only the env default.
- **Module binding** — add `engine_instance_id` to Modules (nullable → host env
  default). Onboarding (`POST /modules`) + the config editor gain an instance
  picker; discovery (`GET /runnables`) runs against the chosen instance.
- **Cockpit** — a Settings "Engine instances" section: add (paste URL + token →
  test → save), list, remove; the onboarding "1 · Engine & workspace" step gets an
  instance dropdown ahead of the workspace field. This is where the requested
  "dropdown to look for one" actually lands — populated from saved instances, with
  an "Add instance…" affordance, not a network scan.

## Suggested phasing

- **Phase A (smaller):** a Settings "add instance" form that **test-connects and
  swaps the single active instance** — no per-Module binding yet. Gets a second
  Windmill usable quickly; still one active at a time.
- **Phase B (full):** per-Module `engine_instance_id` binding + onboarding picker
  + fleet filter by instance (composes with the existing engine/workspace filter).

## Rough size / risk

- Multiple PRs (schema + host + adapter-factory + onboarding UI + settings UI),
  comparable to a small roadmap phase. **Post-v1.**
- Main risks: **credential security** (never log/serve tokens; test-connect must
  not leak them in errors — see the existing `/runnables` 502 redaction test),
  and **adapter-factory changes** sitting on the hot path (every diagnose/propose
  builds an adapter — keep the instance lookup cheap/cached).

## Related

- Per-Module workspace override: migration 010, `engine_workspace`.
- Secret-handle indirection: Module `secret_handle`, `orchestrator/host/secrets.py`.
- Fleet filter (would gain an "instance" dimension): the U-16 general filter,
  now dropdown-based.
