/**
 * U-15 — governance UX + proposal ledger / undo-reject, against a mocked client.
 *
 * Covers the ROADMAP acceptance: the proposal screen renders SERVER-provided
 * impact/reasons/effective_zone (no client zone recompute — the fixtures below
 * deliberately make the server verdict differ from what a client stricter()
 * would say); a green effective zone auto-applies in one click; the green
 * trust-boundary warning shows on promotion; a rejected proposal is listable
 * in the ledger and reopenable back to pending.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { ModuleDetail, ModuleSummary, ProposalDetail, ProposalRow } from "@/lib/types";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    getProposal: vi.fn(),
    listProposals: vi.fn(),
    approveProposal: vi.fn(),
    reopenProposal: vi.fn(),
    patchModule: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const getProposal = api.getProposal as Mock;
const listProposals = api.listProposals as Mock;
const approveProposal = api.approveProposal as Mock;
const reopenProposal = api.reopenProposal as Mock;
const patchModule = api.patchModule as Mock;
const listEvents = api.listEvents as Mock;

const moduleSummary: ModuleSummary = {
  id: 7,
  name: "news-digest",
  composer_name: "Chopin",
  engine_adapter: "windmill",
  engine_workspace: null,
  runnable_ref: "f/ironman/news",
  apply_zone: "yellow",
  agent_loaded: true,
  pending_proposals: 1, pending_proposal_id: 3001,
  status: "yellow",
  compute: {},
  created_at: null,
  updated_at: null,
  archived_at: null,
};

/** Server verdict deliberately DIFFERS from any client recompute: impact is
 * green and the module rail is yellow, but the server says the gate enforces
 * "red" — only a passthrough of effective_zone can render that. */
const proposalRow: ProposalRow = {
  id: 3001,
  module_id: 7,
  event_id: 501,
  diff: "@@ -1,2 +1,2 @@ file.ts\n-oldLine\n+newLine\n",
  rationale: "Guard against the null feed.",
  confidence: 0.8,
  status: "pending",
  base_version: 5,
  impact: "green",
  impact_reasons: ["Additive only", "No secrets touched"],
  effective_zone: "red",
  unassessable: false,
  created_at: null,
  reviewed_at: null,
  applied_at: null,
};

const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [],
  recent_proposals: [proposalRow],
};

const proposalDetail: ProposalDetail = { ...proposalRow, new_content: "patched" };

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  for (const m of [listModules, getModule, getModuleMemory, getProposal, listProposals, approveProposal, reopenProposal, patchModule]) m.mockReset();
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  getModuleMemory.mockResolvedValue([]);
  getProposal.mockResolvedValue(proposalDetail);
});

afterEach(() => {
  cleanup();
});

async function openProposalScreen(detail: ProposalDetail = proposalDetail) {
  getProposal.mockResolvedValue(detail);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  fireEvent.click(await screen.findByText("Review proposal ›"));
  await screen.findByText("Proposed fix for news-digest");
}

describe("server-provided governance verdict", () => {
  it("renders the server effective_zone, not a client recompute", async () => {
    await openProposalScreen();

    // Client math (yellow rail × green impact) would say yellow; the server
    // said red — red must win, proving the verdict is a passthrough.
    expect(screen.getByText("Red zone")).toBeInTheDocument();
    expect(screen.getByText("Blocked — red zone")).toBeInTheDocument();
    // Server impact + reasons render alongside.
    expect(screen.getByText("Additive only")).toBeInTheDocument();
    expect(screen.getByText("No secrets touched")).toBeInTheDocument();
  });

  it("a green effective zone applies in one click (no confirm step)", async () => {
    await openProposalScreen({ ...proposalDetail, effective_zone: "green" });
    approveProposal.mockResolvedValue({
      status: "applied", zone: "green", proposal_id: 3001,
      snapshot_id: 42, new_version: 6, reason: "applied",
    });

    fireEvent.click(screen.getByText("Approve & apply"));

    await waitFor(() => expect(approveProposal).toHaveBeenCalledWith(3001));
    expect(await screen.findByText("Applied to engine")).toBeInTheDocument();
    // One click — the yellow confirmation checkbox never appeared.
    expect(screen.queryByText("I have reviewed the diff and impact.")).not.toBeInTheDocument();
  });

  it("a yellow effective zone interposes the confirmation step", async () => {
    await openProposalScreen({ ...proposalDetail, effective_zone: "yellow" });

    fireEvent.click(screen.getByText("Approve…"));
    expect(await screen.findByText("I have reviewed the diff and impact.")).toBeInTheDocument();
    expect(approveProposal).not.toHaveBeenCalled();
  });
});

/**
 * #144 — an unassessable proposal blocks EXACTLY as a red-impact one does,
 * but it must not read as "the agent proposed something dangerous". The
 * discriminator is the server's `unassessable` flag; the zone math is
 * unchanged and still red.
 */
