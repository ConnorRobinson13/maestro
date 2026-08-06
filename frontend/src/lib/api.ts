/**
 * Typed client for the Maestro host §7 HTTP contract.
 *
 * Every endpoint the host exposes (orchestrator/host/app.py) has a typed
 * function here. Write endpoints (approve/reject/rollback, DLQ, admin reload)
 * are operator-gated when the host sets MAESTRO_API_TOKEN — pass it once via
 * `setOperatorToken` and it is attached as `Authorization: Bearer <token>`.
 * Read endpoints are open.
 *
 * This is plumbing only: no UI, no React. Components built in the design phase
 * import these functions.
 */

import { API_BASE } from "./config";
import type {
  ApplyOutcome,
  ConverseResult,
  CostSummary,
  CreateModuleInput,
  EventRow,
  FailureRow,
  GlobalContextRow,
  MemoryRow,
  ModuleDetail,
  ModuleSummary,
  PatchModuleInput,
  ProposalDetail,
  ProposalRow,
  RunnableRow,
} from "./types";

// --------------------------------------------------------------------------- //
// Operator token — mirrors the UAT console's header token field. Persisted in
// localStorage so it survives reloads; held in memory on the server side.
// --------------------------------------------------------------------------- //
const TOKEN_KEY = "maestro.operatorToken";
let _token: string | null = null;

export function setOperatorToken(token: string | null): void {
  _token = token && token.length > 0 ? token : null;
  if (typeof window !== "undefined") {
    if (_token) window.localStorage.setItem(TOKEN_KEY, _token);
    else window.localStorage.removeItem(TOKEN_KEY);
  }
}

export function getOperatorToken(): string | null {
  if (_token !== null) return _token;
  if (typeof window !== "undefined") {
    _token = window.localStorage.getItem(TOKEN_KEY);
  }
  return _token;
}

/**
 * The failure text the host meant for a human, or null if it sent none.
 *
 * Two body shapes reach us: `HTTPException` sends `{"detail": "<string>"}`,
 * while the rollback route's drift guard sends the raw `ApplyOutcome` (a
 * `reason` field, no `detail` wrapper). Unwrapping both here is the whole
 * reason callers never have to.
 */
function reasonFromDetail(detail: unknown): string | null {
  if (detail && typeof detail === "object") {
    const r = (detail as Record<string, unknown>).reason;
    if (typeof r === "string" && r.length > 0) return r;
    return null;
  }
  if (typeof detail === "string" && detail.length > 0) return detail;
  return null;
}

/** Thrown for any non-2xx response; carries the status + parsed detail. */
export class ApiError extends Error {
  /**
   * The failure in operator-facing terms — already unwrapped from whichever
   * body shape the host used, falling back to this error's own message when
   * the host sent no human-readable text. Render this; don't re-read `detail`.
   */
  readonly reason: string;

  constructor(
    public status: number,
    public detail: unknown,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
    this.reason = reasonFromDetail(detail) ?? message;
  }
}

/**
 * A rollback was refused because the live runnable no longer matches what we
 * applied — the agent returned a `status: "conflict"` outcome (drift detected,
 * or a stale-anchor write race), which the host sends as HTTP 409 with the raw
 * `ApplyOutcome` as the body.
 *
 * These are the force-able conflicts, which is why they get their own type: the
 * rollback route's other 409s ("proposal is X — only an applied proposal can be
 * rolled back", "agent for this Module is not loaded") are ordinary
 * `ApiError`s, and forcing past them would only re-hit the same guard. Offer
 * `force` for this type and nothing else.
 */
export class DriftConflictError extends ApiError {
  constructor(
    public outcome: ApplyOutcome,
    message: string,
  ) {
    super(409, outcome, message);
    this.name = "DriftConflictError";
  }
}

/**
 * An operator-gated call was rejected for a missing or wrong operator token
 * (the host's `_operator_auth` dependency → 401). Only raised for calls this
 * client actually gated, so catching it means "set a token and retry", never
 * "the host is unhappy for some other reason".
 */
export class OperatorAuthRequiredError extends ApiError {
  constructor(detail: unknown, message: string) {
    super(401, detail, message);
    this.name = "OperatorAuthRequiredError";
  }
}

/**
 * True when the unwrapped body is a conflict outcome rather than an
 * `HTTPException` detail string.
 *
 * Takes the same unwrapped `detail` the rest of the error path uses, not the
 * raw response body: the host sends the outcome at the top level today, but
 * reading the raw body here while everything else reads `detail` is how a
 * later `{"detail": <outcome>}` would silently stop opening the force panel.
 */
function isConflictOutcomeBody(detail: unknown): boolean {
  return (
    !!detail &&
    typeof detail === "object" &&
    (detail as Record<string, unknown>).status === "conflict"
  );
}

