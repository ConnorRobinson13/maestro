/**
 * TypeScript types mirroring the Maestro host §7 wire contract.
 *
 * These are hand-derived from orchestrator/host/serialize.py — the single
 * place the JSON shape is defined server-side. If a serializer field changes,
 * update the matching type here. Timestamps are ISO-8601 strings (or null).
 */

/** Governance zone for a proposal/module change. */
export type Zone = "green" | "yellow" | "red";

/** Derived coarse status shown on a Module card (zone + offline). */
export type ModuleStatus = Zone | "offline";

/** Terminal outcome of an Apply / rollback round-trip. */
export type ApplyStatus =
  | "applied"
  | "queued"
  | "blocked"
  | "conflict"
  | "failed"
  | "no_op";

/** Lifecycle status of a persisted proposal. */
export type ProposalStatus =
  | "pending"
  | "approved"
  | "applied"
  | "rejected"
  | "rolled_back"
  | "conflict"
  | "failed"
  | "blocked";

/** A Module + its agent — `serialize.module_summary`. */
export interface ModuleSummary {
  id: number;
  name: string;
  composer_name: string | null;
  engine_adapter: string | null;
  /** Engine-side workspace this Module lives in — null = host env default (U-13a). */
  engine_workspace: string | null;
  runnable_ref: string | null;
  apply_zone: Zone | null;
  agent_loaded: boolean;
  status: ModuleStatus;
  /** Proposals awaiting a decision, and the newest of them. */
  pending_proposals: number;
  pending_proposal_id: number | null;
  compute: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
  /** When the Module was archived (agent dormant, off the board); null = active. */
  archived_at: string | null;
}

/** Module detail (GET /modules/{id}) — summary plus recent activity. */
export interface ModuleDetail extends ModuleSummary {
  recent_events: EventRow[];
  recent_proposals: ProposalRow[];
}

/** A timeline event — `serialize.event_row`. */
export interface EventRow {
  id: number;
  module_id: number;
  kind: string;
  summary: string | null;
  payload: Record<string, unknown>;
  created_at: string | null;
}

/** A proposal in the review surface — `serialize.proposal_row`. */
export interface ProposalRow {
  id: number;
  module_id: number;
  event_id: number | null;
  diff: string | null;
  rationale: string | null;
  confidence: number | null;
  status: ProposalStatus | null;
  base_version: string | number | null;
  impact: Zone | null;
  impact_reasons: string[];
  /** Server-computed zone the Apply gate will ENFORCE — stricter of the
   * owning Module's `apply_zone` ceiling and this change's `impact`, using
   * the gate's own formula (U-15). Never null: unknown inputs fall back to
   * yellow server-side, never more permissive than the gate. */
  effective_zone: Zone;
  /** WHICH KIND of red a red verdict is (#144): true when the classifier
   * could not look at the change at all (no readable source, empty diff),
   * false when it looked and found a risk. Presentation only — the zone math
   * is identical either way and an unassessable proposal still blocks. */
  unassessable: boolean;
  created_at: string | null;
  reviewed_at: string | null;
  applied_at: string | null;
}

/** Single-proposal GET adds the full source. */
export interface ProposalDetail extends ProposalRow {
  new_content: string | null;
}

/** One discoverable engine runnable — `serialize.runnable_row` (GET /runnables). */
export interface RunnableRow {
  ref: string;
  kind: string;
  name: string | null;
  summary: string | null;
}

/** POST /modules request body — mirrors the host's `CreateModuleBody` (U-13a). */
export interface CreateModuleInput {
  runnable_ref: string;
  engine?: string; // default "windmill"
  /** null/omitted = use the host's global env default workspace. */
  engine_workspace?: string | null;
  /** Omitted = derived from the ref's last path segment. */
  name?: string;
  /** Omitted = auto-assigned server-side (pool → "Composer #N"). */
  composer_name?: string;
  compute_config?: Record<string, unknown>;
  apply_zone?: Zone; // host default "yellow"
  secret_handle?: string;
}

/** One per-Module memory item — `serialize.memory_row` (GET /modules/{id}/memory, U-14).
 * `score` is the search signal (cosine sim, or FTS rank on the no-embedder
 * fallback); null on the recent-items listing, which also carries
 * `created_at`/recall stats that search hits don't. */
export interface MemoryRow {
  id: number;
  kind: string | null;
  content: string | null;
  score: number | null;
  created_at: string | null;
  recall_count: number | null;
  last_recalled_at: string | null;
}

