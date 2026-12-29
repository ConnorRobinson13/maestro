/**
 * U-16 — fleet polish + the ONE general filter, against a mocked client.
 *
 * Covers the ROADMAP acceptance: fleet groups + counts reflect live status; a
 * WS delta updates the relevant card/badge in place (no full reload); offline
 * modules are visually distinct; the filter slices by any combination of
 * engine / workspace / zone / status; cards show `engine · workspace`.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { MaestroEvent, ModuleSummary } from "@/lib/types";

let capturedOnEvent: ((event: MaestroEvent) => void) | null = null;

vi.mock("@/lib/useMaestroEvents", () => ({
  useMaestroEvents: vi.fn((onEvent: (event: MaestroEvent) => void) => {
    capturedOnEvent = onEvent;
  }),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
  };
});

const listModules = api.listModules as Mock;

function summary(overrides: Partial<ModuleSummary>): ModuleSummary {
  return {
    id: 1,
    name: "mod",
    composer_name: "Bach",
    engine_adapter: "windmill",
    engine_workspace: null,
    runnable_ref: "f/ironman/x",
    apply_zone: "yellow",
    agent_loaded: true,
    pending_proposals: 0, pending_proposal_id: null,
    status: "yellow",
    compute: {},
    created_at: null,
    updated_at: null,
    archived_at: null,
    ...overrides,
  };
}

/** Two engines, two workspaces, mixed zones/statuses — the filter matrix. */
const FLEET: ModuleSummary[] = [
  summary({ id: 1, name: "crm-nudge", runnable_ref: "f/ironman/crm", status: "red", apply_zone: "yellow" }),
  summary({ id: 2, name: "news-digest", engine_workspace: "team-a", runnable_ref: "f/team/news", status: "yellow", apply_zone: "yellow" }),
  summary({ id: 3, name: "invoice-sync", engine_workspace: "team-a", runnable_ref: "f/team/invoices", status: "green", apply_zone: "green" }),
  summary({ id: 4, name: "doc-index", engine_adapter: "airflow", runnable_ref: "dags/doc_index", status: "offline", agent_loaded: false, apply_zone: "green" }),
];

beforeEach(() => {
  capturedOnEvent = null;
  listModules.mockReset();
  listModules.mockResolvedValue(FLEET);
});

afterEach(() => {
  cleanup();
});

async function openFleet() {
  render(<MaestroConsole />);
  await screen.findByText("crm-nudge");
}

function expandAll() {
  fireEvent.click(screen.getByText("Expand all"));
}

describe("fleet grouping from live status", () => {
  it("groups modules by derived status with live counts", async () => {
    await openFleet();

    // Group headers show counts: 1 red, 1 yellow, 1 green, 1 offline.
    // ("Offline" also names the masthead WS indicator, so assert the group
    // via its subtitle.)
    expect(screen.getByText("Needs attention")).toBeInTheDocument();
    expect(screen.getByText("Awaiting approval")).toBeInTheDocument();
    expect(screen.getByText("Healthy")).toBeInTheDocument();
    expect(screen.getByText("No operator agent loaded")).toBeInTheDocument();
    // red + yellow groups are expanded by default — their rows are visible.
    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
    expect(screen.getByText("news-digest")).toBeInTheDocument();
    // green + offline collapsed by default.
    expect(screen.queryByText("invoice-sync")).not.toBeInTheDocument();
  });

  it("cards show engine · workspace context", async () => {
    await openFleet();
    expandAll();

    expect(screen.getByText("windmill · f/ironman/crm")).toBeInTheDocument();
    expect(screen.getByText("windmill · team-a · f/team/news")).toBeInTheDocument();
    expect(screen.getByText("airflow · dags/doc_index")).toBeInTheDocument();
  });

  it("offline modules are visually distinct", async () => {
    await openFleet();
    expandAll();
    expect(await screen.findByText("agent offline")).toBeInTheDocument();
  });

  it("the composer name on each card reads as the operator agent (tooltip)", async () => {
    await openFleet();
    expandAll();
    // The bare composer name is clarified: a tooltip states it's the agent you converse with.
    const tagged = screen.getAllByTitle("Operator agent — converse with Bach");
    expect(tagged.length).toBe(FLEET.length);
    expect(tagged[0]).toHaveTextContent("Bach");
  });
});

