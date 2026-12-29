import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type {
  ConverseResult,
  FailureRow,
  ModuleDetail,
  ModuleSummary,
} from "@/lib/types";

/**
 * U-11: DLQ Replay wired live (`replayDlq`) and Converse wired live
 * (`converse`, with an `allow_invoke` governance toggle). Mocks `@/lib/api`
 * so every scenario is driven by controlled wire payloads, and mocks
 * `@/lib/useMaestroEvents` (as U-10's own test suite does) so no real
 * WebSocket is opened — these tests only exercise the direct
 * replay/converse round-trips, not the WS-driven refresh path.
 */
vi.mock("@/lib/useMaestroEvents", () => ({
  // no-op: this suite drives replay/converse directly, not via WS deltas.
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
    listDlq: vi.fn(),
    replayDlq: vi.fn(),
    converse: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const listDlq = api.listDlq as Mock;
const replayDlq = api.replayDlq as Mock;
const converse = api.converse as Mock;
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
  pending_proposals: 0, pending_proposal_id: null,
  // Fleet grouping ("status") is independent of the apply rail — keep this
  // in a group that's expanded by default (openGroups seeds red/yellow open,
  // green/offline collapsed) so the module row is visible without an extra
  // "Expand" click.
  status: "yellow",
  compute: {},
  created_at: null,
  updated_at: null,
  archived_at: null,
};

const moduleDetail: ModuleDetail = {
  ...moduleSummary,
  recent_events: [],
  recent_proposals: [],
};

const dlqRow: FailureRow = {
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
};

const replayedRow: FailureRow = {
  ...dlqRow,
  job_id: "j_Re4L1_replay",
  status: "pending",
  attempts: 0,
  last_error: null,
  next_attempt_at: new Date(Date.now() + 60_000).toISOString(),
};

function converseResult(overrides: Partial<ConverseResult> = {}): ConverseResult {
  return {
    verb: "converse",
    zone: "green",
    reply: "The failures cluster around a single flaky upstream feed — I've drafted a guard for it.",
    invoked: null,
    not_invoked: null,
    ...overrides,
  };
}

// The three strings the old `sendChat` cycled through — must NEVER appear
// after a real `converse` round-trip.
const CANNED_STRINGS = [
  "Looking at the last 24h, the failures cluster around one upstream dependency. The fix I drafted isolates it so a single bad input can no longer take down the whole run.",
  "This has failed a handful of times this week, always the same root cause. My proposal adds a guard plus a timeout on that path.",
  "No schema or secret changes are involved — it is a control-flow-only patch, which is reflected in the impact zone I assigned.",
];

async function goToDlq() {
  listModules.mockResolvedValue([moduleSummary]);
  render(<MaestroConsole />);
  await screen.findByText("news-digest");
  fireEvent.keyDown(window, { key: "g" });
  fireEvent.keyDown(window, { key: "d" });
  await screen.findByText("Dead-letter queue");
}

async function openModuleChat() {
  listModules.mockResolvedValue([moduleSummary]);
  getModule.mockResolvedValue(moduleDetail);
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Converse with Chopin");
}

function sendMessage(text: string) {
  const input = screen.getByPlaceholderText("Ask about runs, failures, the fix…");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: "Enter" });
}

