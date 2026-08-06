# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root, or
- **`CONTEXT-MAP.md`** at the repo root if it exists — it points at one `CONTEXT.md` per context. Read each one relevant to the topic.
- **`docs/adr/`** — read ADRs that touch the area you're about to work in. In multi-context repos, also check `src/<context>/docs/adr/` for context-scoped decisions.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## Maestro-specific: the docs that already exist

Independently of `CONTEXT.md` and ADRs, this repo already carries its own canonical docs. Read the relevant ones before proposing architecture or planning work:

- **`DESIGN.md`** — the source of truth for the architecture (Modules, the operator agent, the five verbs, the engine adapter seam, the green/yellow/red approval model). An ADR that contradicts `DESIGN.md` is a conflict worth surfacing, same as an ADR-vs-ADR conflict.
- **`ROADMAP.md`** — the forward plan of record: dependency-ordered, acceptance-tested units to v1, each with its own `Check:` command.
- **`STATUS.md`** — where the build currently stands; update it when a unit ships.

Domain vocabulary in this project is largely established by `DESIGN.md` (e.g. **Module**, **operator agent**, **adapter**, **proposal**, **snapshot**). Treat those terms as the glossary until a real `CONTEXT.md` exists.

## File structure

Single-context repo (most repos) — **this repo**:

```
/
├── CONTEXT.md
├── docs/adr/
│   ├── 0001-event-sourced-orders.md
│   └── 0002-postgres-for-write-model.md
└── src/
```

Multi-context repo (presence of `CONTEXT-MAP.md` at the root):

```
/
├── CONTEXT-MAP.md
├── docs/adr/                          ← system-wide decisions
└── src/
    ├── ordering/
    │   ├── CONTEXT.md
    │   └── docs/adr/                  ← context-specific decisions
    └── billing/
        ├── CONTEXT.md
        └── docs/adr/
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal — either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (event-sourced orders) — but worth reopening because…_
