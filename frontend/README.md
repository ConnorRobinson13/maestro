# Maestro Frontend

The product frontend for Maestro — the operator console for the per-Module agent
layer. Greenfield (Next.js 16 / React 19 / Tailwind v4, App Router, `src/`).
Talks to the orchestrator host's §7 contract; **not** the throwaway `/ui` UAT
console served from the host.

> ⚠️ This Next.js version has breaking changes vs. older releases — see
> `AGENTS.md`. Read `node_modules/next/dist/docs/` before writing Next-specific
> code.

## Run

```bash
cp .env.example .env.local   # point NEXT_PUBLIC_API_BASE at your host
npm run dev                  # http://localhost:3000
```

The orchestrator host must be running (docker-compose publishes it on `:8002`).

## Plumbing — `src/lib/` (already wired; UI is built on top)

| File | What it gives you |
| --- | --- |
| `config.ts` | `API_BASE`, `WS_URL` from `NEXT_PUBLIC_*` env |
| `types.ts` | TS types mirroring `orchestrator/host/serialize.py` (the wire contract) + the `MaestroEvent` WS union |
| `api.ts` | Typed function per host endpoint; operator-token auth via `setOperatorToken()`; throws `ApiError` on non-2xx |
| `useMaestroEvents.ts` | React hook over `/ws` with typed events + auto-reconnect |
| `index.ts` | Barrel — `import { listModules, useMaestroEvents } from "@/lib"` |

Example:

```ts
import { listModules, approveProposal, useMaestroEvents } from "@/lib";

const modules = await listModules();
useMaestroEvents((e) => { if (e.type === "proposal_applied") refetch(); });
```

### Endpoint coverage

Read: `health`, `listModules`, `getModule`, `listEvents`, `listProposals`,
`getProposal`, `listDlq`.
Write (operator-gated): `approveProposal`, `rejectProposal`, `rollbackProposal`,
`converse`, `replayDlq`, `reloadRegistry`.

Write endpoints attach `Authorization: Bearer <token>` when a token is set
(`setOperatorToken`, persisted in `localStorage`) — match the host's
`MAESTRO_API_TOKEN`. If the host leaves it unset (dev default-open), no token is
needed.