async function request<T>(
  path: string,
  init: RequestInit & { auth?: boolean } = {},
): Promise<T> {
  const { auth, headers, ...rest } = init;
  const h = new Headers(headers);
  if (auth) {
    const token = getOperatorToken();
    if (token) h.set("Authorization", `Bearer ${token}`);
  }
  if (rest.body && !h.has("Content-Type")) {
    h.set("Content-Type", "application/json");
  }

  const res = await fetch(`${API_BASE}${path}`, { ...rest, headers: h });

  // 204 / empty body
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;

  if (!res.ok) {
    const detail = (data && (data.detail ?? data)) ?? res.statusText;
    const message = `${rest.method ?? "GET"} ${path} → ${res.status}: ${
      typeof detail === "string" ? detail : JSON.stringify(detail)
    }`;
    // The two failures callers branch on get their own types. Auth is keyed on
    // `auth` (not just the status) so a 401 from an open read — which no token
    // would fix — stays a generic ApiError.
    if (auth && res.status === 401) throw new OperatorAuthRequiredError(detail, message);
    if (res.status === 409 && isConflictOutcomeBody(detail)) {
      // Same cast the success path makes: this route serializes an
      // ApplyOutcome, and `status: "conflict"` is unique to it.
      throw new DriftConflictError(detail as ApplyOutcome, message);
    }
    throw new ApiError(res.status, detail, message);
  }
  return data as T;
}

// --------------------------------------------------------------------------- //
// Read surface
// --------------------------------------------------------------------------- //
/**
 * The database's migration version, as the host's startup schema guard read it.
 * `status` is why `ok` is false: `behind` (the DB is missing migrations the host
 * needs), `ahead` (the host is running code older than the DB — a stale
 * process), `drift` (an applied migration's file changed), `unavailable` (the
 * DB could not be read), `unchecked` (the guard is switched off).
 */
export type SchemaHealth = {
  status: "ok" | "behind" | "ahead" | "drift" | "unavailable" | "unchecked";
  applied: string | null;
  expected: string | null;
  pending: string[];
  ahead: string[];
  drifted: string[];
  detail: string;
};

// `schema` is optional so the cockpit still renders against a host predating it.
export const health = () =>
  request<{ ok: boolean; agents: number; schema?: SchemaHealth }>("/health");

export const listModules = () => request<ModuleSummary[]>("/modules");

/** Archived Modules only (Settings "Archived" list). Open read, like /modules. */
export const listArchivedModules = () =>
  request<ModuleSummary[]>("/modules?archived=true");

export const getModule = (moduleId: number) =>
  request<ModuleDetail>(`/modules/${moduleId}`);

export const listEvents = (
  moduleId: number,
  opts: { kind?: string; limit?: number } = {},
) => {
  const q = new URLSearchParams();
  if (opts.kind) q.set("kind", opts.kind);
  if (opts.limit != null) q.set("limit", String(opts.limit));
  const qs = q.toString();
  return request<EventRow[]>(`/modules/${moduleId}/events${qs ? `?${qs}` : ""}`);
};

export const listProposals = (
  moduleId: number,
  opts: { status?: string; limit?: number } = {},
) => {
  const q = new URLSearchParams();
  if (opts.status) q.set("status", opts.status);
  if (opts.limit != null) q.set("limit", String(opts.limit));
  const qs = q.toString();
  return request<ProposalRow[]>(
    `/modules/${moduleId}/proposals${qs ? `?${qs}` : ""}`,
  );
};

export const getProposal = (proposalId: number) =>
  request<ProposalDetail>(`/proposals/${proposalId}`);

/**
 * Per-Module memory panel (U-14). No `query` = recent items; with `query` =
 * semantic search (the host degrades to full-text search if its embedding
 * backend is down). Open read surface, like events/proposals.
 */
export const getModuleMemory = (
  moduleId: number,
  opts: { query?: string; limit?: number } = {},
) => {
  const q = new URLSearchParams();
  if (opts.query) q.set("query", opts.query);
  if (opts.limit != null) q.set("limit", String(opts.limit));
  const qs = q.toString();
  return request<MemoryRow[]>(`/modules/${moduleId}/memory${qs ? `?${qs}` : ""}`);
};

/**
 * List discoverable runnables in an engine workspace (U-13a/b onboarding).
 * Operator-gated: discovery exercises the engine credential server-side.
 * Omitted `workspace` = the host's global env default.
 */
export const listRunnables = (
  opts: { engine?: string; workspace?: string } = {},
) => {
  const q = new URLSearchParams();
  if (opts.engine) q.set("engine", opts.engine);
  if (opts.workspace) q.set("workspace", opts.workspace);
  const qs = q.toString();
  return request<RunnableRow[]>(`/runnables${qs ? `?${qs}` : ""}`, {
    auth: true,
  });
};

export const listDlq = (limit = 100) =>
  request<FailureRow[]>(`/dlq?limit=${limit}`, { auth: true });

/**
 * Per-Module LLM spend + fleet total (U-24). Summed server-side from event
 * payloads (`payload->'llm'`). Optional `since` (ISO-8601) windows to recent
 * spend. Open read surface, like /modules and the other cockpit reads.
 */
export const getCosts = (since?: string) => {
  const q = since ? `?since=${encodeURIComponent(since)}` : "";
  return request<CostSummary>(`/costs${q}`);
};

