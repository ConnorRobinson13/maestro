import { describe, expect, it } from "vitest";
import {
  adaptApplyOutcome,
  adaptEventRow,
  adaptFailureRow,
  adaptModuleDetail,
  adaptModuleSummary,
  adaptProposalDetail,
  adaptProposalRow,
  extractHunkStart,
  formatRelativeFuture,
  formatRelativeTime,
  fromModuleId,
  fromProposalId,
  toDlqId,
  toModuleId,
  toProposalId,
} from "../adapt";
import type {
  ApplyOutcome,
  EventRow,
  FailureRow,
  ModuleDetail,
  ModuleSummary,
  ProposalDetail,
  ProposalRow,
} from "../types";

// --------------------------------------------------------------------------- //
// Sample wire payloads — shaped to mirror types.ts exactly.
// --------------------------------------------------------------------------- //

const NOW = new Date("2026-07-06T12:00:00.000Z");

function iso(offsetMs: number): string {
  return new Date(NOW.getTime() + offsetMs).toISOString();
}

const moduleSummary: ModuleSummary = {
  id: 3,
  name: "news-digest",
  composer_name: "Chopin",
  engine_adapter: "windmill",
  engine_workspace: null,
  runnable_ref: "f/ironman/news",
  apply_zone: "yellow",
  agent_loaded: true,
  status: "red",
  compute: {},
  created_at: iso(-1_000_000_000),
  updated_at: iso(-60_000),
  archived_at: null,
};

const eventRowFailure: EventRow = {
  id: 501,
  module_id: 3,
  kind: "failure",
  summary: "Run failed · TypeError: Cannot read properties of undefined (reading 'items')",
  payload: { run_id: "wf_5Yc1_88aa" },
  created_at: iso(0),
};

const eventRowDiagnosis: EventRow = {
  id: 500,
  module_id: 3,
  kind: "diagnosis",
  summary: "Root cause: feed endpoint returned HTTP 503; parseFeed(xml) was null",
  payload: {},
  created_at: iso(-38_000),
};

const proposalRowPending: ProposalRow = {
  id: 3001,
  module_id: 3,
  event_id: 501,
  diff: "@@ -1,11 +1,17 @@ fetch_articles_from_hn_and_rss_feeds.ts\n ctx line\n-old line\n+new line\n",
  rationale: "Wrap each feed fetch in try/catch and null-guard items.",
  confidence: 0.86,
  status: "pending",
  base_version: 17,
  impact: "yellow",
  effective_zone: "yellow",
  impact_reasons: ["Modifies failure-path control flow (adds try / catch)"],
  unassessable: false,
  created_at: iso(-38_000),
  reviewed_at: null,
  applied_at: null,
};

const proposalDetail: ProposalDetail = {
  ...proposalRowPending,
  new_content: "export async function main() { /* patched */ }",
};

const failureRow: FailureRow = {
  id: 1,
  module_id: 3,
  engine: "windmill",
  runnable_ref: "f/ironman/news",
  job_id: "j_9Fk2_88aa",
  status: "failed",
  attempts: 5,
  last_error: "feed timeout after 30s",
  next_attempt_at: null,
  created_at: iso(-1_000_000),
  updated_at: iso(-1_000_000),
};

const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [eventRowFailure, eventRowDiagnosis],
  recent_proposals: [proposalRowPending],
};

// --------------------------------------------------------------------------- //
// Id helpers
// --------------------------------------------------------------------------- //

describe("id helpers", () => {
  it("map numeric wire ids to stable, prefixed strings", () => {
    expect(toModuleId(3)).toBe("mod_3");
    expect(toProposalId(3001)).toBe("P-3001");
    expect(toDlqId(1)).toBe("dlq_1");
  });

  it("fromModuleId/fromProposalId invert toModuleId/toProposalId", () => {
    expect(fromModuleId(toModuleId(3))).toBe(3);
    expect(fromProposalId(toProposalId(3001))).toBe(3001);
  });

  it("fromModuleId/fromProposalId throw on an unrecognized shape", () => {
    expect(() => fromModuleId("not-a-mod-id")).toThrow();
    expect(() => fromProposalId("not-a-proposal-id")).toThrow();
  });
});

// --------------------------------------------------------------------------- //
// Time formatting
// --------------------------------------------------------------------------- //

describe("formatRelativeTime", () => {
  it("returns '—' for null/invalid input", () => {
    expect(formatRelativeTime(null)).toBe("—");
    expect(formatRelativeTime(undefined)).toBe("—");
    expect(formatRelativeTime("not-a-date")).toBe("—");
  });

  it("formats seconds/minutes/hours ago", () => {
    const now = Date.now();
    expect(formatRelativeTime(new Date(now - 5_000).toISOString())).toBe("just now");
    expect(formatRelativeTime(new Date(now - 38_000).toISOString())).toBe("38s ago");
    expect(formatRelativeTime(new Date(now - 2 * 60_000).toISOString())).toBe("2m ago");
    expect(formatRelativeTime(new Date(now - 3 * 3_600_000).toISOString())).toBe("3h ago");
  });
});