beforeEach(() => {
  listEvents.mockReset();
  listEvents.mockResolvedValue([]);
  getModuleMemory.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listModules.mockReset();
  getModule.mockReset();
  listDlq.mockReset();
  replayDlq.mockReset();
  converse.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("dlq replay", () => {
  it("success updates the row in place", async () => {
    listDlq.mockResolvedValue([dlqRow]);
    await goToDlq();
    expect(await screen.findByText("j_9Fk2_88aa")).toBeInTheDocument();

    replayDlq.mockResolvedValue(replayedRow);
    fireEvent.click(screen.getByText("Replay"));

    expect(await screen.findByText("j_Re4L1_replay")).toBeInTheDocument();
    expect(screen.queryByText("j_9Fk2_88aa")).not.toBeInTheDocument();
    expect(screen.getByText("0/5")).toBeInTheDocument();
    expect(replayDlq).toHaveBeenCalledWith(1);
  });

  it("a 401 renders the operator-token-required treatment on the row", async () => {
    listDlq.mockResolvedValue([dlqRow]);
    await goToDlq();
    await screen.findByText("j_9Fk2_88aa");

    replayDlq.mockRejectedValue(
      new api.OperatorAuthRequiredError("unauthorized", "POST /dlq/1/replay -> 401: unauthorized"),
    );
    fireEvent.click(screen.getByText("Replay"));

    expect(
      await screen.findByText("Operator token required — set an operator token to perform this action."),
    ).toBeInTheDocument();
    // Row still shows the pre-replay data — the failed action didn't corrupt it.
    expect(screen.getByText("j_9Fk2_88aa")).toBeInTheDocument();
  });

  it("a failure surfaces a row-scoped error, not a global crash", async () => {
    listDlq.mockResolvedValue([dlqRow]);
    await goToDlq();
    await screen.findByText("j_9Fk2_88aa");

    replayDlq.mockRejectedValue(
      new api.ApiError(500, "engine unreachable", "POST /dlq/1/replay -> 500: engine unreachable"),
    );
    fireEvent.click(screen.getByText("Replay"));

    expect(await screen.findByText("engine unreachable")).toBeInTheDocument();
    // The screen itself is intact — header + row still render.
    expect(screen.getByText("Dead-letter queue")).toBeInTheDocument();
    expect(screen.getByText("j_9Fk2_88aa")).toBeInTheDocument();
  });
});

describe("converse", () => {
  it("round-trips a real message and renders the real reply", async () => {
    await openModuleChat();
    converse.mockResolvedValue(converseResult({ reply: "Real reply from the operator agent." }));

    sendMessage("what's failing?");

    expect(await screen.findByText("Real reply from the operator agent.")).toBeInTheDocument();
    expect(converse).toHaveBeenCalledWith(7, "what's failing?", false);
  });

  it("canned strings are gone after a real send", async () => {
    await openModuleChat();
    converse.mockResolvedValue(converseResult());

    sendMessage("what's failing?");
    await screen.findByText(converseResult().reply);

    for (const canned of CANNED_STRINGS) {
      expect(screen.queryByText(canned)).not.toBeInTheDocument();
    }
  });

  it("the allow_invoke toggle changes converse's third argument", async () => {
    await openModuleChat();
    converse.mockResolvedValue(converseResult());
    expect(screen.getByText("Off — read-only replies only.")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Allow invoke"));
    expect(await screen.findByText("On — your next message runs this script. Put arguments in it as JSON.")).toBeInTheDocument();

    sendMessage("go ahead and run it");

    expect(await screen.findByText(converseResult().reply)).toBeInTheDocument();
    expect(converse).toHaveBeenCalledWith(7, "go ahead and run it", true);

    // One message, one run: the next is read-only unless it is turned on again.
    expect(screen.getByText("Off — read-only replies only.")).toBeInTheDocument();
    sendMessage("and now?");
    await waitFor(() => expect(converse).toHaveBeenLastCalledWith(7, "and now?", false));
  });

  it("turning it on for a module does not carry to the next visit", async () => {
    await openModuleChat();
    fireEvent.click(screen.getByText("Allow invoke"));
    fireEvent.click(screen.getByText("Back to fleet"));
    fireEvent.click(await screen.findByText("news-digest"));
    expect(await screen.findByText("Off — read-only replies only.")).toBeInTheDocument();
  });

  it("says when a run failed, and why one did not start", async () => {
    await openModuleChat();
    converse.mockResolvedValueOnce(converseResult({ reply: "one", invoked: { run_id: "j", success: false, error: "HTTP 500" } }));
    sendMessage("run it");
    expect(await screen.findByText("invoked the runnable — the run failed")).toBeInTheDocument();
    converse.mockResolvedValueOnce(converseResult({ reply: "two", not_invoked: "the arguments are not valid JSON" }));
    sendMessage("run {x}");
    expect(await screen.findByText(/not run — the arguments are not valid JSON/)).toBeInTheDocument();
  });

  it("renders an invoked marker when ConverseResult.invoked is set", async () => {
    await openModuleChat();
    converse.mockResolvedValue(converseResult({ invoked: { run_id: "run_123", success: true, error: null } }));

    sendMessage("run it");

    expect(await screen.findByText(converseResult().reply)).toBeInTheDocument();
    expect(screen.getByText("invoked the runnable")).toBeInTheDocument();
  });

  it("a failure renders a retryable chat-level error, and retry resends the same message", async () => {
    await openModuleChat();
    converse.mockRejectedValueOnce(
      new api.ApiError(500, "compute unavailable", "POST /modules/7/converse -> 500: compute unavailable"),
    );

    sendMessage("what's failing?");

    expect(await screen.findByText("compute unavailable")).toBeInTheDocument();
    const retryBtn = screen.getByText("Retry");

    converse.mockResolvedValueOnce(converseResult({ reply: "Recovered reply." }));
    fireEvent.click(retryBtn);

    expect(await screen.findByText("Recovered reply.")).toBeInTheDocument();
    expect(converse).toHaveBeenCalledTimes(2);
    expect(converse).toHaveBeenNthCalledWith(2, 7, "what's failing?", false);
  });

  it("a 401 renders the operator-token-required treatment in the chat", async () => {
    await openModuleChat();
    converse.mockRejectedValue(
      new api.OperatorAuthRequiredError("unauthorized", "POST /modules/7/converse -> 401: unauthorized"),
    );

    sendMessage("what's failing?");

    expect(
      await screen.findByText("Operator token required — set an operator token to perform this action."),
    ).toBeInTheDocument();
  });
});

// The only rAF callers in this path are the (here-dormant) Tour and the converse
// reply's typewriter reveal, so an rAF spy cleanly distinguishes animated vs
// instant rendering. The suite default is reduced-motion (see vitest.setup.ts).
describe("converse typewriter reveal", () => {
  const reducedMotion = window.matchMedia;
  const motionAllowed = ((query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;

  afterEach(() => { window.matchMedia = reducedMotion; vi.restoreAllMocks(); });

  it("reveals the reply through requestAnimationFrame when motion is allowed", async () => {
    window.matchMedia = motionAllowed;
    await openModuleChat();
    converse.mockResolvedValue(converseResult({ reply: "Streamed reply." }));
    const raf = vi.spyOn(window, "requestAnimationFrame");

    sendMessage("stream it");
    // The whole reply still lands…
    expect(await screen.findByText("Streamed reply.")).toBeInTheDocument();
    // …and it was driven by the animation-frame loop, not painted instantly.
    expect(raf).toHaveBeenCalled();
  });

  it("renders the reply instantly under prefers-reduced-motion (no rAF)", async () => {
    await openModuleChat(); // suite default matchMedia reports reduced motion
    converse.mockResolvedValue(converseResult({ reply: "Instant reply." }));
    const raf = vi.spyOn(window, "requestAnimationFrame");

    sendMessage("no motion");
    expect(await screen.findByText("Instant reply.")).toBeInTheDocument();
    expect(raf).not.toHaveBeenCalled();
  });
});

describe("a write in flight outlives the screen it started on", () => {
  it("is still busy after leaving the queue and coming back, and cannot be sent twice", async () => {
    listDlq.mockResolvedValue([dlqRow]);
    let finish: (row: FailureRow) => void = () => {};
    replayDlq.mockReturnValueOnce(new Promise<FailureRow>((resolve) => { finish = resolve; }));
    await goToDlq();
    fireEvent.click(await screen.findByText("Replay"));

    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "f" });
    await screen.findByText("news-digest");
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "d" });

    fireEvent.click(await screen.findByText("Replaying…"));
    expect(replayDlq).toHaveBeenCalledTimes(1);
    await act(async () => finish(replayedRow));
    expect(screen.getByText("Replay")).toBeInTheDocument();
  });
});
