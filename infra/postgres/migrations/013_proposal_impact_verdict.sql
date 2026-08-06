-- 013_proposal_impact_verdict: a machine-readable tag for the unassessable
-- verdict (#166, follow-up to #144).
--
-- A red proposal means one of two very different things, and the cockpit shows
-- them differently: the classifier LOOKED and found a risk ('assessed'), or it
-- could not look at the change at all — no readable source, empty diff —
-- and failed safe ('unassessable').
--
-- #144 discriminated the two by matching the operator-facing reason STRINGS
-- persisted in `impact_reasons`. That coupling is invisible from the copy:
-- reword one sentence and every historical row carrying the old wording
-- silently stops being flagged, with no test going red — the cockpit just
-- starts calling old unassessable proposals risky. This column moves the
-- meaning off the prose and onto a tag written at classification time.
--
-- impact_verdict text NULL — 'assessed' | 'unassessable'; NULL for rows that
--                            pre-date any classification (impact IS NULL).
--                            `is_unassessable` treats NULL/unknown as "not
--                            unassessable", so a legacy red stays a plain red.
--
-- Policy (see 000_bootstrap header): runnable on an EMPTY database, internally
-- idempotent, and NO BEGIN/COMMIT of its own (the runner wraps each file in one
-- transaction with its version record).

ALTER TABLE maestro.proposals
  ADD COLUMN IF NOT EXISTS impact_verdict TEXT;

-- Added separately and guarded: ADD CONSTRAINT has no IF NOT EXISTS, and the
-- migration must be re-runnable against a database that already has it.
DO $$
BEGIN
  ALTER TABLE maestro.proposals
    ADD CONSTRAINT proposals_impact_verdict_check
    CHECK (impact_verdict IN ('assessed', 'unassessable') OR impact_verdict IS NULL);
EXCEPTION
  WHEN duplicate_object THEN NULL;
END $$;

-- ── Backfill ────────────────────────────────────────────────────────────────
-- Every already-classified row gets the tag its reasons imply, so history is
-- not silently reclassified the moment the reader stops matching strings. The
-- two literals below are the wording as it stood when #144 shipped; they are
-- frozen HERE deliberately — a copy edit to `orchestrator/agents/impact.py`
-- must not retroactively change what this backfill decided.
--
-- `?|` asks whether any of these strings is a top-level element of the jsonb
-- array — but it also matches the KEYS of a jsonb object, and a bare jsonb
-- string, so the type is checked first. #144's reader only ever iterated a
-- Python list (serialize normalised anything else to []), and this must decide
-- exactly what that reader would have: a non-array, or a NULL, is 'assessed',
-- which is what an unflagged classified row has always meant.
--
-- Rows with impact IS NULL pre-date migration 007: they were never classified
-- at all, so they get no verdict rather than a guessed one.
UPDATE maestro.proposals
   SET impact_verdict = CASE
         WHEN jsonb_typeof(impact_reasons) = 'array'
          AND impact_reasons ?| ARRAY[
                'no source to diff against — change cannot be assessed',
                'empty or unparseable diff — change cannot be assessed'
              ]
           THEN 'unassessable'
         ELSE 'assessed'
       END
 WHERE impact IS NOT NULL
   AND impact_verdict IS NULL;

-- ============================================================
-- ROLLBACK (down)
-- ============================================================
-- BEGIN;
-- ALTER TABLE maestro.proposals DROP CONSTRAINT IF EXISTS proposals_impact_verdict_check;
-- ALTER TABLE maestro.proposals DROP COLUMN IF EXISTS impact_verdict;
-- COMMIT;