describe("formatRelativeFuture", () => {
  it("returns '—' for null/invalid/past timestamps", () => {
    expect(formatRelativeFuture(null)).toBe("—");
    expect(formatRelativeFuture("garbage")).toBe("—");
    expect(formatRelativeFuture(new Date(Date.now() - 60_000).toISOString())).toBe("—");
  });

  it("formats a future timestamp as 'in Nm'", () => {
    const future = new Date(Date.now() + 4 * 60_000).toISOString();
    expect(formatRelativeFuture(future)).toBe("in 4m");
  });
});

// --------------------------------------------------------------------------- //
// Module mappers
// --------------------------------------------------------------------------- //

describe("adaptModuleSummary", () => {
  it("maps every ModuleSummary field to the console's Mod shape", () => {
    const mod = adaptModuleSummary(moduleSummary);

    expect(mod.id).toBe("mod_3");
    expect(mod.name).toBe("news-digest");
    expect(mod.composer).toBe("Chopin");
    expect(mod.runnable).toBe("f/ironman/news");
    expect(mod.applyZone).toBe("yellow");
    expect(mod.status).toBe("red");
    expect(mod.agentLoaded).toBe(true);
    // ModuleSummary carries no proposal-count fields — summary-level mapping
    // is necessarily a placeholder until ModuleDetail is available.
    expect(mod.pending).toBe(0);
    expect(mod.prop).toBeNull();
    expect(typeof mod.last).toBe("string");
    expect(mod.updated).not.toBe("");
  });

  it("defaults a null apply_zone to the conservative 'red' zone", () => {
    const mod = adaptModuleSummary({ ...moduleSummary, apply_zone: null });
    expect(mod.applyZone).toBe("red");
  });

  it("defaults a null composer_name to 'unassigned'", () => {
    const mod = adaptModuleSummary({ ...moduleSummary, composer_name: null });
    expect(mod.composer).toBe("unassigned");
  });

  it("surfaces 'Agent not loaded' when agent_loaded is false", () => {
    const mod = adaptModuleSummary({ ...moduleSummary, agent_loaded: false });
    expect(mod.last).toBe("Agent not loaded");
  });
});

describe("adaptModuleDetail", () => {
  it("derives pending count + latest proposal id from recent_proposals", () => {
    const { mod } = adaptModuleDetail(moduleDetail);
    expect(mod.pending).toBe(1);
    expect(mod.prop).toBe("P-3001");
  });

  it("derives last/updated from the most-recent event by created_at", () => {
    const { mod } = adaptModuleDetail(moduleDetail);
    expect(mod.last).toBe(eventRowFailure.summary);
    expect(mod.updated).toBe(formatRelativeTime(eventRowFailure.created_at));
  });

  it("ignores non-pending proposals when counting", () => {
    const detail: ModuleDetail = {
      ...moduleDetail,
      recent_proposals: [{ ...proposalRowPending, status: "applied" }],
    };
    const { mod } = adaptModuleDetail(detail);
    expect(mod.pending).toBe(0);
    expect(mod.prop).toBeNull();
  });

  it("maps recent_events through adaptEventRow, tagged with the adapted module id", () => {
    const { mod, events } = adaptModuleDetail(moduleDetail);
    expect(events).toHaveLength(2);
    expect(events.every((e) => e.mod === mod.id)).toBe(true);
    expect(events.map((e) => e.kind)).toEqual(
      expect.arrayContaining(["failure", "diagnosis"]),
    );
  });

  it("falls back to summary-level placeholders when there is no event history", () => {
    const detail: ModuleDetail = { ...moduleDetail, recent_events: [], recent_proposals: [] };
    const { mod, events } = adaptModuleDetail(detail);
    expect(events).toEqual([]);
    expect(mod.last).toBe("No recent activity");
  });
});

// --------------------------------------------------------------------------- //
// Event mapper
// --------------------------------------------------------------------------- //

describe("adaptEventRow", () => {
  it("maps id/kind/summary/timestamp and extracts a payload identifier for meta", () => {
    const item = adaptEventRow(eventRowFailure);
    expect(item.mod).toBe("mod_3");
    expect(item.kind).toBe("failure");
    expect(item.summary).toBe(eventRowFailure.summary);
    expect(item.meta).toBe("wf_5Yc1_88aa");
    expect(item.t).toBe(formatRelativeTime(eventRowFailure.created_at));
  });

  it("uses an explicitly-passed module id over the row's own module_id", () => {
    const item = adaptEventRow(eventRowFailure, "mod_override");
    expect(item.mod).toBe("mod_override");
  });

  it("falls back to an empty summary/meta when the wire fields are null/absent", () => {
    const row: EventRow = { ...eventRowDiagnosis, summary: null, payload: {} };
    const item = adaptEventRow(row);
    expect(item.summary).toBe("");
    expect(item.meta).toBe("");
  });
});

