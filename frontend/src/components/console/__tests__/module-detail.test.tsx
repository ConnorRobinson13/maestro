/**
 * U-14 — module detail: recent-failures strip + memory panel + inline config
 * editing, against a mocked client.
 *
 * Covers the ROADMAP acceptance: the strip lists recent failures with their
 * resolution outcome + a link to the driving proposal (derived from live
 * events + proposal status); the memory panel lists per-Module rows and
 * searches them; config edits persist via PATCH (only changed fields sent)
 * and the screen refreshes to server truth.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { MemoryRow, ModuleDetail, ModuleSummary } from "@/lib/types";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    patchModule: vi.fn(),
    archiveModule: vi.fn(),
    getProposal: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const patchModule = api.patchModule as Mock;
const archiveModule = api.archiveModule as Mock;
const listEvents = api.listEvents as Mock;

const moduleSummary: ModuleSummary = {
  id: 7,
  name: "news-digest",
  composer_name: "Chopin",
  engine_adapter: "windmill",
  engine_workspace: "team-a",
  runnable_ref: "f/ironman/news",
  apply_zone: "yellow",
  agent_loaded: true,
  pending_proposals: 0, pending_proposal_id: null,
  status: "yellow",
  compute: { provider: "ollama", model: "qwen2.5-coder" },
  created_at: null,
  updated_at: null,
  archived_at: null,
};

/** Three failures: one applied (P-3001), one still open, one rolled back. */
const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [
    { id: 503, module_id: 7, kind: "failure", summary: "feed timeout after 30s", payload: {}, created_at: "2026-07-12T10:00:00Z" },
    { id: 502, module_id: 7, kind: "failure", summary: "SMTP 550 mailbox unavailable", payload: {}, created_at: "2026-07-12T09:00:00Z" },
    { id: 501, module_id: 7, kind: "failure", summary: "null feed crashed the parser", payload: {}, created_at: "2026-07-12T08:00:00Z" },
    { id: 500, module_id: 7, kind: "apply", summary: "Applied proposal 3001", payload: {}, created_at: "2026-07-12T08:30:00Z" },
  ],
  recent_proposals: [
    {
      id: 3001, module_id: 7, event_id: 501,
      diff: "@@ -1,1 +1,1 @@ file.ts\n-a\n+b\n", rationale: "guard nulls",
      confidence: 0.8, status: "applied", base_version: 5,
      impact: "green", effective_zone: "yellow", impact_reasons: [], unassessable: false,
      created_at: "2026-07-12T08:10:00Z", reviewed_at: null, applied_at: "2026-07-12T08:30:00Z",
    },
    {
      id: 3002, module_id: 7, event_id: 502,
      diff: null, rationale: null,
      confidence: 0.6, status: "rolled_back", base_version: 6,
      impact: "yellow", effective_zone: "yellow", impact_reasons: [], unassessable: false,
      created_at: "2026-07-12T09:10:00Z", reviewed_at: null, applied_at: null,
    },
  ],
};

const memoryRows: MemoryRow[] = [
  { id: 1, kind: "gotcha", content: "feed times out when the upstream API is cold", score: null, created_at: "2026-07-10T00:00:00Z", recall_count: 3, last_recalled_at: null },
  { id: 2, kind: "fact", content: "runs read RSS_FEED_URL from the flow inputs", score: null, created_at: "2026-07-09T00:00:00Z", recall_count: 0, last_recalled_at: null },
];

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  getModuleMemory.mockReset();
  patchModule.mockReset();
  archiveModule.mockReset();
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  getModuleMemory.mockResolvedValue(memoryRows);
});

afterEach(() => {
  cleanup();
});

async function openModuleScreen() {
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Recent failures");
}

describe("module back button", () => {
  it("returns to the fleet board", async () => {
    await openModuleScreen();
    fireEvent.click(screen.getByLabelText("Back to fleet"));
    expect(await screen.findByText("What needs your attention")).toBeInTheDocument();
    // The module-detail chrome is gone.
    expect(screen.queryByText("Recent failures")).not.toBeInTheDocument();
  });
});

