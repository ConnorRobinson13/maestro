/**
 * Wire -> view-model adapters.
 *
 * `src/lib/types.ts` mirrors the Maestro host's §7 wire contract exactly.
 * `src/components/console/viewmodel.ts` defines the view-model shapes the
 * pixel-faithful console (`MaestroConsole.tsx`) was built against. This module
 * is the bridge between the two: pure functions that turn wire rows into the
 * console's view models, depending only on the exported *types* (`Mod`,
 * `Prop`, `EventItem`, `DlqItem`, `DiffRow`).
 *
 * `MaestroConsole.tsx` consumes these adapters for every screen (U-15) — they
 * are the console's only source of data.
 *
 * ID convention: the console renders human-readable string ids
 * ("mod_03", "P-3001", "dlq_01"). Wire ids are numeric. We map deterministically:
 *   module id     N -> "mod_{N}"
 *   proposal id   N -> "P-{N}"
 *   failure/dlq id N -> "dlq_{N}"
 * These are stable (same input always produces the same string) and
 * collision-free across id spaces (distinct prefixes), but the exact string
 * format is a judgment call — see the adapt-mapping review notes.
 */

import { parseUnifiedDiff } from "./diff";
import type {
  ApplyOutcome,
  EventRow,
  FailureRow,
  ModuleDetail,
  ModuleSummary,
  ProposalDetail,
  ProposalRow,
  ProposalStatus,
} from "./types";
import type {
  DiffRow as ConsoleDiffRow,
  DlqItem,
  EventItem,
  Mod,
  Prop,
} from "@/components/console/viewmodel";

// --------------------------------------------------------------------------- //
// Id helpers
// --------------------------------------------------------------------------- //

export const toModuleId = (id: number): string => `mod_${id}`;
export const toProposalId = (id: number): string => `P-${id}`;
export const toDlqId = (id: number): string => `dlq_${id}`;

/**
 * Inverse of `toModuleId`/`toProposalId` — the console (`MaestroConsole.tsx`)
 * navigates its own view-model ids ("mod_3", "P-3001") but the host's read
 * endpoints (`getModule`, `getProposal`) take the underlying numeric wire id.
 * Throws on a string that doesn't match the expected `{prefix}{number}`
 * shape, since a bad id here means a navigation bug, not recoverable input.
 */
export function fromModuleId(id: string): number {
  const n = Number(id.replace(/^mod_/, ""));
  if (!Number.isFinite(n)) throw new Error(`fromModuleId: not a module id: ${id}`);
  return n;
}

export function fromProposalId(id: string): number {
  const n = Number(id.replace(/^P-/, ""));
  if (!Number.isFinite(n)) throw new Error(`fromProposalId: not a proposal id: ${id}`);
  return n;
}

/** Inverse of `toDlqId` — the console's DLQ screen navigates its own
 * view-model id ("dlq_5") but `replayDlq` takes the underlying numeric wire
 * failure id. */
export function fromDlqId(id: string): number {
  const n = Number(id.replace(/^dlq_/, ""));
  if (!Number.isFinite(n)) throw new Error(`fromDlqId: not a dlq id: ${id}`);
  return n;
}

// --------------------------------------------------------------------------- //
// Time formatting
// --------------------------------------------------------------------------- //

/** Relative-past text ("38s ago", "2m ago", "yesterday", ...). `null`/invalid -> "—". */
export function formatRelativeTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "—";
  const diffMs = Date.now() - t;
  if (diffMs < 0) return "just now"; // clock skew guard
  const secs = Math.round(diffMs / 1000);
  if (secs < 10) return "just now";
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.round(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days === 1) return "yesterday";
  if (days < 7) return `${days}d ago`;
  const weeks = Math.round(days / 7);
  return `${weeks}w ago`;
}

