import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { ConnectionState } from "@/lib/useMaestroEvents";
import type {
  ApplyOutcome,
  HandleFailureResult,
  MaestroEvent,
  ModuleDetail,
  ModuleSummary,
  ProposalDetail,
} from "@/lib/types";

/**
 * Live WebSocket deltas (U-10): the console subscribes once to
 * `useMaestroEvents` and refetches only what an event affects on the
 * CURRENT screen, plus a minimal connection-state indicator in the masthead.
 *
 * `@/lib/useMaestroEvents` is contract-frozen plumbing (tested elsewhere by
 * type) — it's mocked here so events/connection-state changes can be driven
 * directly, without a real WebSocket.
 */
let capturedOnEvent: ((event: MaestroEvent) => void) | null = null;
let capturedOnState: ((state: ConnectionState) => void) | null = null;

vi.mock("@/lib/useMaestroEvents", () => ({
  useMaestroEvents: vi.fn((onEvent: (event: MaestroEvent) => void, opts?: { onState?: (state: ConnectionState) => void }) => {
    capturedOnEvent = onEvent;
    capturedOnState = opts?.onState ?? null;
  }),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    getProposal: vi.fn(),
    listDlq: vi.fn(),
    approveProposal: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getProposal = api.getProposal as Mock;
const listDlq = api.listDlq as Mock;
const approveProposal = api.approveProposal as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;

// --------------------------------------------------------------------------- //
// Fixtures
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
  status: "yellow",
  compute: {},
  created_at: null,
  updated_at: null,
  archived_at: null,
};

const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [
    {
      id: 501,
      module_id: 7,
      kind: "failure",
      summary: "Run failed",
      payload: {},
      created_at: new Date().toISOString(),
    },
  ],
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

function handleFailureResult(overrides: Partial<HandleFailureResult> = {}): HandleFailureResult {
  return {
    module_id: 7,
    agent: "chopin",
    event_id: 501,
    diagnosis: null,
    proposal: null,
    apply: null,
    impact: null,
    impact_reasons: [],
    effective_zone: null,
    ...overrides,
  };
}

function applyOutcome(overrides: Partial<ApplyOutcome> = {}): ApplyOutcome {
  return {
    status: "applied",
    zone: "green",
    proposal_id: 3001,
    snapshot_id: 55,
    new_version: 7,
    reason: "Applied via automation",
    ...overrides,
  };
}

async function openModuleScreen() {
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Run failed");
}

async function openProposalScreen() {
  await openModuleScreen();
  getProposal.mockResolvedValue(proposalDetail);
  fireEvent.click(await screen.findByText("Review proposal ›"));
  await screen.findByText("Approve & apply");
}

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  capturedOnEvent = null;
  capturedOnState = null;
  listModules.mockReset();
  getModule.mockReset();
  getProposal.mockReset();
  listDlq.mockReset();
  approveProposal.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("failure_handled", () => {
  it("triggers a fleet refetch when the fleet screen is open", async () => {
    listModules.mockResolvedValueOnce([moduleSummary]);
    render(<MaestroConsole />);

    expect(await screen.findByText("Chopin")).toBeInTheDocument();
    expect(listModules).toHaveBeenCalledTimes(1);
    expect(capturedOnEvent).not.toBeNull();

    listModules.mockResolvedValueOnce([{ ...moduleSummary, composer_name: "Debussy" }]);
    await act(async () => {
      capturedOnEvent!({ type: "failure_handled", data: handleFailureResult() });
    });

    await waitFor(() => expect(listModules).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("Debussy")).toBeInTheDocument();
    expect(screen.queryByText("Chopin")).not.toBeInTheDocument();
  });

  it("refetches the open module when the event is for that module_id", async () => {
    await openModuleScreen();
    expect(getModule).toHaveBeenCalledTimes(1);

    getModule.mockResolvedValueOnce({
      ...moduleDetail,
      recent_events: [{ ...moduleDetail.recent_events[0], summary: "Run failed again" }],
    });
    await act(async () => {
      capturedOnEvent!({ type: "failure_handled", data: handleFailureResult({ module_id: 7 }) });
    });

    await waitFor(() => expect(getModule).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("Run failed again")).toBeInTheDocument();
  });
});

describe("irrelevant events", () => {
  it("does not refetch the open module for a different module_id", async () => {
    await openModuleScreen();
    expect(getModule).toHaveBeenCalledTimes(1);

    await act(async () => {
      capturedOnEvent!({ type: "failure_handled", data: handleFailureResult({ module_id: 999 }) });
    });

    // Not on the fleet screen, and not the open module — nothing to refetch.
    expect(getModule).toHaveBeenCalledTimes(1);
    expect(listModules).toHaveBeenCalledTimes(1);
  });

  it("does not refetch the open proposal for a different proposal_id", async () => {
    await openProposalScreen();
    expect(getProposal).toHaveBeenCalledTimes(1);

    await act(async () => {
      capturedOnEvent!({ type: "proposal_applied", data: applyOutcome({ proposal_id: 999999 }) });
    });

    expect(getProposal).toHaveBeenCalledTimes(1);
    // The status chip still reflects the untouched pending proposal.
    expect(screen.getByText("Approve & apply")).toBeInTheDocument();
    expect(screen.queryByText("Applied to engine")).not.toBeInTheDocument();
  });
});

describe("proposal_applied", () => {
  it("refetches the open proposal and updates the status chip", async () => {
    await openProposalScreen();
    expect(getProposal).toHaveBeenCalledTimes(1);

    getProposal.mockResolvedValueOnce({ ...proposalDetail, status: "applied", applied_at: new Date().toISOString() });
    await act(async () => {
      capturedOnEvent!({
        type: "proposal_applied",
        data: applyOutcome({ proposal_id: 3001, reason: "Applied via automation" }),
      });
    });

    expect(await screen.findByText("Applied to engine")).toBeInTheDocument();
    expect(screen.getByText("Applied via automation")).toBeInTheDocument();
    await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
  });
});

describe("connection state", () => {
  it("hides the indicator while connected, surfaces reconnecting on a drop", async () => {
    listModules.mockResolvedValue([]);
    render(<MaestroConsole />);
    await screen.findByText("No modules registered yet");

    expect(capturedOnState).not.toBeNull();
    expect(screen.getByText("Offline")).toBeInTheDocument();

    act(() => {
      capturedOnState!("open");
    });
    // Quiet when healthy: a connected stream renders NO indicator at all.
    expect(screen.queryByText("Live")).not.toBeInTheDocument();
    expect(screen.queryByText("Offline")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/^Connection:/)).not.toBeInTheDocument();

    act(() => {
      capturedOnState!("closed");
    });
    expect(screen.getByText("Reconnecting")).toBeInTheDocument();
    expect(screen.queryByText("Live")).not.toBeInTheDocument();
  });
});

describe("actionBusy guard", () => {
  it("an event during an in-flight action does not clobber the action UI", async () => {
    await openProposalScreen();
    expect(getProposal).toHaveBeenCalledTimes(1);

    let resolveApprove: (value: ApplyOutcome) => void = () => {};
    approveProposal.mockImplementation(
      () => new Promise<ApplyOutcome>((resolve) => { resolveApprove = resolve; }),
    );

    fireEvent.click(screen.getByText("Approve & apply"));
    expect(await screen.findByText("Applying…")).toBeInTheDocument();

    await act(async () => {
      capturedOnEvent!({
        type: "proposal_applied",
        data: applyOutcome({ proposal_id: 3001, reason: "a concurrent apply from elsewhere" }),
      });
    });

    // The event must not clobber the in-flight action's own UI.
    expect(screen.getByText("Applying…")).toBeInTheDocument();
    expect(screen.queryByText("a concurrent apply from elsewhere")).not.toBeInTheDocument();
    expect(getProposal).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveApprove(applyOutcome({ proposal_id: 3001, reason: "Patched live runnable via Windmill REST" }));
    });
    expect(await screen.findByText("Applied to engine")).toBeInTheDocument();
  });
});
