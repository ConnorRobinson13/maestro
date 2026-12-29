import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type {
  ApplyOutcome,
  ModuleDetail,
  ModuleSummary,
  ProposalDetail,
} from "@/lib/types";

/**
 * Console write actions (U-09): approve/reject/rollback wired to the real
 * typed client (`@/lib/api`), rendering the server's `ApplyOutcome` (not the
 * U-08-era local-state fakes). Mocks `@/lib/api` so every scenario is driven
 * by controlled wire payloads — including the rollback 409 drift-conflict ->
 * force-rollback path, and a 401 auth failure.
 */
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    getProposal: vi.fn(),
    approveProposal: vi.fn(),
    rejectProposal: vi.fn(),
    rollbackProposal: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getProposal = api.getProposal as Mock;
const approveProposal = api.approveProposal as Mock;
const rejectProposal = api.rejectProposal as Mock;
const rollbackProposal = api.rollbackProposal as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;

// --------------------------------------------------------------------------- //
// Fixtures — a green-zone module + a single pending green-impact proposal, so
// the "Approve & apply" button is one click (no yellow confirm checkbox) in
// every test that needs an applied starting point.
// --------------------------------------------------------------------------- //

const moduleSummary: ModuleSummary = {
  id: 7,
  name: "news-digest",
  composer_name: "Chopin",
  engine_adapter: "windmill",
  engine_workspace: null,
  runnable_ref: "f/ironman/news",
  apply_zone: "green",
  agent_loaded: true,
  pending_proposals: 1, pending_proposal_id: 3001,
  // Fleet grouping ("status") is independent of the apply rail ("apply_zone")
  // — keep this in a group that's expanded by default (openGroups seeds
  // red/yellow open, green/offline collapsed) so the module row is visible
  // without an extra "Expand" click, while apply_zone="green" still drives
  // the one-click approve path below.
  status: "yellow",
  compute: {},
  created_at: null,
  updated_at: null,
  archived_at: null,
};

const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [],
  recent_proposals: [
    {
      id: 3001,
      module_id: 7,
      event_id: 501,
      diff: "@@ -1,2 +1,2 @@ file.ts\n-oldLine\n+newLine\n",
      rationale: "Guard against the null feed.",
      confidence: 0.8,
      status: "pending",
      base_version: 5,
      impact: "green",
      effective_zone: "green",
      unassessable: false,
      impact_reasons: ["Additive only"],
      created_at: new Date().toISOString(),
      reviewed_at: null,
      applied_at: null,
    },
  ],
};

const proposalDetail: ProposalDetail = {
  ...moduleDetail.recent_proposals[0],
  new_content: "export function main() { /* patched */ }",
};

function applyOutcome(overrides: Partial<ApplyOutcome> = {}): ApplyOutcome {
  return {
    status: "applied",
    zone: "green",
    proposal_id: 3001,
    snapshot_id: 42,
    new_version: 6,
    reason: "applied",
    ...overrides,
  };
}

async function openGreenProposal() {
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  getProposal.mockResolvedValue(proposalDetail);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  fireEvent.click(await screen.findByText("Review proposal ›"));
  await screen.findByText("Approve & apply");
}

/** Drives the fixture proposal to a successful "applied" outcome (the
 * precondition for the rollback tests — the console only shows roll-back
 * controls once a real Apply has landed in this session). */
async function approveToApplied() {
  approveProposal.mockResolvedValue(applyOutcome({ reason: "Patched live runnable via Windmill REST" }));
  fireEvent.click(screen.getByText("Approve & apply"));
  await screen.findByText("Applied to engine");
}

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  getProposal.mockReset();
  approveProposal.mockReset();
  rejectProposal.mockReset();
  rollbackProposal.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("approve", () => {
  it("success renders the applied outcome", async () => {
    await openGreenProposal();
    approveProposal.mockResolvedValue(
      applyOutcome({ new_version: 6, snapshot_id: 42, reason: "Patched live runnable via Windmill REST" }),
    );

    fireEvent.click(screen.getByText("Approve & apply"));

    expect(await screen.findByText("Applied to engine")).toBeInTheDocument();
    expect(screen.getByText("Patched live runnable via Windmill REST")).toBeInTheDocument();
    expect(approveProposal).toHaveBeenCalledWith(3001);
  });
});