/** Relative-future text ("in 4m", "in 2h", ...). `null`/invalid/past -> "—". */
export function formatRelativeFuture(iso: string | null | undefined): string {
  if (!iso) return "—";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "—";
  const diffMs = t - Date.now();
  if (diffMs <= 0) return "—";
  const mins = Math.round(diffMs / 60000);
  if (mins < 1) return "in <1m";
  if (mins < 60) return `in ${mins}m`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `in ${hours}h`;
  const days = Math.round(hours / 24);
  return `in ${days}d`;
}

// --------------------------------------------------------------------------- //
// Module: ModuleSummary -> Mod, ModuleDetail -> (Mod + events)
// --------------------------------------------------------------------------- //

/**
 * `ModuleSummary` (the `/modules` list endpoint) carries no proposal-count or
 * last-activity fields — that history only comes back on `ModuleDetail`
 * (`recent_events`/`recent_proposals`). At summary granularity we render a
 * best-effort placeholder (`pending: 0`, `prop: null`, generic `last` text)
 * rather than fabricate numbers; `adaptModuleDetail` below produces the
 * full-fidelity `Mod` once the detail payload is available.
 */
export function adaptModuleSummary(summary: ModuleSummary): Mod {
  return {
    id: toModuleId(summary.id),
    name: summary.name,
    composer: summary.composer_name ?? "unassigned",
    runnable: summary.runnable_ref ?? "",
    // Normalised at this boundary so display, filter chips, and the filter
    // predicate all agree — a null adapter must not render "windmill" in the
    // row yet fail to match the "windmill" chip (review finding, U-16).
    engine: summary.engine_adapter ?? "windmill",
    workspace: summary.engine_workspace ?? null,
    // apply_zone is nullable on the wire (module not yet configured); default
    // to the most conservative zone rather than silently treating it as green.
    applyZone: summary.apply_zone ?? "red",
    // ModuleStatus ("green" | "yellow" | "red" | "offline") is structurally
    // identical to the console's Zone type — direct passthrough.
    status: summary.status,
    agentLoaded: summary.agent_loaded,
    pending: 0,
    prop: null,
    last: summary.agent_loaded ? "No recent activity" : "Agent not loaded",
    updated: formatRelativeTime(summary.updated_at ?? summary.created_at),
  };
}

/** Picks the item with the greatest `created_at` (ISO-8601 strings compare lexicographically); falls back to array order if timestamps are absent, rather than assuming a particular sort order from the host. */
function latestByCreatedAt<T extends { created_at: string | null }>(
  items: T[],
): T | null {
  if (items.length === 0) return null;
  return items.reduce<T | null>((best, cur) => {
    if (!best) return cur;
    if (!cur.created_at) return best;
    if (!best.created_at) return cur;
    return cur.created_at > best.created_at ? cur : best;
  }, null);
}

export interface AdaptedModuleDetail {
  mod: Mod;
  events: EventItem[];
  failures: FailureStripItem[];
  /** Raw `compute_config` from the wire — the console's `Mod` view-model
   * doesn't carry it, but the inline config editor (U-14) prefills from and
   * diffs against it. */
  compute: Record<string, unknown>;
}

// --------------------------------------------------------------------------- //
// Recent-failures strip (U-14): failure event + its resolution outcome
// --------------------------------------------------------------------------- //

/** Resolution of one recent failure: `"open"` = no proposal drafted (yet). */
export type FailureOutcome = "open" | ProposalStatus;

export interface FailureStripItem {
  eventId: number;
  summary: string;
  t: string;
  outcome: FailureOutcome;
  /** Console proposal id ("P-12") of the driving proposal, when one exists. */
  proposalId: string | null;
}

/** Operator-facing label for a strip outcome chip. */
export function failureOutcomeLabel(outcome: FailureOutcome): string {
  const M: Partial<Record<FailureOutcome, string>> = {
    open: "Open",
    pending: "Proposed",
    approved: "Approved",
    applied: "Applied",
    rolled_back: "Rolled back",
    rejected: "Rejected",
    conflict: "Conflict",
    failed: "Apply failed",
    blocked: "Blocked",
  };
  return M[outcome] ?? outcome;
}