// --------------------------------------------------------------------------- //
// Proposal mappers
// --------------------------------------------------------------------------- //

const moduleCtx = { name: "news-digest", composer: "Chopin", runnableRef: "f/ironman/news" };

describe("adaptProposalRow", () => {
  it("maps every ProposalRow field to the console's Prop shape", () => {
    const prop = adaptProposalRow(proposalRowPending, moduleCtx);

    expect(prop.id).toBe("P-3001");
    expect(prop.moduleId).toBe("mod_3");
    expect(prop.module).toBe("news-digest");
    expect(prop.composer).toBe("Chopin");
    expect(prop.base).toBe("v17");
    expect(prop.confidence).toBe(0.86);
    expect(prop.impact).toBe("yellow");
    expect(prop.status).toBe("pending");
    expect(prop.reasons).toEqual(proposalRowPending.impact_reasons);
    expect(prop.rationale).toBe(proposalRowPending.rationale);
    expect(prop.src).toBe("");
  });

  it("derives the file-level runnable path from the diff's hunk header", () => {
    const prop = adaptProposalRow(proposalRowPending, moduleCtx);
    expect(prop.runnable).toBe(
      "f/ironman/news.flow/fetch_articles_from_hn_and_rss_feeds.ts",
    );
  });

  it("falls back to the bare module runnable ref when the diff has no hunk header", () => {
    const prop = adaptProposalRow({ ...proposalRowPending, diff: null }, moduleCtx);
    expect(prop.runnable).toBe("f/ironman/news");
  });

  it("parses the diff string into DiffRow[] via the shared diff parser", () => {
    const prop = adaptProposalRow(proposalRowPending, moduleCtx);
    expect(prop.diff[0]).toEqual([
      "hunk",
      "@@ -1,11 +1,17 @@ fetch_articles_from_hn_and_rss_feeds.ts",
    ]);
    expect(prop.diff).toContainEqual(["add", "new line"]);
    expect(prop.diff).toContainEqual(["del", "old line"]);
  });

  it("defaults a null impact to 'yellow' and a null status to 'pending'", () => {
    const prop = adaptProposalRow(
      { ...proposalRowPending, impact: null, status: null },
      moduleCtx,
    );
    expect(prop.impact).toBe("yellow");
    expect(prop.status).toBe("pending");
  });

  it("carries the server's unassessable flag through (#144)", () => {
    // "I could not assess this" and "I assessed this and it is risky" are
    // different facts; the server discriminates and the console renders it.
    const blind = adaptProposalRow(
      { ...proposalRowPending, impact: "red", effective_zone: "red", unassessable: true },
      moduleCtx,
    );
    expect(blind.unassessable).toBe(true);
    // The zone math is untouched — it still blocks.
    expect(blind.effective).toBe("red");

    const risky = adaptProposalRow(
      { ...proposalRowPending, impact: "red", effective_zone: "red" },
      moduleCtx,
    );
    expect(risky.unassessable).toBe(false);
  });

  it("treats a missing unassessable field as false, never unknown", () => {
    const row = { ...proposalRowPending } as Partial<ProposalRow>;
    delete row.unassessable;
    expect(adaptProposalRow(row as ProposalRow, moduleCtx).unassessable).toBe(false);
  });

  it("stringifies a string base_version verbatim (no double 'v' prefix)", () => {
    const prop = adaptProposalRow({ ...proposalRowPending, base_version: "v17" }, moduleCtx);
    expect(prop.base).toBe("v17");
  });

  it("defaults a null composer in the module context to 'unassigned'", () => {
    const prop = adaptProposalRow(proposalRowPending, { ...moduleCtx, composer: null });
    expect(prop.composer).toBe("unassigned");
  });
});

describe("adaptProposalDetail", () => {
  it("fills src from new_content", () => {
    const prop = adaptProposalDetail(proposalDetail, moduleCtx);
    expect(prop.src).toBe(proposalDetail.new_content);
  });

  it("falls back to an empty src when new_content is null", () => {
    const prop = adaptProposalDetail({ ...proposalDetail, new_content: null }, moduleCtx);
    expect(prop.src).toBe("");
  });
});

// --------------------------------------------------------------------------- //
// Hunk-start extraction (feeds `viewmodel.ts`'s `buildDiff` line counters)
// --------------------------------------------------------------------------- //

