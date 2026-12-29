/**
 * U-17 — converse UX: persistent chat + sanitized rich formatting.
 *
 * Covers the ROADMAP acceptance: history survives reload (rehydrated from
 * `conversation` events); tool invocations show their governance zone;
 * denied/read-only turns are explained; markdown replies render as sanitized
 * rich content — a reply carrying an HTML payload can NEVER become live DOM.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { ConverseResult, EventRow, ModuleDetail, ModuleSummary } from "@/lib/types";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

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
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;
const converse = api.converse as Mock;

const moduleSummary: ModuleSummary = {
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

const moduleDetail: ModuleDetail = { ...moduleSummary, recent_events: [], recent_proposals: [] };

/** Host returns conversation events NEWEST-FIRST. */
const CONVERSATION_EVENTS: EventRow[] = [
  {
    id: 602, module_id: 7, kind: "conversation",
    summary: "invoked f/ironman/news",
    payload: { invoked: true, success: true, run_id: "j_1" },
    created_at: "2026-07-12T10:05:00Z",
  },
  {
    id: 601, module_id: 7, kind: "conversation",
    summary: "why did the last run fail?",
    payload: { message: "why did the last run fail?", reply: "The feed timed out after 30s." },
    created_at: "2026-07-12T10:00:00Z",
  },
];

function converseResult(overrides: Partial<ConverseResult> = {}): ConverseResult {
  return { verb: "converse", zone: "green", reply: "ok", invoked: null, ...overrides };
}

beforeEach(() => {
  for (const m of [listModules, getModule, getModuleMemory, listEvents, converse]) m.mockReset();
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  getModuleMemory.mockResolvedValue([]);
  listEvents.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

async function openModuleScreen() {
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Converse with Chopin");
}

function sendMessage(text: string) {
  const input = screen.getByPlaceholderText("Ask about runs, failures, the fix…");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: "Enter" });
}

describe("history rehydration", () => {
  it("rebuilds the thread from conversation events, oldest first", async () => {
    listEvents.mockResolvedValue(CONVERSATION_EVENTS);
    await openModuleScreen();

    expect(await screen.findByText("why did the last run fail?")).toBeInTheDocument();
    expect(screen.getByText("The feed timed out after 30s.")).toBeInTheDocument();
    // The invoke event renders as a marker — WITHOUT a zone chip: the
    // persisted payload carries no zone, and claiming green would misstate
    // governance (reviewer fix).
    expect(screen.getByText("invoked f/ironman/news")).toBeInTheDocument();
    expect(screen.getByText("invoked the runnable")).toBeInTheDocument();
    expect(screen.queryByText("Green zone")).not.toBeInTheDocument();
    expect(listEvents).toHaveBeenCalledWith(7, { kind: "conversation", limit: 20 });
  });

  it("history survives a reload (fresh mount rehydrates the same thread)", async () => {
    listEvents.mockResolvedValue(CONVERSATION_EVENTS);
    await openModuleScreen();
    await screen.findByText("The feed timed out after 30s.");

    // "Reload": tear the app down and mount a fresh instance — in-session
    // state is gone, but the thread comes back from the events read.
    cleanup();
    render(<MaestroConsole />);
    fireEvent.click(await screen.findByText("news-digest"));
    expect(await screen.findByText("The feed timed out after 30s.")).toBeInTheDocument();
  });

  it("an in-session thread is never clobbered by rehydration", async () => {
    // First visit: no history, operator sends a message.
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({ reply: "It ran clean today." }));
    sendMessage("status?");
    await screen.findByText("It ran clean today.");

    // Navigate away and back — events NOW return history, but the in-session
    // thread already exists and must win.
    listEvents.mockResolvedValue(CONVERSATION_EVENTS);
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "f" });
    await screen.findByText("What needs your attention");
    fireEvent.click(await screen.findByText("news-digest"));
    await screen.findByText("Converse with Chopin");

    expect(await screen.findByText("It ran clean today.")).toBeInTheDocument();
    expect(screen.queryByText("The feed timed out after 30s.")).not.toBeInTheDocument();
  });
});

describe("sanitized rich formatting", () => {
  it("renders a fenced-code reply as highlighted TEXT — an HTML payload never becomes DOM", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({
      reply: 'Here is the fix:\n```ts\nconst x = fetch(url)\n<img src=x onerror="alert(1)">\n```\nDone.',
    }));
    sendMessage("show me");

    expect(await screen.findByText("Here is the fix:")).toBeInTheDocument();
    // The code renders inside a <pre>, tokenized as text segments.
    const pre = document.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre!.textContent).toContain("const x = fetch(url)");
    // The attack payload is LITERAL TEXT: no image element was ever created.
    expect(pre!.textContent).toContain('<img src=x onerror="alert(1)">');
    expect(document.querySelector("img[src='x']")).toBeNull();
  });

  it("a plain-prose reply with an HTML payload stays literal text", async () => {
    // The likelier attack shape: no fence, just prose carrying markup — the
    // text-block path must be exactly as inert as the code path.
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({
      reply: 'Root cause: <img src=x onerror="alert(1)"> in the parser.',
    }));
    sendMessage("diagnose");

    expect(await screen.findByText(/Root cause: <img src=x onerror="alert\(1\)"> in the parser\./)).toBeInTheDocument();
    expect(document.querySelector("img[src='x']")).toBeNull();
  });

  it("an inline-code payload stays literal text", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({
      reply: "check `<script>alert(1)</script>` in the config",
    }));
    sendMessage("check");

    const code = await screen.findByText("<script>alert(1)</script>");
    expect(code.tagName).toBe("CODE");
    expect(document.querySelector("body script")).toBeNull();
  });

  it("renders inline code and bullet lists", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({
      reply: "Two causes:\n- the `RSS_FEED_URL` input was empty\n- upstream returned 503",
    }));
    sendMessage("diagnose");

    expect(await screen.findByText("RSS_FEED_URL")).toBeInTheDocument();
    expect(screen.getByText("RSS_FEED_URL").tagName).toBe("CODE");
    const items = document.querySelectorAll("li");
    expect(items).toHaveLength(2);
    expect(items[1].textContent).toBe("upstream returned 503");
  });

  it("user messages stay verbatim plain text (no rich parsing)", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({ reply: "ok" }));
    sendMessage("what does `main()` do?");

    // The user's backticks render literally — no <code> element from it.
    expect(await screen.findByText("what does `main()` do?")).toBeInTheDocument();
  });
});

describe("inline invoke governance", () => {
  it("an invoked turn shows the marker with its governance zone", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({ reply: "Ran it.", invoked: { run_id: "j_9", success: true, error: null }, zone: "green" }));
    // Opt the turn into invoking first.
    fireEvent.click(screen.getByText("Allow invoke"));
    sendMessage("run it");

    expect(await screen.findByText("invoked the runnable")).toBeInTheDocument();
    expect(screen.getByText("Green zone")).toBeInTheDocument();
  });

  it("a read-only turn is explained, not silent", async () => {
    await openModuleScreen();
    converse.mockResolvedValue(converseResult({ reply: "I can't run it this turn." }));
    sendMessage("run it");

    expect(await screen.findByText("I can't run it this turn.")).toBeInTheDocument();
    expect(screen.getByText("read-only turn — invoke was not permitted (Allow invoke is off)")).toBeInTheDocument();
  });
});