/**
 * Pair each `kind === "failure"` event with the proposal it drove
 * (`proposal.event_id` anchors a proposal to its originating failure event —
 * see module_agent.propose). Source order is preserved (the host returns
 * events newest-first); a failure with several proposals shows the latest
 * one's status. No proposal = still "open".
 *
 * Window assumption: both `recent_events` and `recent_proposals` are the
 * host's last-10 — a failure whose proposal has aged out of the proposal
 * window reads as "open". In practice the two advance together (proposals
 * are minted from failures), so divergence is an edge case, not the norm.
 */
export function adaptFailureStrip(detail: ModuleDetail): FailureStripItem[] {
  return detail.recent_events
    .filter((e) => e.kind === "failure")
    .map((e) => {
      const driving = latestByCreatedAt(
        detail.recent_proposals.filter((p) => p.event_id === e.id),
      );
      return {
        eventId: e.id,
        summary: e.summary ?? "",
        t: formatRelativeTime(e.created_at),
        outcome: driving ? (driving.status ?? "pending") : "open",
        proposalId: driving ? toProposalId(driving.id) : null,
      };
    });
}

/**
 * `ModuleDetail` -> `{ mod, events }`. `mod.pending`/`mod.prop` are derived
 * by counting/selecting `status === "pending"` proposals in
 * `recent_proposals`; `mod.last`/`mod.updated` are taken from the most
 * recent event (by `created_at`), falling back to the summary-level
 * placeholder text if there are no events yet.
 */
export function adaptModuleDetail(detail: ModuleDetail): AdaptedModuleDetail {
  const base = adaptModuleSummary(detail);
  const moduleId = base.id;

  const pending = detail.recent_proposals.filter((p) => p.status === "pending");
  const latestPending = latestByCreatedAt(pending);
  const latestEvent = latestByCreatedAt(detail.recent_events);

  const mod: Mod = {
    ...base,
    pending: pending.length,
    prop: latestPending ? toProposalId(latestPending.id) : null,
    last: latestEvent?.summary ?? base.last,
    updated: latestEvent ? formatRelativeTime(latestEvent.created_at) : base.updated,
  };

  const events = detail.recent_events.map((e) => adaptEventRow(e, moduleId));

  return {
    mod,
    events,
    failures: adaptFailureStrip(detail),
    compute: detail.compute ?? {},
  };
}

// --------------------------------------------------------------------------- //
// Event: EventRow -> EventItem
// --------------------------------------------------------------------------- //

/**
 * Best-effort extraction of the console's short "meta" line (e.g. "run
 * wf_5Yc1_88aa", "snapshot snap_39f1") from the untyped `payload` bag.
 * `EventRow.payload` is `Record<string, unknown>` on the wire with no fixed
 * schema across event kinds, so this is necessarily heuristic: it looks for
 * a handful of common identifier keys and renders the first one found.
 * Flagged as a review point — a structured `meta`/`label` field from the
 * host would make this exact instead of best-effort.
 */
function deriveEventMeta(event: EventRow): string {
  const payload = event.payload ?? {};
  const keys = [
    "run_id",
    "job_id",
    "snapshot_id",
    "proposal_id",
    "agent",
    "source",
  ];
  for (const key of keys) {
    const v = payload[key];
    if (typeof v === "string" && v.length > 0) return v;
    if (typeof v === "number") return String(v);
  }
  return "";
}

/**
 * `EventRow` -> `EventItem`. `moduleId` is the already-adapted string module
 * id (`toModuleId(event.module_id)` is used if omitted, for standalone use).
 */
