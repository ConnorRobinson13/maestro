/**
 * U-24 — CostPanel: per-agent + fleet LLM spend, against a mocked client.
 *
 * Covers the cockpit surface: the fleet SUMMARY (inline on the board) shows the
 * executive fleet-total headline + a "View full breakdown" drill-in, with NO
 * inline per-Module table; the fleet DETAIL (`detailed`, the dedicated cost
 * page) shows the ranked per-Module breakdown; module mode shows one agent's
 * spend; loading + error states degrade cleanly.
 */
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import CostPanel from "../CostPanel";
import * as api from "@/lib/api";
import type { CostSummary } from "@/lib/types";

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, getCosts: vi.fn() };
});

const getCosts = api.getCosts as Mock;

const SUMMARY: CostSummary = {
  modules: [
    { module_id: 1, name: "crm-nudge", composer_name: "Bach", calls: 4, input_tokens: 1200, output_tokens: 400, cost_usd: 0.0132 },
    { module_id: 2, name: "news-digest", composer_name: "Chopin", calls: 2, input_tokens: 300, output_tokens: 90, cost_usd: 0.0 },
    { module_id: 3, name: "lead-enrich", composer_name: "Liszt", calls: 3, input_tokens: 500, output_tokens: 150, cost_usd: 0.0091 },
  ],
  // Distinct from every per-module value so getByText is unambiguous.
  total: { calls: 9, input_tokens: 2000, output_tokens: 640, cost_usd: 0.0223 },
};

beforeEach(() => {
  getCosts.mockReset();
  getCosts.mockResolvedValue(SUMMARY);
});

afterEach(() => cleanup());

describe("CostPanel — fleet summary (inline on the board)", () => {
  it("shows the executive fleet total but NOT the per-module table", async () => {
    render(<CostPanel />);
    expect(await screen.findByText("Fleet LLM spend")).toBeInTheDocument();
    // Fleet-total headline (0.0223 -> $0.0223, sub-dollar precision).
    expect(screen.getByText("$0.0223")).toBeInTheDocument();
    // The per-module breakdown is NOT inline — it lives on the cost page.
    expect(screen.queryByText("crm-nudge")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(getCosts).toHaveBeenCalledTimes(1);
  });

  it("shows a 'View full breakdown' drill-in when onViewBreakdown is provided", async () => {
    const onView = vi.fn();
    render(<CostPanel onViewBreakdown={onView} />);
    const link = await screen.findByRole("button", { name: /View full breakdown/ });
    link.click();
    expect(onView).toHaveBeenCalledTimes(1);
  });

  it("omits the drill-in when there are no modules", async () => {
    getCosts.mockResolvedValue({ modules: [], total: { calls: 0, input_tokens: 0, output_tokens: 0, cost_usd: 0 } });
    render(<CostPanel onViewBreakdown={vi.fn()} />);
    await screen.findByText("Fleet LLM spend");
    expect(screen.queryByRole("button", { name: /View full breakdown/ })).not.toBeInTheDocument();
  });
});

describe("CostPanel — fleet detail (the cost page)", () => {
  it("shows the fleet total and the ranked per-module breakdown", async () => {
    render(<CostPanel detailed />);
    expect(await screen.findByText("Fleet LLM spend")).toBeInTheDocument();
    expect(screen.getByText("$0.0223")).toBeInTheDocument();
    expect(screen.getByText("crm-nudge")).toBeInTheDocument();
    expect(screen.getByText("news-digest")).toBeInTheDocument();
    expect(screen.getByText("lead-enrich")).toBeInTheDocument();
    // A zero-spend module renders $0.00.
    expect(screen.getByText("$0.00")).toBeInTheDocument();
  });

  it("ranks modules by spend (highest first)", async () => {
    render(<CostPanel detailed />);
    await screen.findByText("crm-nudge");
    const rows = screen.getAllByRole("row").slice(1); // drop the header row
    expect(rows[0]).toHaveTextContent("crm-nudge");
    expect(rows[1]).toHaveTextContent("lead-enrich");
    expect(rows[2]).toHaveTextContent("news-digest");
  });
});

describe("CostPanel — module mode", () => {
  it("shows a single agent's spend", async () => {
    render(<CostPanel moduleId={1} />);
    expect(await screen.findByText("Agent spend")).toBeInTheDocument();
    expect(screen.getByText("$0.0132")).toBeInTheDocument();
    // No fleet breakdown table in module mode.
    expect(screen.queryByText("Fleet LLM spend")).not.toBeInTheDocument();
  });

  it("shows zeroes for a module with no recorded spend", async () => {
    render(<CostPanel moduleId={2} />);
    await screen.findByText("Agent spend");
    expect(screen.getByText("$0.00")).toBeInTheDocument();
  });

  it("shows zeroes for a module absent from the summary", async () => {
    render(<CostPanel moduleId={999} />);
    await screen.findByText("Agent spend");
    expect(screen.getByText("$0.00")).toBeInTheDocument();
  });
});

describe("CostPanel — states", () => {
  it("renders an error when the fetch fails", async () => {
    getCosts.mockRejectedValue(new Error("host down"));
    render(<CostPanel />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("host down"));
  });
});
