import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type {
  ConverseResult,
  ModuleDetail,
  ModuleSummary,
} from "@/lib/types";

/**
 * H-03: converse threads must be PER-MODULE. The console previously held a
 * single global `chat` array, so every module's sidebar chat showed the SAME
 * conversation — a message sent to module A bled into module B. This suite
 * proves each module owns an independent in-session thread: A's reply is
 * invisible from B, and returning to A restores A's thread.
 *
 * Mocks `@/lib/api` (controlled wire payloads) and `@/lib/useMaestroEvents`
 * (no WebSocket), mirroring the U-11 converse suite.
 */
vi.mock("@/lib/useMaestroEvents", () => ({
  useMaestroEvents: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    converse: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const converse = api.converse as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;

// --------------------------------------------------------------------------- //
// Fixtures — two distinct modules (both "yellow" so their fleet group is
// expanded by default and the rows are clickable without an extra step).
// --------------------------------------------------------------------------- //

const moduleA: ModuleSummary = {
  id: 7,
  name: "news-digest",
  composer_name: "Chopin",
  engine_adapter: "windmill",
  engine_workspace: null,
  runnable_ref: "f/ironman/news",
  apply_zone: "yellow",
  agent_loaded: true,
  pending_proposals: 0, pending_proposal_id: null,
  status: "yellow",
  compute: {},
  created_at: null,
  updated_at: null,
  archived_at: null,
};

const moduleB: ModuleSummary = {
  ...moduleA,
  id: 8,
  name: "billing-sync",
  composer_name: "Liszt",
  runnable_ref: "f/ironman/billing",
};

const detailA: ModuleDetail = { ...moduleA, recent_events: [], recent_proposals: [] };
const detailB: ModuleDetail = { ...moduleB, recent_events: [], recent_proposals: [] };

function converseResult(overrides: Partial<ConverseResult> = {}): ConverseResult {
  return {
    verb: "converse",
    zone: "green",
    reply: "Reply for module A.",
    invoked: null,
    ...overrides,
  };
}

const SEED_GREETING =
  "I'm this module's operator agent. Ask me about its runs, failures, or any proposal I've drafted.";

function sendMessage(text: string) {
  const input = screen.getByPlaceholderText("Ask about runs, failures, the fix…");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: "Enter" });
}

async function openModule(name: string, composer: string) {
  fireEvent.click(await screen.findByText(name));
  await screen.findByText(`Converse with ${composer}`);
}

function backToFleet() {
  // Keyboard nav: `g` then `f` returns to the fleet screen.
  fireEvent.keyDown(window, { key: "g" });
  fireEvent.keyDown(window, { key: "f" });
}

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  converse.mockReset();
  listModules.mockResolvedValue([moduleA, moduleB]);
  getModule.mockImplementation((id: number) =>
    Promise.resolve(id === 7 ? detailA : detailB),
  );
});

afterEach(() => {
  cleanup();
});

describe("per-module converse isolation", () => {
  it("a message in module A does not appear in module B", async () => {
    converse.mockResolvedValue(converseResult({ reply: "Reply for module A." }));
    render(<MaestroConsole />);

    // Chat in A.
    await openModule("news-digest", "Chopin");
    sendMessage("what's failing in A?");
    expect(await screen.findByText("Reply for module A.")).toBeInTheDocument();
    expect(screen.getByText("what's failing in A?")).toBeInTheDocument();
    expect(converse).toHaveBeenCalledWith(7, "what's failing in A?", false);

    // Switch to B — its thread is independent (just the seed greeting).
    backToFleet();
    await openModule("billing-sync", "Liszt");
    expect(screen.queryByText("Reply for module A.")).not.toBeInTheDocument();
    expect(screen.queryByText("what's failing in A?")).not.toBeInTheDocument();
    expect(screen.getByText(SEED_GREETING)).toBeInTheDocument();
  });

  it("returning to a module restores its in-session thread", async () => {
    converse.mockResolvedValue(converseResult({ reply: "Reply for module A." }));
    render(<MaestroConsole />);

    await openModule("news-digest", "Chopin");
    sendMessage("remember this, A");
    await screen.findByText("Reply for module A.");

    // Leave to B, then come back to A.
    backToFleet();
    await openModule("billing-sync", "Liszt");
    backToFleet();
    await openModule("news-digest", "Chopin");

    // A's thread is intact — both the user turn and the agent reply survive.
    expect(screen.getByText("remember this, A")).toBeInTheDocument();
    expect(screen.getByText("Reply for module A.")).toBeInTheDocument();
  });

  it("each module addresses converse with its own id", async () => {
    converse.mockResolvedValue(converseResult({ reply: "ack" }));
    render(<MaestroConsole />);

    await openModule("news-digest", "Chopin");
    sendMessage("hi A");
    await screen.findByText("ack");

    backToFleet();
    await openModule("billing-sync", "Liszt");
    sendMessage("hi B");
    // Two acks now exist (one per thread across the session), so scope the wait.
    await vi.waitFor(() => expect(converse).toHaveBeenCalledWith(8, "hi B", false));

    expect(converse).toHaveBeenCalledWith(7, "hi A", false);
    expect(converse).toHaveBeenCalledWith(8, "hi B", false);
  });

  it("a reply that resolves AFTER navigating away lands in the origin module, not the current one", async () => {
    // This pins the `mid` capture — the subtlest thing the fix protects. A
    // regression that read live `moduleId` at resolve-time (instead of the
    // captured `mid`) would route A's late reply into B and still pass the
    // other tests. Here converse stays pending until we've switched to B.
    let resolveConverse: (r: ConverseResult) => void = () => {};
    converse.mockReturnValue(
      new Promise<ConverseResult>((r) => {
        resolveConverse = r;
      }),
    );
    render(<MaestroConsole />);

    await openModule("news-digest", "Chopin");
    sendMessage("slow question in A");
    expect(screen.getByText("slow question in A")).toBeInTheDocument();

    // Switch to B while A's round-trip is still in flight.
    backToFleet();
    await openModule("billing-sync", "Liszt");
    expect(screen.getByText(SEED_GREETING)).toBeInTheDocument();

    // A's reply resolves now — mid was captured as 7, so it must land in A.
    resolveConverse(converseResult({ reply: "late reply for A" }));

    // Return to A: the late reply is there (this findByText also flushes the
    // resolved-promise state update deterministically).
    backToFleet();
    await openModule("news-digest", "Chopin");
    expect(await screen.findByText("late reply for A")).toBeInTheDocument();

    // And it never bled into B.
    backToFleet();
    await openModule("billing-sync", "Liszt");
    expect(screen.queryByText("late reply for A")).not.toBeInTheDocument();
    expect(screen.getByText(SEED_GREETING)).toBeInTheDocument();
  });
});