export function adaptEventRow(event: EventRow, moduleId?: string): EventItem {
  return {
    mod: moduleId ?? toModuleId(event.module_id),
    kind: event.kind,
    summary: event.summary ?? "",
    meta: deriveEventMeta(event),
    t: formatRelativeTime(event.created_at),
  };
}

// --------------------------------------------------------------------------- //
// Proposal: ProposalRow / ProposalDetail -> Prop
// --------------------------------------------------------------------------- //

/**
 * `Prop.module`/`Prop.composer`/`Prop.runnable` are denormalized display
 * fields that don't exist on `ProposalRow`/`ProposalDetail` (only
 * `module_id` does) — the caller supplies the owning module's context
 * (typically already-fetched via `adaptModuleSummary`/`adaptModuleDetail`).
 */
export interface ProposalModuleContext {
  name: string;
  composer: string | null;
  runnableRef: string | null;
}

function formatBaseVersion(v: string | number | null): string {
  if (v == null) return "";
  return typeof v === "number" ? `v${v}` : v;
}

/**
 * The console's `Prop.runnable` is a *file-level* path
 * ("f/ironman/news.flow/fetch_articles_from_hn_and_rss_feeds.ts") — more
 * specific than the module-level `runnable_ref`
 * ("f/ironman/news") the wire contract exposes. There is no dedicated wire
 * field for this file path today, so it's derived from the diff's first
 * hunk header (`@@ -a,b +c,d @@ <filename>`). Falls back to the bare module runnable ref
 * if the diff has no hunk header / filename suffix. Flagged as a review
 * point — a dedicated `file_path` field on `ProposalRow` would make this
 * exact instead of inferred.
 */
function deriveRunnable(moduleRunnableRef: string, diff: string | null): string {
  const filename = extractFirstHunkFilename(diff);
  if (!filename) return moduleRunnableRef;
  if (!moduleRunnableRef) return filename;
  return `${moduleRunnableRef}.flow/${filename}`;
}

const HUNK_HEADER_WITH_NAME_RE = /^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@\s*(.+)$/m;

function extractFirstHunkFilename(diff: string | null): string | null {
  if (!diff) return null;
  const match = diff.match(HUNK_HEADER_WITH_NAME_RE);
  const name = match?.[1]?.trim();
  return name && name.length > 0 ? name : null;
}

function baseProp(
  row: ProposalRow,
  ctx: ProposalModuleContext,
): Omit<Prop, "src"> {
  return {
    id: toProposalId(row.id),
    moduleId: toModuleId(row.module_id),
    module: ctx.name,
    composer: ctx.composer ?? "unassigned",
    runnable: deriveRunnable(ctx.runnableRef ?? "", row.diff),
    base: formatBaseVersion(row.base_version),
    confidence: row.confidence ?? 0,
    // Missing impact means the host hasn't classified this proposal yet;
    // default to "yellow" (review-required) rather than silently green.
    impact: row.impact ?? "yellow",
    // Server truth (U-15): the zone the gate will enforce, computed host-side
    // with the gate's own formula — a passthrough, never a client recompute.
    effective: row.effective_zone ?? "yellow",
    // Server truth (#144): whether this verdict is "could not assess" or
    // "assessed and risky". A missing flag means the host predates the field —
    // report the plain zone rather than claiming either way.
    unassessable: row.unassessable ?? false,
    status: row.status ?? "pending",
    created: formatRelativeTime(row.created_at),
    reasons: row.impact_reasons,
    rationale: row.rationale ?? "",
    diff: parseUnifiedDiff(row.diff) as ConsoleDiffRow[],
  };
}

const HUNK_HEADER_NUMS_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

/**
 * The console's diff renderer (`viewmodel.ts` — `buildDiff`) needs the
 * starting old/new line numbers to run its per-row counters from. A diff's own
 * first `"hunk"` row already carries them (`@@ -a,b +c,d @@ ...`), so we parse
 * it directly rather than keeping a parallel per-proposal lookup table. Falls
 * back to `[1, 1]` when there's no hunk row or its header doesn't parse.
 */