describe("reject", () => {
  it("renders the rejected outcome", async () => {
    await openGreenProposal();
    rejectProposal.mockResolvedValue({ proposal_id: 3001, status: "rejected" as const });

    fireEvent.click(screen.getByText("Reject"));

    expect(await screen.findByText("Rejected")).toBeInTheDocument();
    expect(screen.getByText("Rejected by operator — nothing written")).toBeInTheDocument();
    expect(rejectProposal).toHaveBeenCalledWith(3001);
  });
});

describe("rollback", () => {
  it("success renders the rolled_back outcome", async () => {
    await openGreenProposal();
    await approveToApplied();

    rollbackProposal.mockResolvedValue(
      applyOutcome({ new_version: 5, snapshot_id: 41, reason: "rolled back" }),
    );
    fireEvent.click(screen.getByText("Roll back"));
    fireEvent.click(screen.getByText("Confirm rollback"));

    expect(await screen.findByText("Rolled back")).toBeInTheDocument();
    expect(screen.getByText("rolled back")).toBeInTheDocument();
    expect(rollbackProposal).toHaveBeenCalledWith(3001);
  });

  it("a 409 conflict surfaces the force-rollback UI, and confirming sends force=true with the confirm echo", async () => {
    await openGreenProposal();
    await approveToApplied();

    rollbackProposal.mockRejectedValueOnce(
      new api.DriftConflictError(
        {
          status: "conflict",
          zone: "green",
          proposal_id: 3001,
          snapshot_id: null,
          new_version: null,
          reason: "runnable changed since apply — pass force=True to override",
        },
        "POST /proposals/3001/rollback -> 409",
      ),
    );
    fireEvent.click(screen.getByText("Roll back"));
    fireEvent.click(screen.getByText("Confirm rollback"));

    expect(await screen.findByText("Force rollback — overrides third-party drift")).toBeInTheDocument();
    expect(screen.getByText("runnable changed since apply — pass force=True to override")).toBeInTheDocument();
    // A plain (non-forced) attempt is the confirm-less overload.
    expect(rollbackProposal).toHaveBeenCalledWith(3001);

    rollbackProposal.mockResolvedValueOnce(
      applyOutcome({ new_version: 5, snapshot_id: 41, reason: "rolled back (forced)" }),
    );
    fireEvent.change(screen.getByPlaceholderText("news-digest"), { target: { value: "news-digest" } });
    fireEvent.click(screen.getByText("Force rollback"));

    await waitFor(() => expect(rollbackProposal).toHaveBeenLastCalledWith(3001, true, 3001));
    expect(await screen.findByText("Rolled back")).toBeInTheDocument();
  });

  it("a non-drift 409 renders the generic error state, not the force panel", async () => {
    await openGreenProposal();
    await approveToApplied();

    // The status-guard 409 ("proposal is X — only an applied proposal can be
    // rolled back") is a plain FastAPI HTTPException, so the client raises a
    // generic ApiError rather than DriftConflictError. Only the latter is
    // force-able; this must never reach the force panel.
    rollbackProposal.mockRejectedValueOnce(
      new api.ApiError(
        409,
        "proposal is rejected — only an applied proposal can be rolled back",
        "POST /proposals/3001/rollback -> 409",
      ),
    );
    fireEvent.click(screen.getByText("Roll back"));
    fireEvent.click(screen.getByText("Confirm rollback"));

    expect(await screen.findByText("Action failed")).toBeInTheDocument();
    expect(screen.getByText("proposal is rejected — only an applied proposal can be rolled back")).toBeInTheDocument();
    expect(screen.queryByText("Force rollback — overrides third-party drift")).not.toBeInTheDocument();
  });
});

describe("auth", () => {
  it("a 401 renders the operator-token-required state", async () => {
    await openGreenProposal();
    approveProposal.mockRejectedValue(
      new api.OperatorAuthRequiredError("unauthorized", "POST /proposals/3001/approve -> 401: unauthorized"),
    );

    fireEvent.click(screen.getByText("Approve & apply"));

    expect(await screen.findByText("Operator token required")).toBeInTheDocument();
  });
});