describe("WS-driven updates", () => {
  it("a delta updates the relevant badge in place without a reload", async () => {
    await openFleet();
    expect(listModules).toHaveBeenCalledTimes(1);

    // Module 1 recovers: red -> green on the next silent refetch.
    listModules.mockResolvedValue([
      { ...FLEET[0], status: "green" as const },
      ...FLEET.slice(1),
    ]);
    await act(async () => {
      capturedOnEvent!({ type: "registry_reloaded", data: { agents: 4 } });
    });

    await waitFor(() => expect(listModules).toHaveBeenCalledTimes(2));
    // Silent refresh: the loading state never re-entered mid-refetch.
    expect(screen.queryByText("Loading modules…")).not.toBeInTheDocument();
    // The red group's count updated in place — it is now empty.
    expandAll();
    expect(await screen.findByText("No modules in this state.")).toBeInTheDocument();
  });
});

describe("general filter (engine / workspace / zone / status)", () => {
  /** Pick an option in a labeled filter dropdown by its option value. */
  const pick = (label: string, value: string) =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } });

  it("slices by workspace", async () => {
    await openFleet();
    expandAll();
    pick("Workspace", "team-a");

    expect(screen.getByText("news-digest")).toBeInTheDocument();
    expect(screen.getByText("invoice-sync")).toBeInTheDocument();
    expect(screen.queryByText("crm-nudge")).not.toBeInTheDocument();
    expect(screen.queryByText("doc-index")).not.toBeInTheDocument();
    expect(screen.getByText("2 of 4")).toBeInTheDocument();
  });

  it("composes workspace × zone", async () => {
    await openFleet();
    expandAll();
    pick("Workspace", "team-a");
    pick("Rail", "green");

    expect(screen.getByText("invoice-sync")).toBeInTheDocument();
    expect(screen.queryByText("news-digest")).not.toBeInTheDocument();
    expect(screen.getByText("1 of 4")).toBeInTheDocument();
  });

  it("the default-workspace option matches null-workspace modules", async () => {
    await openFleet();
    expandAll();
    pick("Workspace", ""); // the "default workspace" option carries an empty value

    // Modules 1 + 4 have no workspace override; team-a modules drop out.
    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
    expect(screen.getByText("doc-index")).toBeInTheDocument();
    expect(screen.queryByText("news-digest")).not.toBeInTheDocument();
    expect(screen.getByText("2 of 4")).toBeInTheDocument();
  });

  it("slices by engine", async () => {
    await openFleet();
    expandAll();
    pick("Engine", "airflow");

    expect(screen.getByText("doc-index")).toBeInTheDocument();
    expect(screen.queryByText("crm-nudge")).not.toBeInTheDocument();
    expect(screen.getByText("1 of 4")).toBeInTheDocument();
  });

  it("slices by status", async () => {
    await openFleet();
    pick("Status", "red"); // the "needs attention" option

    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
    expect(screen.queryByText("news-digest")).not.toBeInTheDocument();
  });

  it("Clear resets every dimension", async () => {
    await openFleet();
    expandAll();
    pick("Workspace", "team-a");
    pick("Rail", "green");
    expect(screen.queryByText("crm-nudge")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Clear"));
    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
    expect(screen.queryByText("1 of 4")).not.toBeInTheDocument();
  });

  it("selecting the All option clears that dimension", async () => {
    await openFleet();
    const ws = screen.getByLabelText("Workspace");
    pick("Workspace", "team-a");
    expect(screen.queryByText("crm-nudge")).not.toBeInTheDocument();

    // Back to "All" — look up the option's value rather than hard-code the sentinel.
    const allOpt = within(ws).getByRole("option", { name: "All" }) as HTMLOptionElement;
    fireEvent.change(ws, { target: { value: allOpt.value } });
    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
  });
});

describe("a proposal waiting for a decision", () => {
  it("is linked from the module's row on the board", async () => {
    listModules.mockResolvedValue([summary({ id: 5, name: "waiting", pending_proposals: 2, pending_proposal_id: 3001 })]);
    render(<MaestroConsole />);
    expect(await screen.findByText("2 proposals ›")).toBeInTheDocument();
  });
});
