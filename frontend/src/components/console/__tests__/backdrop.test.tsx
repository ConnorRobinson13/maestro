/**
 * ConwayBackdrop — the decorative Conway's Game of Life canvas behind the
 * console. jsdom has no 2D context (stubbed to null in vitest.setup.ts), so this
 * proves the component mounts a non-interactive canvas and bails cleanly rather
 * than throwing where canvas rendering is unavailable.
 */
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import ConwayBackdrop, { stepLife } from "../Backdrop";

afterEach(() => cleanup());

describe("stepLife (Conway rules)", () => {
  const at = (cols: number, rows: number) => (x: number, y: number) => ((y + rows) % rows) * cols + ((x + cols) % cols);

  it("oscillates a blinker and marks the two new cells as born", () => {
    const cols = 5, rows = 5;
    const i = at(cols, rows);
    const grid = new Uint8Array(cols * rows);
    // vertical bar at column 2, rows 1..3
    grid[i(2, 1)] = 1; grid[i(2, 2)] = 1; grid[i(2, 3)] = 1;

    const { next, born, live } = stepLife(grid, cols, rows);

    // Now a horizontal bar at row 2, columns 1..3.
    expect(live).toBe(3);
    expect([next[i(1, 2)], next[i(2, 2)], next[i(3, 2)]]).toEqual([1, 1, 1]);
    // The old bar's ends died.
    expect([next[i(2, 1)], next[i(2, 3)]]).toEqual([0, 0]);
    // Births are the two NEW ends; the surviving center is not a birth.
    expect([born[i(1, 2)], born[i(3, 2)]]).toEqual([1, 1]);
    expect(born[i(2, 2)]).toBe(0);
  });

  it("counts neighbors across the toroidal edges", () => {
    const cols = 3, rows = 3;
    const i = at(cols, rows);
    const grid = new Uint8Array(cols * rows);
    // vertical line down column 0 — spans the full height and wraps.
    grid[i(0, 0)] = 1; grid[i(0, 1)] = 1; grid[i(0, 2)] = 1;

    const { next, born } = stepLife(grid, cols, rows);

    // Center of the line survives (2 vertical neighbors).
    expect(next[i(0, 1)]).toBe(1);
    // Column 2 gets a birth only because x = 3 wraps to column 0 as a neighbor.
    expect(born[i(2, 1)]).toBe(1);
  });
});

describe("ConwayBackdrop", () => {
  it("renders a decorative, non-interactive canvas and bails without a 2D context", () => {
    const { container } = render(<ConwayBackdrop />);
    const canvas = container.querySelector("canvas.mc-life");
    expect(canvas).not.toBeNull();
    // Decorative: hidden from assistive tech.
    expect(canvas!.getAttribute("aria-hidden")).toBe("true");
    // The render above ran the effect; a null 2D context must not throw.
  });
});