describe("the outcome banner vs server status", () => {
  it("still offers Roll back when the operator walks back into an applied proposal", async () => {
    await openGreenProposal();
    await approveToApplied();
    expect(screen.getByText("Roll back")).toBeInTheDocument();

    // The module as the host now reports it: the proposal is applied, so the
    // "Review proposal ›" affordance is gone — but the timeline still links
    // to it, which is how an operator walks back in.
    const appliedProposal = { ...moduleDetail.recent_proposals[0], status: "applied" as const, applied_at: new Date().toISOString() };
    getModule.mockResolvedValue({
      ...moduleDetail,
      recent_events: [{ id: 501, module_id: 7, kind: "failure", summary: "Run failed", payload: {}, created_at: new Date().toISOString() }],
      recent_proposals: [appliedProposal],
    });
    getProposal.mockResolvedValue({ ...proposalDetail, ...appliedProposal });

    fireEvent.click(screen.getByText("news-digest"));
    fireEvent.click(await screen.findByText("P-3001 ›"));

    // Rollback is the cockpit's only path back (DESIGN §6), so it comes off
    // the server's status and survives a revisit with no client outcome.
    expect(await screen.findByText("Roll back")).toBeInTheDocument();
    expect(screen.getByText("Force…")).toBeInTheDocument();
    // The banner itself does NOT come back: its reason and version/snapshot
    // ids only ever existed for the action that produced them.
    expect(screen.queryByText("Applied to engine")).not.toBeInTheDocument();
    expect(screen.queryByText("Patched live runnable via Windmill REST")).not.toBeInTheDocument();
  });


  it("does not greet the operator with a decision made on an earlier visit", async () => {
    await openGreenProposal();
    rejectProposal.mockResolvedValue({ proposal_id: 3001, status: "rejected" as const });

    fireEvent.click(screen.getByText("Reject"));
    expect(await screen.findByText("Rejected")).toBeInTheDocument();

    // Back to the module, then into the same proposal again. The server row
    // is still pending (nothing here re-reads it as rejected), and the server
    // row is what decides which state a proposal is in — the banner is only
    // this visit's action feedback.
    fireEvent.click(screen.getByText("news-digest"));
    fireEvent.click(await screen.findByText("Review proposal ›"));

    expect(await screen.findByText("Approve & apply")).toBeInTheDocument();
    expect(screen.queryByText("Rejected")).not.toBeInTheDocument();
    expect(screen.queryByText("Reopen proposal")).not.toBeInTheDocument();
  });
});

describe("failure isolation", () => {
  it("a failed action leaves the rendered proposal data intact (no corruption)", async () => {
    await openGreenProposal();
    rejectProposal.mockRejectedValue(
      new api.ApiError(500, "boom", "POST /proposals/3001/reject -> 500: boom"),
    );

    fireEvent.click(screen.getByText("Reject"));

    expect(await screen.findByText("Action failed")).toBeInTheDocument();
    // The proposal's own data — governance verdict, rationale, diff header —
    // is untouched by the failed write.
    expect(screen.getByText("Proposed fix for news-digest")).toBeInTheDocument();
    expect(screen.getByText("Guard against the null feed.")).toBeInTheDocument();
    expect(screen.getByText("@@ -1,2 +1,2 @@ file.ts")).toBeInTheDocument();
  });
});

describe("a decision still on its way when the operator leaves", () => {
  it("cannot be sent twice, and its result is there on the way back", async () => {
    let finish: (outcome: ApplyOutcome) => void = () => {};
    approveProposal.mockReturnValueOnce(new Promise<ApplyOutcome>((resolve) => { finish = resolve; }));
    await openGreenProposal();
    fireEvent.click(screen.getByText("Approve & apply"));

    fireEvent.click(screen.getByText("news-digest")); // back to the module
    fireEvent.click(await screen.findByText("Review proposal ›"));
    fireEvent.click(await screen.findByText("Applying…"));
    expect(approveProposal).toHaveBeenCalledTimes(1);

    getProposal.mockResolvedValue({ ...proposalDetail, status: "applied" });
    await act(async () => finish(applyOutcome()));
    expect(await screen.findByText("Roll back")).toBeInTheDocument();
  });
});
