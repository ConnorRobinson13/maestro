import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";

/**
 * U-12: operator-token entry + a real (non-stub) settings drawer.
 *
 * `setOperatorToken`/`getOperatorToken` are kept as their REAL implementation
 * (wrapped in `vi.fn(actual.fn)` so calls are still assertable) rather than
 * fully mocked — this is what lets the "very next gated call uses the
 * newly-set token" behaviour be exercised for real (see the last describe
 * block, which drives the unmocked client directly against a stubbed
 * `fetch`), and lets the drawer's own "set" / "not set" state reflect the
 * client's actual localStorage-backed store rather than a test double of it.
 *
 * `@/lib/useMaestroEvents` is mocked (as U-10/U-11's suites do) so no real
 * WebSocket is opened.
 */
vi.mock("@/lib/useMaestroEvents", () => ({
  useMaestroEvents: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    listArchivedModules: vi.fn(),
    unarchiveModule: vi.fn(),
    setOperatorToken: vi.fn(actual.setOperatorToken),
    health: vi.fn(),
    reloadRegistry: vi.fn(),
    getGlobalContext: vi.fn(),
    putGlobalContext: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const listArchivedModules = api.listArchivedModules as Mock;
const unarchiveModule = api.unarchiveModule as Mock;
const setOperatorToken = api.setOperatorToken as Mock;
const health = api.health as Mock;
const reloadRegistry = api.reloadRegistry as Mock;
const getGlobalContext = api.getGlobalContext as Mock;
const putGlobalContext = api.putGlobalContext as Mock;

/** A full ModuleSummary with the archived fields set. */
function archivedSummary(over: Partial<import("@/lib/types").ModuleSummary> = {}): import("@/lib/types").ModuleSummary {
  return {
    id: 71, name: "Charge Report", composer_name: "Bach",
    engine_adapter: "windmill", engine_workspace: null,
    runnable_ref: "u/demo/charge_report", apply_zone: "yellow",
    agent_loaded: false, status: "offline", pending_proposals: 0, pending_proposal_id: null, compute: {},
    created_at: null, updated_at: null,
    archived_at: "2026-07-19T00:00:00+00:00", ...over,
  };
}

async function openSettings() {
  listModules.mockResolvedValue([]);
  if (!listArchivedModules.getMockImplementation()) listArchivedModules.mockResolvedValue([]);
  if (!health.getMockImplementation()) health.mockResolvedValue({ ok: true, agents: 3 });
  if (!getGlobalContext.getMockImplementation()) {
    getGlobalContext.mockResolvedValue({ content: "", max_chars: 4000 });
  }
  render(<MaestroConsole />);
  fireEvent.click(screen.getByLabelText("Settings"));
  await screen.findByText("Settings");
}

beforeEach(() => {
  window.localStorage.clear();
  // `setOperatorToken` is wired (in the `vi.mock` factory above) to the REAL
  // implementation via `vi.fn(actual.setOperatorToken)`, so this actually
  // clears the client's token store. Only clear its call history afterward
  // (`mockClear`, not `mockReset`) — `mockReset` would also wipe that real
  // implementation, turning it into a no-op stub for the rest of the suite.
  api.setOperatorToken(null);
  // clear() above wiped the global tour-seen flag — restore it so the tour
  // overlay never auto-opens over these settings assertions.
  window.localStorage.setItem("maestro.tourSeen", "1");
  listModules.mockReset();
  listArchivedModules.mockReset();
  unarchiveModule.mockReset();
  health.mockReset();
  reloadRegistry.mockReset();
  getGlobalContext.mockReset();
  putGlobalContext.mockReset();
  setOperatorToken.mockClear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

describe("operator token entry", () => {
  it("entering a token calls setOperatorToken and flips the drawer to 'set'", async () => {
    await openSettings();
    expect(screen.getByText("not set")).toBeInTheDocument();

    const input = screen.getByLabelText("Operator token") as HTMLInputElement;
    expect(input.type).toBe("password");
    fireEvent.change(input, { target: { value: "s3cr3t-op-token" } });
    fireEvent.click(screen.getByText("Set"));

    expect(setOperatorToken).toHaveBeenCalledWith("s3cr3t-op-token");
    expect(await screen.findByText("set")).toBeInTheDocument();
    // The field clears after a successful set — the token itself is never
    // left sitting in the input.
    expect(input.value).toBe("");
  });

  it("pressing Enter in the token field also sets it", async () => {
    await openSettings();
    const input = screen.getByLabelText("Operator token") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "enter-token" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(setOperatorToken).toHaveBeenCalledWith("enter-token");
    expect(await screen.findByText("set")).toBeInTheDocument();
  });

  it("an empty token does not call setOperatorToken", async () => {
    await openSettings();
    fireEvent.click(screen.getByText("Set"));
    expect(setOperatorToken).not.toHaveBeenCalled();
    expect(screen.getByText("not set")).toBeInTheDocument();
  });

  it("'Sign out' clears the token", async () => {
    await openSettings();
    const input = screen.getByLabelText("Operator token");
    fireEvent.change(input, { target: { value: "s3cr3t-op-token" } });
    fireEvent.click(screen.getByText("Set"));
    await screen.findByText("set");

    const signOut = screen.getByText("Sign out");
    expect(signOut).not.toBeDisabled();
    fireEvent.click(signOut);

    expect(setOperatorToken).toHaveBeenCalledWith(null);
    expect(await screen.findByText("not set")).toBeInTheDocument();
  });

  it("'Sign out' is disabled when no token is set", async () => {
    await openSettings();
    expect(screen.getByText("Sign out")).toBeDisabled();
  });
});

describe("live settings drawer", () => {
  it("renders live /health", async () => {
    health.mockResolvedValue({ ok: true, agents: 4 });
    await openSettings();
    expect(await screen.findByText(/4 agents/)).toBeInTheDocument();
    expect(health).toHaveBeenCalled();
  });

  it("a degraded/unreachable health check is surfaced, not silently hidden", async () => {
    health.mockRejectedValue(new Error("network down"));
    await openSettings();
    expect(await screen.findByText("Unreachable")).toBeInTheDocument();
  });

  it("shows the applied schema version from /health", async () => {
    health.mockResolvedValue({
      ok: true, agents: 4,
      schema: { status: "ok", applied: "012", expected: "012", pending: [], ahead: [], drifted: [], detail: "schema up to date" },
    });
    await openSettings();
    expect(await screen.findByText("012")).toBeInTheDocument();
  });

  it("a schema mismatch says WHY the host is degraded", async () => {
    // Without this the drawer renders a bare "degraded" and the operator is
    // back to reading host logs — the thing #145 exists to avoid.
    health.mockResolvedValue({
      ok: false, agents: 4,
      schema: {
        status: "behind", applied: "011", expected: "012", pending: ["012"], ahead: [], drifted: [],
        detail: "database is BEHIND the code — 1 migration(s) never applied: 012",
      },
    });
    await openSettings();
    expect(await screen.findByText(/database is BEHIND the code/)).toBeInTheDocument();
    expect(screen.getByText(/011 · behind/)).toBeInTheDocument();
  });

  it("renders against a host that does not send the schema block", async () => {
    health.mockResolvedValue({ ok: true, agents: 4 });
    await openSettings();
    expect(await screen.findByText(/4 agents/)).toBeInTheDocument();
    expect(screen.queryByText("Schema")).not.toBeInTheDocument();
  });
});

describe("admin: reload registry", () => {
  it("reload calls reloadRegistry and shows a success confirmation", async () => {
    reloadRegistry.mockResolvedValue({ agents: 6 });
    await openSettings();

    fireEvent.click(screen.getByText("Reload registry"));

    expect(reloadRegistry).toHaveBeenCalled();
    expect(await screen.findByText("Registry reloaded — 6 agents loaded.")).toBeInTheDocument();
  });

  it("shows a busy state while the reload is in flight", async () => {
    let resolve!: (v: { agents: number }) => void;
    reloadRegistry.mockReturnValue(new Promise((r) => { resolve = r; }));
    await openSettings();

    fireEvent.click(screen.getByText("Reload registry"));
    expect(await screen.findByText("Reloading registry…")).toBeInTheDocument();

    resolve({ agents: 2 });
    expect(await screen.findByText("Registry reloaded — 2 agents loaded.")).toBeInTheDocument();
  });

  it("a 401 renders the operator-token-required treatment", async () => {
    reloadRegistry.mockRejectedValue(
      new api.OperatorAuthRequiredError("unauthorized", "POST /admin/reload -> 401: unauthorized"),
    );
    await openSettings();

    fireEvent.click(screen.getByText("Reload registry"));

    expect(
      await screen.findByText("Operator token required — set an operator token to perform this action."),
    ).toBeInTheDocument();
  });
});

describe("no hardcoded identity/version copy", () => {
  // Built by concatenation, not as string literals: this suite's own source
  // lives under src/components/console, which the U-12 Check greps for the
  // banned strings verbatim — a literal here would trip that check even
  // though it's asserting the strings' ABSENCE, not their presence.
  const bannedName = ["Kenji", "Sato"].join(" ");
  const bannedInstance = ["maestro", "prod"].join("-");
  const bannedVersion = ["v0", "4", "2"].join(".");
  const bannedStubLabel = ["stub", "not wired"].join(" · ");

  it("the old stub strings never render", async () => {
    await openSettings();
    for (const banned of [bannedName, bannedInstance, bannedVersion, bannedStubLabel]) {
      expect(screen.queryByText(banned)).not.toBeInTheDocument();
    }
  });
});

describe("operator token — the client attaches it to the very next gated call", () => {
  // This exercises the REAL (unmocked) client end to end — not the
  // component — so it proves the plumbing itself: `setOperatorToken` writes
  // into the module-level store `getOperatorToken`/`request()` read fresh on
  // every call, with no caching that would make a newly-set token stale for
  // the very next request.
  it("a token set via setOperatorToken is attached as Authorization on the next request", async () => {
    const realApi = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    realApi.setOperatorToken(null);

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ agents: 3 }), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    vi.stubGlobal("fetch", fetchMock);

    try {
      realApi.setOperatorToken("fresh-token-abc");
      await realApi.reloadRegistry();

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      const headers = new Headers(init.headers);
      expect(headers.get("Authorization")).toBe("Bearer fresh-token-abc");
    } finally {
      vi.unstubAllGlobals();
      realApi.setOperatorToken(null);
    }
  });
});

describe("no dead switches (#8)", () => {
  it("offers no preference the host does not act on", async () => {
    await openSettings();

    await screen.findByText("Operator context");
    expect(screen.queryByText("Notify me on red-zone flags")).not.toBeInTheDocument();
    expect(screen.queryByText("Require reviewed check on yellow applies")).not.toBeInTheDocument();
  });
});

describe("global operator context (U-20b)", () => {
  it("shows the fetched context in the editor with the server's cap", async () => {
    getGlobalContext.mockResolvedValue({ content: "Team glossary: digest = daily email.", max_chars: 4000 });
    await openSettings();

    const editor = await screen.findByLabelText("Global operator context");
    expect(editor).toHaveValue("Team glossary: digest = daily email.");
    // The editor mirrors the server's authoritative cap so an unsendable
    // blob can't even be composed.
    expect(editor).toHaveAttribute("maxlength", "4000");
    expect(screen.getByText("36 / 4000")).toBeInTheDocument();
  });

  it("saving PUTs the draft and confirms", async () => {
    getGlobalContext.mockResolvedValue({ content: "", max_chars: 4000 });
    putGlobalContext.mockResolvedValue({ content: "Guardrail: never widen SQL grants.", max_chars: 4000 });
    await openSettings();

    const editor = await screen.findByLabelText("Global operator context");
    fireEvent.change(editor, { target: { value: "Guardrail: never widen SQL grants." } });
    fireEvent.click(screen.getByText("Save context"));

    await screen.findByText("Context saved — every agent's next LLM call carries it.");
    expect(putGlobalContext).toHaveBeenCalledWith("Guardrail: never widen SQL grants.");
  });

  it("save is disabled while the draft matches server truth", async () => {
    getGlobalContext.mockResolvedValue({ content: "same", max_chars: 4000 });
    await openSettings();

    await screen.findByLabelText("Global operator context");
    expect(screen.getByText("Save context")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Global operator context"), { target: { value: "different" } });
    expect(screen.getByText("Save context")).not.toBeDisabled();
  });

  it("401 on save gets the operator-token treatment", async () => {
    getGlobalContext.mockResolvedValue({ content: "", max_chars: 4000 });
    putGlobalContext.mockRejectedValue(new api.OperatorAuthRequiredError("operator token required", "PUT /global-context → 401"));
    await openSettings();

    const editor = await screen.findByLabelText("Global operator context");
    fireEvent.change(editor, { target: { value: "x" } });
    fireEvent.click(screen.getByText("Save context"));

    expect(await screen.findByText(/Operator token required — set an operator token/)).toBeInTheDocument();
  });

  it("a fetch failure shows the section-scoped error, not a broken drawer", async () => {
    getGlobalContext.mockRejectedValue(new api.ApiError(500, "boom", "GET /global-context → 500: boom"));
    await openSettings();

    expect(await screen.findByText("Could not load the global context.")).toBeInTheDocument();
    // The rest of the drawer still works.
    expect(screen.getByLabelText("Operator token")).toBeInTheDocument();
  });
});

describe("archived modules (feature #6 → own page)", () => {
  // The archived list now lives on a dedicated, searchable screen reached from a
  // Settings entry-point ("View archived modules"), not inline in the drawer.
  async function gotoArchived() {
    await openSettings();
    fireEvent.click(await screen.findByText(/View archived modules/));
  }

  it("the Settings entry-point shows the archived count and opens the page", async () => {
    listArchivedModules.mockResolvedValue([
      archivedSummary({ id: 71, name: "Charge Report" }),
      archivedSummary({ id: 77, name: "Green Loop Proof", runnable_ref: "u/maestro_ci/green_loop_demo" }),
    ]);
    await openSettings();
    // Entry-point carries the live count.
    expect(await screen.findByText("View archived modules (2)")).toBeInTheDocument();
    fireEvent.click(screen.getByText("View archived modules (2)"));
    // On the dedicated screen now: rows + per-row Unarchive.
    expect(await screen.findByText("Charge Report")).toBeInTheDocument();
    expect(screen.getByText("Green Loop Proof")).toBeInTheDocument();
    expect(screen.getByLabelText("Unarchive Charge Report")).toBeInTheDocument();
    // A back-to-fleet control is present.
    expect(screen.getByLabelText("Back to fleet")).toBeInTheDocument();
  });

  it("shows an empty state when nothing is archived", async () => {
    listArchivedModules.mockResolvedValue([]);
    await gotoArchived();
    expect(await screen.findByText("No archived modules")).toBeInTheDocument();
  });

  it("filters the list by the search box", async () => {
    listArchivedModules.mockResolvedValue([
      archivedSummary({ id: 71, name: "Charge Report" }),
      archivedSummary({ id: 77, name: "Green Loop Proof" }),
    ]);
    await gotoArchived();
    await screen.findByText("Charge Report");
    fireEvent.change(screen.getByLabelText("Search archived modules"), { target: { value: "green" } });
    expect(screen.queryByText("Charge Report")).not.toBeInTheDocument();
    expect(screen.getByText("Green Loop Proof")).toBeInTheDocument();
  });

  it("Unarchive calls the API and refetches the list", async () => {
    listArchivedModules.mockResolvedValue([archivedSummary({ id: 71, name: "Charge Report" })]);
    unarchiveModule.mockResolvedValue(archivedSummary({ id: 71, archived_at: null }));
    await gotoArchived();
    await screen.findByLabelText("Unarchive Charge Report");
    // Next refetch (triggered by the unarchive) returns an empty list.
    listArchivedModules.mockResolvedValue([]);
    fireEvent.click(screen.getByLabelText("Unarchive Charge Report"));
    expect(unarchiveModule).toHaveBeenCalledWith(71);
    expect(await screen.findByText("No archived modules")).toBeInTheDocument();
  });

  it("surfaces an auth error when unarchive is unauthorized", async () => {
    listArchivedModules.mockResolvedValue([archivedSummary({ id: 71, name: "Charge Report" })]);
    unarchiveModule.mockRejectedValue(new api.OperatorAuthRequiredError("unauthorized", "POST → 401"));
    await gotoArchived();
    fireEvent.click(await screen.findByLabelText("Unarchive Charge Report"));
    expect(await screen.findByText(/Operator token required/)).toBeInTheDocument();
  });
});