describe("recent-failures strip", () => {
  it("lists failures with their resolution outcome and proposal link", async () => {
    await openModuleScreen();

    expect(screen.getByText("feed timeout after 30s")).toBeInTheDocument();
    expect(screen.getByText("SMTP 550 mailbox unavailable")).toBeInTheDocument();
    expect(screen.getByText("null feed crashed the parser")).toBeInTheDocument();
    // Outcomes: 503 has no proposal (open), 502 -> P-3002 rolled back,
    // 501 -> P-3001 applied.
    expect(screen.getByText("Open")).toBeInTheDocument();
    expect(screen.getByText("Rolled back")).toBeInTheDocument();
    expect(screen.getByText("Applied")).toBeInTheDocument();
    expect(screen.getByText("P-3001 ›")).toBeInTheDocument();
    expect(screen.getByText("P-3002 ›")).toBeInTheDocument();
    // Non-failure events don't render — the strip replaced the raw timeline.
    expect(screen.queryByText("Applied proposal 3001")).not.toBeInTheDocument();
  });

  it("links a failure to its driving proposal", async () => {
    await openModuleScreen();
    (api.getProposal as Mock).mockResolvedValue({
      ...moduleDetail.recent_proposals[0],
      new_content: "patched",
    });

    fireEvent.click(screen.getByText("P-3001 ›"));
    expect(await screen.findByText("Proposed fix for news-digest")).toBeInTheDocument();
    expect(api.getProposal).toHaveBeenCalledWith(3001);
  });

  it("shows an empty state when there are no recent failures", async () => {
    getModule.mockResolvedValue({ ...moduleDetail, recent_events: [], recent_proposals: [] });
    await openModuleScreen();
    expect(screen.getByText("No recent failures — running clean.")).toBeInTheDocument();
  });
});