/** One Module's LLM spend — a row of `cost_summary` (GET /costs, U-24). */
export interface CostModuleRow {
  module_id: number;
  name: string | null;
  composer_name: string | null;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
}

/** Fleet-total (or per-Module) LLM spend rollup. */
export interface CostTotals {
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
}

/** GET /costs — per-Module spend + fleet total, summed from event payloads (U-24). */
export interface CostSummary {
  modules: CostModuleRow[];
  total: CostTotals;
}

/** GET/PUT /global-context (U-20b) — the operator-authored fleet-wide seed.
 * `max_chars` is the server's authoritative length cap (422 past it); the
 * editor mirrors it so the operator can't compose an unsendable blob. */
export interface GlobalContextRow {
  content: string;
  max_chars: number;
}

/** PATCH /modules/{id} request body — mirrors the host's `PatchModuleBody` (U-13a/U-14).
 * exclude_unset semantics: only fields present update; an explicit `null`
 * clears the nullable columns (`engine_workspace`, `secret_handle`) but is a
 * 422 on the NOT NULL ones (`composer_name`, `compute_config`, `apply_zone`). */
export interface PatchModuleInput {
  composer_name?: string;
  compute_config?: Record<string, unknown>;
  apply_zone?: Zone;
  secret_handle?: string | null;
  engine_workspace?: string | null;
}

/** A dead/failed failure-queue row — `serialize.failure_row` (GET /dlq). */
export interface FailureRow {
  id: number;
  module_id: number | null;
  engine: string | null;
  runnable_ref: string | null;
  job_id: string | null;
  status: string | null;
  attempts: number | null;
  last_error: string | null;
  next_attempt_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

/** What an outcome's `zone` was computed FROM — `impact.ZoneBasis`.
 * "effective" = an Apply, reporting the stricter of the Module ceiling and the
 * change's impact. "ceiling" = a Rollback, reporting the Module ceiling alone
 * (restored source was already authorised, so no impact is classified). */
export type ZoneBasis = "effective" | "ceiling";

/** Apply/rollback outcome — `serialize.apply_outcome_out`. */
export interface ApplyOutcome {
  status: ApplyStatus;
  zone: Zone | null;
  zone_basis: ZoneBasis;
  proposal_id: number;
  snapshot_id: number | null;
  new_version: string | number | null;
  reason: string | null;
}

/** Converse reply — `ModuleAgent.converse` return. */
export interface ConverseResult {
  verb: "converse";
  zone: Zone;
  reply: string;
  /** The run this message started. `success` is null if the engine stopped answering. */
  invoked: { run_id: string; success: boolean | null; error: string | null } | null;
  /** Why a run that was asked for did not start. */
  not_invoked: string | null;
}

/** Diagnosis — `serialize.diagnosis_out`. */
export interface Diagnosis {
  root_cause: string | null;
  summary: string | null;
  suggested_fix: string | null;
  confidence: number | null;
  event_id: number | null;
  recalled: unknown;
}

/** Proposal artifact — `serialize.proposal_artifact_out`. */
export interface ProposalArtifact {
  proposal_id: number;
  diff: string | null;
  rationale: string | null;
  confidence: number | null;
  base_version: string | number | null;
  impact: Zone | null;
  impact_reasons: string[];
}

/** Handled-failure broadcast payload — `serialize.handle_failure_out`. */
export interface HandleFailureResult {
  module_id: number | null;
  agent: string | null;
  event_id: number | null;
  diagnosis: Diagnosis | null;
  proposal: ProposalArtifact | null;
  apply: ApplyOutcome | null;
  impact: Zone | null;
  impact_reasons: string[];
  effective_zone: Zone | null;
}

// --------------------------------------------------------------------------- //
// WebSocket deltas (§7 /ws). Discriminated union on `type`.
// Broadcast sites: orchestrator/host/app.py + orchestrator/host/drainer.py.
// --------------------------------------------------------------------------- //

export type MaestroEvent =
  | { type: "hello"; data: { agents: number } }
  | { type: "failure_handled"; data: HandleFailureResult }
  | { type: "failure_dead_lettered"; data: FailureRow }
  | { type: "failure_replayed"; data: { id: number } }
  | { type: "proposal_applied"; data: ApplyOutcome }
  | { type: "proposal_rejected"; data: { proposal_id: number } }
  | { type: "proposal_reopened"; data: { proposal_id: number } }
  | { type: "proposal_rolled_back"; data: ApplyOutcome }
  | { type: "registry_reloaded"; data: { agents: number } };

export type MaestroEventType = MaestroEvent["type"];