describe("extractHunkStart", () => {
  it("parses the old/new starting line numbers from the first hunk row", () => {
    const prop = adaptProposalRow(proposalRowPending, moduleCtx);
    expect(extractHunkStart(prop.diff)).toEqual([1, 1]);
  });

  it("parses larger starting line numbers", () => {
    const prop = adaptProposalRow(
      { ...proposalRowPending, diff: "@@ -22,5 +22,8 @@ save_invoice.ts\n ctx\n" },
      moduleCtx,
    );
    expect(extractHunkStart(prop.diff)).toEqual([22, 22]);
  });

  it("falls back to [1, 1] when there is no hunk row", () => {
    expect(extractHunkStart([["ctx", "no hunk here"]])).toEqual([1, 1]);
    expect(extractHunkStart([])).toEqual([1, 1]);
  });
});

// --------------------------------------------------------------------------- //
// Failure-queue mapper
// --------------------------------------------------------------------------- //

describe("adaptFailureRow", () => {
  it("maps every FailureRow field to the console's DlqItem shape", () => {
    const item = adaptFailureRow(failureRow);
    expect(item.id).toBe("dlq_1");
    expect(item.engine).toBe("windmill");
    expect(item.runnable).toBe("f/ironman/news");
    expect(item.job).toBe("j_9Fk2_88aa");
    expect(item.status).toBe("failed");
    expect(item.attempts).toBe(5);
    expect(item.error).toBe("feed timeout after 30s");
    expect(item.next).toBe("—");
  });

  it("formats a future next_attempt_at as 'in Nm'", () => {
    const item = adaptFailureRow({
      ...failureRow,
      next_attempt_at: new Date(Date.now() + 4 * 60_000).toISOString(),
    });
    expect(item.next).toBe("in 4m");
  });

  it("defaults null attempts/engine/runnable/job/error to 0/empty string", () => {
    const item = adaptFailureRow({
      ...failureRow,
      attempts: null,
      engine: null,
      runnable_ref: null,
      job_id: null,
      last_error: null,
      status: null,
    });
    expect(item.attempts).toBe(0);
    expect(item.engine).toBe("");
    expect(item.runnable).toBe("");
    expect(item.job).toBe("");
    expect(item.error).toBe("");
    expect(item.status).toBe("");
  });
});

// --------------------------------------------------------------------------- //
// Apply/rollback outcome mapper
// --------------------------------------------------------------------------- //

function outcome(overrides: Partial<ApplyOutcome> = {}): ApplyOutcome {
  return {
    status: "applied",
    zone: "green",
    zone_basis: "effective",
    proposal_id: 3001,
    snapshot_id: 42,
    new_version: 6,
    reason: "applied",
    ...overrides,
  };
}

describe("adaptApplyOutcome", () => {
  it("approve + applied -> applied (an Apply keeps its own status)", () => {
    const view = adaptApplyOutcome(outcome({ status: "applied", reason: "Patched live runnable via Windmill REST" }), "approve");
    expect(view.status).toBe("applied");
    expect(view.reason).toBe("Patched live runnable via Windmill REST");
  });

  it("rollback + applied -> rolled_back (the ONLY remap — the server reuses 'applied' for a successful rollback)", () => {
    const view = adaptApplyOutcome(outcome({ status: "applied", reason: "rolled back" }), "rollback");
    expect(view.status).toBe("rolled_back");
    expect(view.reason).toBe("rolled back");
  });

  it("rollback + no_op passes through unchanged (idempotent rollback — already at snapshot)", () => {
    const view = adaptApplyOutcome(
      outcome({ status: "no_op", snapshot_id: null, new_version: null, reason: "already at snapshot state — no write needed" }),
      "rollback",
    );
    expect(view.status).toBe("no_op");
    expect(view.reason).toBe("already at snapshot state — no write needed");
  });

  it("rollback + blocked passes through unchanged (only 'applied' is action-dependent)", () => {
    const view = adaptApplyOutcome(
      outcome({ status: "blocked", snapshot_id: null, new_version: null, reason: "apply_zone=red — rollback blocked by Module ceiling" }),
      "rollback",
    );
    expect(view.status).toBe("blocked");
    expect(view.reason).toBe("apply_zone=red — rollback blocked by Module ceiling");
  });

  it("formats new_version and snapshot_id for display, and omits them when null", () => {
    const applied = adaptApplyOutcome(outcome({ new_version: 6, snapshot_id: 42 }), "approve");
    expect(applied.version).toBe("v6");
    expect(applied.snapshot).toBe("snap_42");

    const noOp = adaptApplyOutcome(outcome({ status: "no_op", new_version: null, snapshot_id: null }), "rollback");
    expect(noOp.version).toBeUndefined();
    expect(noOp.snapshot).toBeUndefined();
  });

  it("falls back to an empty reason when the server sends none", () => {
    const view = adaptApplyOutcome(outcome({ reason: null }), "approve");
    expect(view.reason).toBe("");
  });
});