describe("memory panel", () => {
  it("loads recent items on entry and renders them", async () => {
    await openModuleScreen();

    expect(await screen.findByText("feed times out when the upstream API is cold")).toBeInTheDocument();
    expect(screen.getByText("gotcha")).toBeInTheDocument();
    expect(getModuleMemory).toHaveBeenCalledWith(7, { limit: 20 });
  });

  it("searches with the typed query and shows scored hits", async () => {
    await openModuleScreen();
    await screen.findByText("feed times out when the upstream API is cold");
    getModuleMemory.mockResolvedValue([
      { id: 9, kind: "episode", content: "smtp relay rejected the digest", score: 0.91, created_at: null, recall_count: null, last_recalled_at: null },
    ]);

    const input = screen.getByLabelText("Search module memory");
    fireEvent.change(input, { target: { value: "smtp" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("smtp relay rejected the digest")).toBeInTheDocument();
    expect(screen.getByText("sim 0.91")).toBeInTheDocument();
    expect(getModuleMemory).toHaveBeenLastCalledWith(7, { query: "smtp", limit: 20 });
  });

  it("surfaces a fetch failure inline with a retry", async () => {
    getModuleMemory.mockRejectedValue(new api.ApiError(500, "boom", "GET /modules/7/memory → 500: boom"));
    await openModuleScreen();

    expect(await screen.findByText(/GET \/modules\/7\/memory/)).toBeInTheDocument();
    getModuleMemory.mockResolvedValue(memoryRows);
    fireEvent.click(screen.getByText("Retry"));
    expect(await screen.findByText("feed times out when the upstream API is cold")).toBeInTheDocument();
  });

  it("shows the per-module empty state", async () => {
    getModuleMemory.mockResolvedValue([]);
    await openModuleScreen();
    expect(await screen.findByText("Nothing learned yet — memory builds as this agent diagnoses failures.")).toBeInTheDocument();
  });
});

describe("inline config editing", () => {
  async function openConfig() {
    await openModuleScreen();
    fireEvent.click(screen.getByText("Configure"));
    await screen.findByText("Module configuration");
  }

  it("explains that the composer is the module's operator agent", async () => {
    await openConfig();
    expect(screen.getByText(/is this module.s operator agent/i)).toBeInTheDocument();
  });

  it("prefills from server truth", async () => {
    await openConfig();
    expect(screen.getByLabelText("Composer name")).toHaveValue("Chopin");
    // Structured compute control (U-19): the fixture's config has no
    // endpoint/tier-model keys, so those fields start blank (provider default)
    // and the Ollama-only endpoint field is visible.
    expect(screen.getByLabelText("Ollama endpoint")).toHaveValue("");
    expect(screen.getByLabelText("Cheap tier model")).toHaveValue("");
    expect(screen.getByLabelText("Strong tier model")).toHaveValue("");
    // Secret handle is write-only on the wire — starts blank.
    expect(screen.getByLabelText("Secret handle")).toHaveValue("");
  });

  it("PATCHes only the changed fields and refreshes to server truth", async () => {
    await openConfig();
    patchModule.mockResolvedValue({ ...moduleSummary, composer_name: "Verdi", apply_zone: "green" });
    expect(getModule).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByLabelText("Composer name"), { target: { value: "Verdi" } });
    fireEvent.click(screen.getByLabelText("Set apply zone green"));
    fireEvent.click(screen.getByText("Save changes"));

    await waitFor(() => expect(patchModule).toHaveBeenCalledTimes(1));
    // Unchanged secret/compute are NOT sent (exclude_unset on the host).
    expect(patchModule).toHaveBeenCalledWith(7, { composer_name: "Verdi", apply_zone: "green" });
    await waitFor(() => expect(getModule).toHaveBeenCalledTimes(2));
    // Editor closes on success.
    expect(screen.queryByText("Module configuration")).not.toBeInTheDocument();
  });

  it("selecting green shows the trust-boundary warning", async () => {
    await openConfig();
    fireEvent.click(screen.getByLabelText("Set apply zone green"));
    expect(screen.getByText(/Green is the trust boundary/)).toBeInTheDocument();
  });

  it("401 gets the operator-token treatment", async () => {
    await openConfig();
    patchModule.mockRejectedValue(new api.OperatorAuthRequiredError("operator token required", "PATCH /modules/7 → 401"));

    fireEvent.change(screen.getByLabelText("Composer name"), { target: { value: "Verdi" } });
    fireEvent.click(screen.getByText("Save changes"));

    expect(await screen.findByText(/Operator token required — set it in Settings/)).toBeInTheDocument();
    expect(screen.getByText("Open settings")).toBeInTheDocument();
  });

  it("no changes just closes the editor without a PATCH", async () => {
    await openConfig();
    fireEvent.click(screen.getByText("Save changes"));
    await waitFor(() => expect(screen.queryByText("Module configuration")).not.toBeInTheDocument());
    expect(patchModule).not.toHaveBeenCalled();
  });
});

describe("module header", () => {
  it("shows engine · workspace context", async () => {
    await openModuleScreen();
    expect(screen.getByText("windmill · team-a")).toBeInTheDocument();
  });
});

describe("archive module (feature #6)", () => {
  async function openConfig() {
    await openModuleScreen();
    fireEvent.click(screen.getByText("Configure"));
    await screen.findByText("Module configuration");
  }

  it("archive is a two-step confirm that calls the API", async () => {
    archiveModule.mockResolvedValue({ ...moduleSummary, archived_at: "2026-07-19T00:00:00+00:00", agent_loaded: false, status: "offline" });
    await openConfig();

    // First click reveals the confirm affordance — no API call yet.
    fireEvent.click(screen.getByText("Archive module"));
    expect(archiveModule).not.toHaveBeenCalled();
    expect(screen.getByText(/Agent goes dormant/)).toBeInTheDocument();

    // Confirm archives via the numeric module id (7), not the "mod_7" view id.
    fireEvent.click(screen.getByText("Confirm archive"));
    await waitFor(() => expect(archiveModule).toHaveBeenCalledWith(7));
  });

  it("cancel backs out without archiving", async () => {
    await openConfig();
    fireEvent.click(screen.getByText("Archive module"));
    // The confirm row has its own Cancel; clicking it hides the confirm.
    const cancels = screen.getAllByText("Cancel");
    fireEvent.click(cancels[cancels.length - 1]);
    expect(archiveModule).not.toHaveBeenCalled();
    expect(screen.queryByText("Confirm archive")).not.toBeInTheDocument();
  });

  it("surfaces an auth error inline when archive is unauthorized", async () => {
    archiveModule.mockRejectedValue(new api.OperatorAuthRequiredError("unauthorized", "POST → 401"));
    await openConfig();
    fireEvent.click(screen.getByText("Archive module"));
    fireEvent.click(screen.getByText("Confirm archive"));
    expect(await screen.findByText(/Operator token required/)).toBeInTheDocument();
  });
});
