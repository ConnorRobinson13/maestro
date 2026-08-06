-- 011 — global operator context (U-20b).
-- A single operator-authored markdown blob injected (nonce-fenced) into every
-- agent's diagnose/propose/converse prompt. Authored seed, NOT learned state —
-- per-Module memory (maestro.memory) is untouched. Single-row table: the
-- always-true primary key makes "the one row" a constraint, not a convention.

CREATE TABLE IF NOT EXISTS maestro.global_context (
    id          boolean PRIMARY KEY DEFAULT TRUE CHECK (id),
    content     text NOT NULL DEFAULT '',
    updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO maestro.global_context (id, content)
VALUES (TRUE, '')
ON CONFLICT (id) DO NOTHING;
