/**
 * U-13b — onboarding / module-creation flow, against a mocked client.
 *
 * Covers the ROADMAP acceptance: from an empty fleet, pick a workspace,
 * discover a runnable and create a Module end-to-end in the UI; it appears
 * (with its agent + zone + workspace) via the detail screen; validation
 * errors surface inline.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { ModuleDetail, ModuleSummary, RunnableRow } from "@/lib/types";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    listRunnables: vi.fn(),
    createModule: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const listRunnables = api.listRunnables as Mock;
const createModule = api.createModule as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;

const RUNNABLES: RunnableRow[] = [
  { ref: "u/team/charge_report", kind: "script", name: "u/team/charge_report", summary: "Nightly charge report" },
  { ref: "f/team/sync_flow", kind: "flow", name: "f/team/sync_flow", summary: "Customer sync flow" },
];

const NEW_SUMMARY: ModuleSummary = {
  id: 42,
  name: "charge_report",
  composer_name: "Holst",
  engine_adapter: "windmill",
  engine_workspace: "team-b",
  runnable_ref: "u/team/charge_report",
  apply_zone: "green",
  agent_loaded: true,
  pending_proposals: 0, pending_proposal_id: null,
  status: "green",
  compute: {},
  created_at: "2026-07-12T00:00:00Z",
  updated_at: "2026-07-12T00:00:00Z",
  archived_at: null,
};

const NEW_DETAIL: ModuleDetail = {
  ...NEW_SUMMARY,
  recent_events: [],
  recent_proposals: [],
};

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  listRunnables.mockReset();
  createModule.mockReset();
});

afterEach(() => {
  cleanup();
});

async function openOnboardingFromEmptyFleet() {
  listModules.mockResolvedValue([]);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("Onboard a module"));
  await screen.findByText("1 · Engine & workspace");
}

describe("onboarding entry points", () => {
  it("empty fleet links to onboarding", async () => {
    listModules.mockResolvedValue([]);
    render(<MaestroConsole />);
    await screen.findByText("No modules registered yet");
    fireEvent.click(screen.getByText("Onboard a module"));
    await screen.findByText("1 · Engine & workspace");
    expect(screen.getByText("2 · Runnable")).toBeInTheDocument();
  });

  it("fleet header exposes a New module button", async () => {
    listModules.mockResolvedValue([]);
    render(<MaestroConsole />);
    fireEvent.click(await screen.findByText("New module"));
    await screen.findByText("1 · Engine & workspace");
  });
});

describe("onboarding runnable discovery", () => {
  it("browses the requested workspace and lists runnables", async () => {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);

    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-b" } });
    fireEvent.click(screen.getByText("Browse runnables"));

    await screen.findByText("u/team/charge_report");
    expect(screen.getByText("f/team/sync_flow")).toBeInTheDocument();
    expect(screen.getByText("flow")).toBeInTheDocument(); // kind badge
    expect(listRunnables).toHaveBeenCalledWith({ engine: "windmill", workspace: "team-b" });
  });

  it("blank workspace omits the param (host env default)", async () => {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);

    fireEvent.click(screen.getByText("Browse runnables"));
    await screen.findByText("u/team/charge_report");
    expect(listRunnables).toHaveBeenCalledWith({ engine: "windmill", workspace: undefined });
  });

  it("discovery failure surfaces inline", async () => {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockRejectedValue(new api.ApiError(502, "engine 'windmill' unreachable (ConnectError)", "GET /runnables → 502"));

    fireEvent.click(screen.getByText("Browse runnables"));
    await screen.findByText("engine 'windmill' unreachable (ConnectError)");
  });

  it("ignores a list for a workspace the operator has since changed", async () => {
    await openOnboardingFromEmptyFleet();
    let arrive: (rows: RunnableRow[]) => void = () => {};
    listRunnables.mockReturnValueOnce(new Promise<RunnableRow[]>((resolve) => { arrive = resolve; }));
    const workspace = screen.getByLabelText("Engine workspace");
    fireEvent.change(workspace, { target: { value: "team-a" } });
    fireEvent.click(screen.getByText("Browse runnables"));

    fireEvent.change(workspace, { target: { value: "team-b" } });
    await act(async () => arrive(RUNNABLES));

    // team-a's runnables, offered for team-b, would onboard the wrong thing.
    expect(screen.queryByText("u/team/charge_report")).not.toBeInTheDocument();
    expect(screen.getByText("Browse a workspace to list its scripts and flows.")).toBeInTheDocument();
  });
});

describe("onboarding create", () => {
  async function selectRunnable() {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);
    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-b" } });
    fireEvent.click(screen.getByText("Browse runnables"));
    fireEvent.click(await screen.findByText("u/team/charge_report"));
  }

  it("explains that each module gets a composer-named operator agent", async () => {
    await selectRunnable();
    expect(screen.getByText(/named after a composer/i)).toBeInTheDocument();
  });

  it("creates end-to-end and lands on the new module's detail", async () => {
    await selectRunnable();
    createModule.mockResolvedValue(NEW_SUMMARY);
    getModule.mockResolvedValue(NEW_DETAIL);

    fireEvent.change(screen.getByLabelText("Composer name"), { target: { value: "Satie" } });
    fireEvent.click(screen.getByLabelText("Apply zone green"));
    fireEvent.click(screen.getByText("Create module"));

    // Lands on module detail (fetched with the new id).
    await screen.findByText("charge_report");
    expect(getModule).toHaveBeenCalledWith(42);
    expect(createModule).toHaveBeenCalledWith({
      runnable_ref: "u/team/charge_report",
      engine: "windmill",
      engine_workspace: "team-b",
      composer_name: "Satie",
      apply_zone: "green",
    });
  });

  it("green zone shows the trust-boundary warning", async () => {
    await selectRunnable();
    fireEvent.click(screen.getByLabelText("Apply zone green"));
    await screen.findByText(/Green is the trust boundary/);
  });

  it("create is disabled until a runnable is selected", async () => {
    await openOnboardingFromEmptyFleet();
    expect(screen.getByText("Create module").closest("button")).toBeDisabled();
    expect(screen.getByText("Select at least one runnable to continue.")).toBeInTheDocument();
    expect(createModule).not.toHaveBeenCalled();
  });

  it("server validation errors surface inline (409 duplicate name)", async () => {
    await selectRunnable();
    createModule.mockRejectedValue(
      new api.ApiError(409, "module name 'charge_report' already exists — pass an explicit name", "POST /modules → 409"),
    );

    fireEvent.click(screen.getByText("Create module"));
    await screen.findByText(/already exists — pass an explicit name/);
    expect(getModule).not.toHaveBeenCalled(); // never navigated
  });

  it("401 gets the operator-token treatment with a settings link", async () => {
    await selectRunnable();
    createModule.mockRejectedValue(new api.OperatorAuthRequiredError("Unauthorized", "POST /modules → 401"));

    fireEvent.click(screen.getByText("Create module"));
    await screen.findByText(/Operator token required/);
    expect(screen.getByText("Open settings")).toBeInTheDocument();
  });
});

describe("onboarding review fixes", () => {
  it("editing the workspace clears the browsed list and selection", async () => {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);
    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-a" } });
    fireEvent.click(screen.getByText("Browse runnables"));
    fireEvent.click(await screen.findByText("u/team/charge_report"));

    // Edit the workspace WITHOUT re-browsing — stale list + selection must go.
    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-b" } });
    expect(screen.queryByText("u/team/charge_report")).not.toBeInTheDocument();
    expect(screen.getByText("Browse a workspace to list its scripts and flows.")).toBeInTheDocument();
    expect(screen.getByText("Create module").closest("button")).toBeDisabled();
  });

  it("typing g then f inside a text input does not navigate away", async () => {
    await openOnboardingFromEmptyFleet();
    const ws = screen.getByLabelText("Engine workspace");
    fireEvent.keyDown(ws, { key: "g" });
    fireEvent.keyDown(ws, { key: "f" });
    // Still on the onboarding screen — input keystrokes never trigger g→f nav.
    expect(screen.getByText("1 · Engine & workspace")).toBeInTheDocument();
    // Outside an input the shortcut still works.
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "f" });
    await screen.findByText("What needs your attention");
  });
});

describe("fleet shows the workspace", () => {
  it("fleet row renders engine · workspace · runnable for a workspace-scoped module (U-16)", async () => {
    listModules.mockResolvedValue([NEW_SUMMARY]);
    render(<MaestroConsole />);
    // status green group is collapsed by default — expand it
    fireEvent.click(await screen.findByText("Healthy"));
    await screen.findByText("windmill · team-b · u/team/charge_report");
  });
});

describe("bulk onboard", () => {
  async function browseBoth() {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);
    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-b" } });
    fireEvent.click(screen.getByText("Browse runnables"));
    fireEvent.click(await screen.findByText("u/team/charge_report"));
    fireEvent.click(screen.getByText("f/team/sync_flow"));
  }

  it("selecting several runnables switches to bulk mode (notice + N-count button, no per-module name field)", async () => {
    await browseBoth();
    expect(screen.getByText("Onboard 2 modules")).toBeInTheDocument();
    expect(screen.getByText(/Onboarding/)).toBeInTheDocument();
    expect(screen.getByText("2 selected")).toBeInTheDocument();
    // Per-module name/composer inputs are hidden in bulk (auto-assigned).
    expect(screen.queryByLabelText("Module name")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Composer name")).not.toBeInTheDocument();
  });

  it("Select all checks every runnable, then Clear all unchecks them", async () => {
    await openOnboardingFromEmptyFleet();
    listRunnables.mockResolvedValue(RUNNABLES);
    fireEvent.change(screen.getByLabelText("Engine workspace"), { target: { value: "team-b" } });
    fireEvent.click(screen.getByText("Browse runnables"));
    await screen.findByText("u/team/charge_report");

    fireEvent.click(screen.getByText("Select all"));
    expect(screen.getByText("2 selected")).toBeInTheDocument();
    expect(screen.getByText("Onboard 2 modules")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Clear all"));
    expect(screen.queryByText("2 selected")).not.toBeInTheDocument();
    expect(screen.getByText("Create module").closest("button")).toBeDisabled();
  });

  it("onboards every selected runnable (auto name/composer) and returns to the fleet", async () => {
    createModule.mockResolvedValue(NEW_SUMMARY);
    listModules.mockResolvedValue([NEW_SUMMARY]);
    await browseBoth();
    fireEvent.click(screen.getByText("Onboard 2 modules"));

    await waitFor(() => expect(createModule).toHaveBeenCalledTimes(2));
    const refs = createModule.mock.calls.map((c) => c[0].runnable_ref).sort();
    expect(refs).toEqual(["f/team/sync_flow", "u/team/charge_report"]);
    // bulk creates omit name/composer so each auto-assigns.
    for (const [body] of createModule.mock.calls) {
      expect(body).not.toHaveProperty("name");
      expect(body).not.toHaveProperty("composer_name");
    }
    // Lands back on the fleet.
    await screen.findByText("What needs your attention");
  });

  it("a partial failure keeps the failed runnable selected and reports it", async () => {
    createModule
      .mockResolvedValueOnce(NEW_SUMMARY) // charge_report ok
      .mockRejectedValueOnce(new api.ApiError(409, "dup", "POST /modules → 409")); // sync_flow fails
    await browseBoth();
    fireEvent.click(screen.getByText("Onboard 2 modules"));

    expect(await screen.findByText(/Onboarded 1 of 2/)).toBeInTheDocument();
    expect(screen.getByText(/f\/team\/sync_flow —/)).toBeInTheDocument();
    // Only the failed ref stays selected → the action drops back to single-create.
    expect(screen.getByText("Create module")).toBeInTheDocument();
  });
});
