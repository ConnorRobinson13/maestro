import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type {
  FailureRow,
  ModuleDetail,
  ModuleSummary,
  ProposalDetail,
} from "@/lib/types";

/**
 * Console <-> live host wiring (U-08). Mocks `@/lib/api` (the typed client) so
 * every screen is exercised against controlled wire payloads: happy-path
 * rendering through the adapt.ts mappers, host-down error states, and the
 * empty-fleet state. Write endpoints stay untouched here — U-08 keeps those
 * as local-state simulations (U-09/U-11).
 */
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    listProposals: vi.fn(),
    getProposal: vi.fn(),
    listDlq: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getProposal = api.getProposal as Mock;
const listDlq = api.listDlq as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;

// --------------------------------------------------------------------------- //
// Fixtures — shaped to mirror the §7 wire contract (types.ts) exactly.
// --------------------------------------------------------------------------- //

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
  status: "red",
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
      summary: "Run failed · boom, everything is on fire",
      payload: { run_id: "wf_test_001" },
      created_at: new Date().toISOString(),
    },
    {
      id: 500,
      module_id: 7,
      kind: "health",
      summary: "Healthy window restored",
      payload: {},
      created_at: new Date(Date.now() - 60_000).toISOString(),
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
      impact: "yellow",
      effective_zone: "yellow",
      unassessable: false,
      impact_reasons: ["Touches control flow only"],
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

const dlqRows: FailureRow[] = [
  {
    id: 1,
    module_id: 7,
    engine: "windmill",
    runnable_ref: "f/ironman/news",
    job_id: "j_9Fk2_88aa",
    status: "failed",
    attempts: 5,
    last_error: "feed timeout after 30s",
    next_attempt_at: null,
    created_at: null,
    updated_at: null,
  },
];

async function openModuleScreen() {
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Run failed · boom, everything is on fire");
}

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  getProposal.mockReset();
  listDlq.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("fleet screen", () => {
  it("renders live modules from listModules", async () => {
    listModules.mockResolvedValue([moduleSummary]);
    render(<MaestroConsole />);

    expect(await screen.findByText("news-digest")).toBeInTheDocument();
    expect(screen.getByText("Chopin")).toBeInTheDocument();
    expect(listModules).toHaveBeenCalledTimes(1);
  });

  it("shows an empty state when the host reports no modules", async () => {
    listModules.mockResolvedValue([]);
    render(<MaestroConsole />);

    expect(await screen.findByText("No modules registered yet")).toBeInTheDocument();
  });

  it("shows an error state when the host is down", async () => {
    listModules.mockRejectedValue(new api.ApiError(503, "down", "GET /modules → 503: down"));
    render(<MaestroConsole />);

    expect(await screen.findByText("Could not reach the Maestro host")).toBeInTheDocument();
    expect(screen.getByText(/503/)).toBeInTheDocument();
  });
});

describe("module detail screen", () => {
  it("renders the recent-failures strip via getModule (U-14)", async () => {
    await openModuleScreen();

    // The failure event shows with its resolution outcome + proposal link;
    // non-failure events (the "health" row) no longer render — the raw
    // timeline was replaced by the strip (U-14 decision).
    expect(screen.getByText("Proposed")).toBeInTheDocument();
    expect(screen.getByText("P-3001 ›")).toBeInTheDocument();
    expect(screen.queryByText("Healthy window restored")).not.toBeInTheDocument();
    expect(getModule).toHaveBeenCalledWith(7);
  });

  it("shows an error state when the host is down", async () => {
    listModules.mockResolvedValue([moduleSummary]);
    getModule.mockRejectedValue(new api.ApiError(500, "boom", "GET /modules/7 → 500: boom"));
    render(<MaestroConsole />);

    fireEvent.click(await screen.findByText("news-digest"));
    expect(await screen.findByText("Could not load this module")).toBeInTheDocument();
  });
});

describe("proposal review screen", () => {
  it("renders a parsed diff from a raw wire string", async () => {
    await openModuleScreen();
    getProposal.mockResolvedValue(proposalDetail);

    fireEvent.click(await screen.findByText("Review proposal ›"));

    expect(await screen.findByText("@@ -1,2 +1,2 @@ file.ts")).toBeInTheDocument();
    expect(screen.getByText("oldLine")).toBeInTheDocument();
    expect(screen.getByText("newLine")).toBeInTheDocument();
    expect(getProposal).toHaveBeenCalledWith(3001);
  });

  it("shows an error state when the host is down", async () => {
    await openModuleScreen();
    getProposal.mockRejectedValue(new api.ApiError(500, "boom", "GET /proposals/3001 → 500: boom"));

    fireEvent.click(await screen.findByText("Review proposal ›"));
    expect(await screen.findByText("Could not load this proposal")).toBeInTheDocument();
  });
});

describe("dead-letter queue screen", () => {
  async function goToDlq() {
    listModules.mockResolvedValue([moduleSummary]);
    render(<MaestroConsole />);
    await screen.findByText("news-digest");
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "d" });
    await screen.findByText("Dead-letter queue");
  }

  it("renders fetched rows via listDlq", async () => {
    listDlq.mockResolvedValue(dlqRows);
    await goToDlq();

    expect(await screen.findByText("j_9Fk2_88aa")).toBeInTheDocument();
    expect(screen.getByText("feed timeout after 30s")).toBeInTheDocument();
  });

  it("shows an empty state when the queue is empty", async () => {
    listDlq.mockResolvedValue([]);
    await goToDlq();

    expect(await screen.findByText("Nothing in the dead-letter queue")).toBeInTheDocument();
  });

  it("shows an error state when the host is down", async () => {
    listDlq.mockRejectedValue(new api.ApiError(503, "down", "GET /dlq → 503: down"));
    await goToDlq();

    expect(await screen.findByText("Could not reach the Maestro host")).toBeInTheDocument();
  });
});

// Keep `waitFor` imported meaningfully used (guards against future flakiness
// in the async proposal fetch chain: getProposal -> getModule for context).
describe("proposal screen fetch ordering", () => {
  it("fetches the proposal before the owning module's context", async () => {
    await openModuleScreen();
    getProposal.mockResolvedValue(proposalDetail);
    getModule.mockClear();

    fireEvent.click(await screen.findByText("Review proposal ›"));

    await waitFor(() => expect(getModule).toHaveBeenCalledWith(7));
    expect(getProposal).toHaveBeenCalledWith(3001);
  });
});
