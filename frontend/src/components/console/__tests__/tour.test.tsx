/**
 * #2 — the first-run cockpit tour (coach-marks). Auto-opens once, is reopenable
 * from the masthead "?", walks Next/Back, and marks itself seen on Done/Skip.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, listModules: vi.fn() };
});

const listModules = api.listModules as Mock;
const TOUR_SEEN = "maestro.tourSeen";

beforeEach(() => {
  listModules.mockReset();
  listModules.mockResolvedValue([]);
});

afterEach(() => cleanup());

async function renderFirstRun() {
  window.localStorage.removeItem(TOUR_SEEN); // undo the global "seen" default
  render(<MaestroConsole />);
  await screen.findByText("Welcome to Maestro");
}

describe("first-run tour", () => {
  it("auto-opens on first visit", async () => {
    await renderFirstRun();
    expect(screen.getByText("Welcome to Maestro")).toBeInTheDocument();
    expect(screen.getByText("1 / 5")).toBeInTheDocument();
  });

  it("does NOT auto-open once seen", async () => {
    window.localStorage.setItem(TOUR_SEEN, "1");
    render(<MaestroConsole />);
    await screen.findByText("No modules registered yet");
    expect(screen.queryByText("Welcome to Maestro")).not.toBeInTheDocument();
  });

  it("Next walks through every step and Done closes + marks seen", async () => {
    await renderFirstRun();
    for (const title of ["Your fleet", "Filter the fleet", "Onboard scripts", "Settings"]) {
      fireEvent.click(screen.getByText("Next"));
      expect(screen.getByText(title)).toBeInTheDocument();
    }
    // Last step shows Done, not Next.
    expect(screen.queryByText("Next")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Done"));
    expect(screen.queryByText("Settings")).not.toBeInTheDocument(); // tour closed
    expect(window.localStorage.getItem(TOUR_SEEN)).toBe("1");
  });

  it("Back returns to the previous step", async () => {
    await renderFirstRun();
    fireEvent.click(screen.getByText("Next"));
    expect(screen.getByText("Your fleet")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Back"));
    expect(screen.getByText("Welcome to Maestro")).toBeInTheDocument();
  });

  it("Skip closes the tour and marks it seen", async () => {
    await renderFirstRun();
    fireEvent.click(screen.getByText("Skip"));
    expect(screen.queryByText("Welcome to Maestro")).not.toBeInTheDocument();
    expect(window.localStorage.getItem(TOUR_SEEN)).toBe("1");
  });

  it("Escape closes the tour and marks it seen", async () => {
    await renderFirstRun();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByText("Welcome to Maestro")).not.toBeInTheDocument();
    expect(window.localStorage.getItem(TOUR_SEEN)).toBe("1");
  });

  it("the masthead ? button reopens the tour after it's been seen", async () => {
    window.localStorage.setItem(TOUR_SEEN, "1");
    render(<MaestroConsole />);
    await screen.findByText("No modules registered yet");
    fireEvent.click(screen.getByLabelText("Take the tour"));
    expect(screen.getByText("Welcome to Maestro")).toBeInTheDocument();
  });
});