// --------------------------------------------------------------------------- //
// Write surface — operator-gated (the governance gate). THE only engine writes.
// --------------------------------------------------------------------------- //
export const approveProposal = (proposalId: number) =>
  request<ApplyOutcome>(`/proposals/${proposalId}/approve`, {
    method: "POST",
    auth: true,
  });

export const rejectProposal = (proposalId: number) =>
  request<{ proposal_id: number; status: "rejected" }>(
    `/proposals/${proposalId}/reject`,
    { method: "POST", auth: true },
  );

/**
 * Undo-reject (U-15): walk a rejected proposal back to pending. Writes
 * nothing to the engine — a revived stale proposal still 409s at the apply
 * gate's base_version anchor. Any non-rejected status is a 409.
 */
export const reopenProposal = (proposalId: number) =>
  request<{ proposal_id: number; status: "pending" }>(
    `/proposals/${proposalId}/reopen`,
    { method: "POST", auth: true },
  );

/**
 * Rollback an applied proposal. `force` overrides the drift-detection guard
 * (the most destructive primitive) — without it, a detected drift returns
 * status="conflict" (HTTP 409), which this client raises as a
 * `DriftConflictError` so callers can offer force for that failure alone.
 *
 * The host requires `force=true` to be paired with an explicit
 * `confirm=<proposalId>` echo (U-05). These overloads make that impossible to
 * miss at the call site: `rollbackProposal(id)` / `rollbackProposal(id, false)`
 * need nothing extra, but `rollbackProposal(id, true)` is a TYPE ERROR — the
 * `force: true` overload requires `confirm` as a third argument. U-09's UI
 * wires this up once it has an explicit operator confirmation step (e.g. the
 * operator retyping the proposal id); there is no safe default to fall back
 * to, so we don't provide one.
 */
export function rollbackProposal(
  proposalId: number,
  force?: false,
): Promise<ApplyOutcome>;
export function rollbackProposal(
  proposalId: number,
  force: true,
  confirm: number,
): Promise<ApplyOutcome>;
export function rollbackProposal(
  proposalId: number,
  force = false,
  confirm?: number,
): Promise<ApplyOutcome> {
  if (force && confirm === undefined) {
    // Defense in depth for callers that bypass the type check (e.g. a
    // dynamically-computed `force` typed as `boolean`, or `as any`).
    throw new Error(
      "rollbackProposal: force=true requires an explicit confirm=<proposalId> argument",
    );
  }
  return request<ApplyOutcome>(
    `/proposals/${proposalId}/rollback${
      force ? `?force=true&confirm=${confirm}` : ""
    }`,
    { method: "POST", auth: true },
  );
}

export const converse = (
  moduleId: number,
  message: string,
  allowInvoke = false,
) =>
  request<ConverseResult>(`/modules/${moduleId}/converse`, {
    method: "POST",
    body: JSON.stringify({ message, allow_invoke: allowInvoke }),
    auth: true,
  });

/**
 * Create a Module (U-13b onboarding). 201 → the new ModuleSummary; the host
 * validates the ref against live discovery (422), auto-assigns the composer
 * when omitted, and registers the agent live (broadcasts `registry_reloaded`).
 */
export const createModule = (body: CreateModuleInput) =>
  request<ModuleSummary>("/modules", {
    method: "POST",
    body: JSON.stringify(body),
    auth: true,
  });

/**
 * Partial config update (U-14 inline config editing). Send ONLY the fields to
 * change — the host applies exclude_unset semantics, reloads the registry
 * (the agent's next action sees the new config), and returns server truth.
 */
export const patchModule = (moduleId: number, body: PatchModuleInput) =>
  request<ModuleSummary>(`/modules/${moduleId}`, {
    method: "PATCH",
    body: JSON.stringify(body),
    auth: true,
  });

/**
 * Archive a Module — it leaves the board and its agent goes dormant (no
 * watching, no cost). Reversible; history is preserved. Operator-gated.
 */
export const archiveModule = (moduleId: number) =>
  request<ModuleSummary>(`/modules/${moduleId}/archive`, {
    method: "POST",
    auth: true,
  });

/** Restore an archived Module — back on the board, agent reloads. Operator-gated. */
export const unarchiveModule = (moduleId: number) =>
  request<ModuleSummary>(`/modules/${moduleId}/unarchive`, {
    method: "POST",
    auth: true,
  });

export const replayDlq = (failureId: number) =>
  request<FailureRow>(`/dlq/${failureId}/replay`, {
    method: "POST",
    auth: true,
  });

export const reloadRegistry = () =>
  request<{ agents: number }>("/admin/reload", { method: "POST", auth: true });

/**
 * Global operator context (U-20b) — one authored markdown blob injected
 * (nonce-fenced, length-capped) into every agent's diagnose/propose/converse
 * prompt. Read is open; writing is an operator action since the text rides
 * every LLM call the fleet makes.
 */
export const getGlobalContext = () =>
  request<GlobalContextRow>("/global-context");

export const putGlobalContext = (content: string) =>
  request<GlobalContextRow>("/global-context", {
    method: "PUT",
    body: JSON.stringify({ content }),
    auth: true,
  });