describe("unassessable vs red-impact block", () => {
  const unassessableDetail: ProposalDetail = {
    ...proposalDetail,
    impact: "red",
    effective_zone: "red",
    unassessable: true,
    impact_reasons: ["empty or unparseable diff — change cannot be assessed"],
  };

  it("does not present an unassessable proposal as a red-impact verdict", async () => {
    await openProposalScreen(unassessableDetail);

    expect(screen.getByText("Unassessable")).toBeInTheDocument();
    expect(screen.getByText("Could not be assessed")).toBeInTheDocument();
    // The red-impact language must NOT appear — that is the collapsed
    // rendering this ticket exists to undo.
    expect(screen.queryByText("Red zone")).not.toBeInTheDocument();
    expect(screen.queryByText("Blocked — red zone")).not.toBeInTheDocument();
  });

  it("still blocks apply on an unassessable proposal", async () => {
    await openProposalScreen(unassessableDetail);

    expect(screen.getByText("Blocked — nothing to assess")).toBeInTheDocument();
    expect(screen.getByText("Apply blocked")).toBeInTheDocument();
    expect((screen.getByText("Apply blocked") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText("Approve & apply")).not.toBeInTheDocument();
    expect(screen.queryByText("Approve…")).not.toBeInTheDocument();
  });

  it("never paints unassessable over a proposal the gate would let through", async () => {
    // An incoherent payload — flagged unassessable, but the gate says green.
    // The affordance follows the GATE: a live Approve button must never sit
    // under a verdict header claiming the change was never assessed.
    await openProposalScreen({ ...unassessableDetail, effective_zone: "green" });

    expect(screen.queryByText("Unassessable")).not.toBeInTheDocument();
    expect(screen.getByText("Approve & apply")).toBeInTheDocument();
  });

  it("keeps the red-impact affordance for a change that WAS assessed", async () => {
    await openProposalScreen({
      ...proposalDetail,
      impact: "red",
      effective_zone: "red",
      impact_reasons: ["touches secrets/credentials/permissions/infra"],
    });

    expect(screen.getByText("Blocked — red zone")).toBeInTheDocument();
    expect(screen.queryByText("Unassessable")).not.toBeInTheDocument();
  });
});

describe("green promotion (config editor)", () => {
  it("sets apply_zone green via PATCH with the trust-boundary warning shown", async () => {
    render(<MaestroConsole />);
    fireEvent.click(await screen.findByText("news-digest"));
    fireEvent.click(await screen.findByText("Configure"));
    await screen.findByText("Module configuration");
    patchModule.mockResolvedValue({ ...moduleSummary, apply_zone: "green" });

    fireEvent.click(screen.getByLabelText("Set apply zone green"));
    expect(screen.getByText(/Green is the trust boundary/)).toBeInTheDocument();

    fireEvent.click(screen.getByText("Save changes"));
    await waitFor(() => expect(patchModule).toHaveBeenCalledWith(7, { apply_zone: "green" }));
  });
});

describe("proposal ledger / undo-reject", () => {
  const rejectedRow: ProposalRow = {
    ...proposalRow,
    id: 3002,
    status: "rejected",
    rationale: "Old fix for the smtp relay.",
  };

  async function openLedger() {
    render(<MaestroConsole />);
    fireEvent.click(await screen.findByText("news-digest"));
    listProposals.mockResolvedValue([rejectedRow]);
    fireEvent.click(await screen.findByText("Show rejected"));
    await screen.findByText("Old fix for the smtp relay.");
  }

  it("lists rejected proposals on demand", async () => {
    await openLedger();
    expect(listProposals).toHaveBeenCalledWith(7, { status: "rejected", limit: 20 });
    expect(screen.getByText("P-3002")).toBeInTheDocument();
  });

  it("re-expanding refetches instead of painting the list it showed last time", async () => {
    await openLedger();
    fireEvent.click(screen.getByText("Hide rejected"));

    // A row rejected while the panel was collapsed must not be missing from it.
    listProposals.mockResolvedValue([{ ...rejectedRow, id: 3003, rationale: "Newer rejected fix." }]);
    fireEvent.click(screen.getByText("Show rejected"));

    expect(screen.getByText("Loading rejected proposals…")).toBeInTheDocument();
    expect(await screen.findByText("Newer rejected fix.")).toBeInTheDocument();
    expect(screen.queryByText("Old fix for the smtp relay.")).not.toBeInTheDocument();
  });

  it("reopens a rejected proposal back to pending from the ledger", async () => {
    await openLedger();
    reopenProposal.mockResolvedValue({ proposal_id: 3002, status: "pending" });
    listProposals.mockResolvedValue([]); // reopened row leaves the rejected list

    fireEvent.click(screen.getByText("Reopen"));

    await waitFor(() => expect(reopenProposal).toHaveBeenCalledWith(3002));
    // Ledger refetched (now empty) + module header refreshed to server truth.
    expect(await screen.findByText(/No rejected proposals/)).toBeInTheDocument();
    await waitFor(() => expect(getModule).toHaveBeenCalledTimes(2));
  });

  it("401 on reopen gets the operator-token treatment", async () => {
    await openLedger();
    reopenProposal.mockRejectedValue(new api.OperatorAuthRequiredError("operator token required", "POST /proposals/3002/reopen → 401"));

    fireEvent.click(screen.getByText("Reopen"));

    expect(await screen.findByText(/Operator token required — set it in Settings/)).toBeInTheDocument();
    expect(screen.getByText("Open settings")).toBeInTheDocument();
  });

  it("the proposal screen offers Reopen on a rejected proposal", async () => {
    await openProposalScreen({ ...proposalDetail, status: "rejected" });
    reopenProposal.mockResolvedValue({ proposal_id: 3001, status: "pending" });
    expect(screen.getByText(/Rejected — nothing was written/)).toBeInTheDocument();

    getProposal.mockResolvedValue({ ...proposalDetail, effective_zone: "yellow" }); // pending again
    fireEvent.click(screen.getByText("Reopen proposal"));

    await waitFor(() => expect(reopenProposal).toHaveBeenCalledWith(3001));
    // Pending review actions come back after the refetch.
    expect(await screen.findByText("Approve…")).toBeInTheDocument();
  });
});