export function extractHunkStart(diff: ConsoleDiffRow[]): [number, number] {
  const hunkRow = diff.find(([kind]) => kind === "hunk");
  if (!hunkRow) return [1, 1];
  const match = hunkRow[1].match(HUNK_HEADER_NUMS_RE);
  if (!match) return [1, 1];
  return [Number(match[1]), Number(match[2])];
}

/** `ProposalRow` (list endpoints) -> `Prop`. No `new_content` on this shape, so `src` is `""`. */
export function adaptProposalRow(
  row: ProposalRow,
  ctx: ProposalModuleContext,
): Prop {
  return { ...baseProp(row, ctx), src: "" };
}

/** `ProposalDetail` (single-proposal GET) -> `Prop`, with `src` from `new_content`. */
export function adaptProposalDetail(
  detail: ProposalDetail,
  ctx: ProposalModuleContext,
): Prop {
  return { ...baseProp(detail, ctx), src: detail.new_content ?? "" };
}

// --------------------------------------------------------------------------- //
// Failure queue: FailureRow -> DlqItem
// --------------------------------------------------------------------------- //

export function adaptFailureRow(row: FailureRow): DlqItem {
  return {
    id: toDlqId(row.id),
    engine: row.engine ?? "",
    runnable: row.runnable_ref ?? "",
    job: row.job_id ?? "",
    status: row.status ?? "",
    attempts: row.attempts ?? 0,
    error: row.last_error ?? "",
    next: formatRelativeFuture(row.next_attempt_at),
  };
}

// --------------------------------------------------------------------------- //
// Apply/rollback outcome: ApplyOutcome -> the console's outcome-banner shape
// --------------------------------------------------------------------------- //

/** Kind of write action that produced an `ApplyOutcome` — `approveProposal` or `rollbackProposal`. */
export type ApplyAction = "approve" | "rollback";

/** View-model for the operator-decision outcome banner (`MaestroConsole.tsx`). */
export interface ActionOutcomeView {
  status: string;
  version?: string;
  snapshot?: string;
  reason: string;
}

/**
 * The one banner for a rejected proposal. Rejection has no `ApplyOutcome` to
 * adapt — nothing was written — so it is a constant rather than a mapper, and
 * it lives here because BOTH paths that produce it (the operator's own reject,
 * and the host's `proposal_rejected` delta) must read identically.
 */
export const REJECTED_OUTCOME: ActionOutcomeView = {
  status: "rejected",
  reason: "Rejected by operator — nothing written",
};

/**
 * `serialize.apply_outcome_out` reuses the SAME `ApplyStatus` ("applied" |
 * "queued" | "blocked" | "conflict" | "failed" | "no_op") for both a
 * successful Apply AND a successful rollback — a rolled-back proposal comes
 * back as `status="applied"` (module_agent.rollback: "the rollback write
 * IS an apply of the previous version"). The console needs to tell these
 * apart in its UI (an Apply shows "Applied to engine"; a rollback shows
 * "Rolled back"), so this mapper folds the *action* that produced the
 * outcome into the displayed status: `action === "rollback"` remaps a
 * bare "applied" onto "rolled_back". Every other status (queued / blocked /
 * conflict / failed / no_op) passes through unchanged — those are already
 * unambiguous regardless of which action produced them.
 */
export function adaptApplyOutcome(
  outcome: ApplyOutcome,
  action: ApplyAction,
): ActionOutcomeView {
  const status =
    action === "rollback" && outcome.status === "applied"
      ? "rolled_back"
      : outcome.status;
  return {
    status,
    version:
      outcome.new_version != null ? formatBaseVersion(outcome.new_version) : undefined,
    snapshot: outcome.snapshot_id != null ? `snap_${outcome.snapshot_id}` : undefined,
    reason: outcome.reason ?? "",
  };
}
