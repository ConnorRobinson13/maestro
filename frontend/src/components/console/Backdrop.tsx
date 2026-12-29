"use client";

import { useEffect, useRef } from "react";

/** One Conway generation on a toroidal (wrapping) `cols`×`rows` board.
 * Returns the next board, a `born` mask (cells that turned on this generation —
 * drawn crimson), and the live count (used to detect stagnation). Pure + exported
 * so the B3/S23 rules and wrap can be unit-tested without a canvas. */
export function stepLife(grid: Uint8Array, cols: number, rows: number): { next: Uint8Array; born: Uint8Array; live: number } {
  const idx = (x: number, y: number) => ((y + rows) % rows) * cols + ((x + cols) % cols);
  const next = new Uint8Array(grid.length);
  const born = new Uint8Array(grid.length);
  let live = 0;
  for (let y = 0; y < rows; y++) {
    for (let x = 0; x < cols; x++) {
      let n = 0;
      for (let dy = -1; dy <= 1; dy++)
        for (let dx = -1; dx <= 1; dx++)
          if (dx || dy) n += grid[idx(x + dx, y + dy)];
      const i = idx(x, y);
      const alive = grid[i];
      const on = (alive && (n === 2 || n === 3)) || (!alive && n === 3) ? 1 : 0;
      next[i] = on;
      born[i] = on && !alive ? 1 : 0; // a birth this generation
      live += on;
    }
  }
  return { next, born, live };
}

/**
 * ConwayBackdrop — a faint Conway's Game of Life running on a fixed,
 * full-viewport canvas behind the whole console. Inspired by the ambient
 * backdrop on Connor's personal site. Content sits above it (`<main>` is
 * z-index 1) and solid card/section backgrounds occlude it, so it reads as a
 * living field only in the open gutters.
 *
 * Live cells are ink; a cell newly BORN this generation is crimson for one tick
 * before settling, giving the field a drifting leading edge. Re-seeds if it stagnates so
 * it never freezes empty. Honors `prefers-reduced-motion` — it paints a single
 * static seeded frame and never ticks. Bails cleanly where 2D canvas is
 * unavailable (e.g. jsdom under test), so it's inert rather than throwing.
 */
export default function ConwayBackdrop() {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const CELL = 26; // px per cell (CSS pixels)
    const DOT = 3.4; // dot radius
    // Canvas fills can't resolve var(), so read the tokens once.
    const css = getComputedStyle(canvas);
    const INK = css.getPropertyValue("--ink").trim(), ACCENT = css.getPropertyValue("--accent").trim();
    let cols = 0, rows = 0;
    // Annotated to the default buffer type so reassigning `stepLife`'s result
    // (also a plain Uint8Array) type-checks under strict lib.dom generics.
    let grid: Uint8Array = new Uint8Array(0);
    let born: Uint8Array = new Uint8Array(0);
    const reduce =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    // Toroidal wrap so gliders drift off one edge and back on the other.
    const idx = (x: number, y: number) => ((y + rows) % rows) * cols + ((x + cols) % cols);

    const seed = () => {
      grid = new Uint8Array(cols * rows);
      born = new Uint8Array(cols * rows);
      for (let i = 0; i < grid.length; i++) grid[i] = Math.random() < 0.24 ? 1 : 0;
    };

    const stepGrid = () => {
      const r = stepLife(grid, cols, rows);
      grid = r.next;
      born = r.born;
      // Re-seed if the board stagnates or dies out, so it never freezes empty.
      if (r.live < grid.length * 0.03) seed();
    };

    const draw = () => {
      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.restore();
      for (let y = 0; y < rows; y++) {
        for (let x = 0; x < cols; x++) {
          const i = idx(x, y);
          if (!grid[i]) continue;
          ctx.fillStyle = born[i] ? ACCENT : INK;
          ctx.beginPath();
          ctx.arc(x * CELL + CELL / 2, y * CELL + CELL / 2, DOT, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    };

    let raf = 0;
    const resize = () => {
      const w = window.innerWidth, h = window.innerHeight;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.max(1, Math.floor(w * dpr));
      canvas.height = Math.max(1, Math.floor(h * dpr));
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      cols = Math.ceil(w / CELL) + 1;
      rows = Math.ceil(h / CELL) + 1;
      seed();
      draw();
    };
    const onResize = () => {
      // Debounce so a drag-resize doesn't reseed on every frame.
      window.cancelAnimationFrame(raf);
      raf = window.requestAnimationFrame(resize);
    };

    resize();
    window.addEventListener("resize", onResize);
    const timer = reduce ? null : window.setInterval(() => { stepGrid(); draw(); }, 720);
    return () => {
      window.removeEventListener("resize", onResize);
      window.cancelAnimationFrame(raf);
      if (timer !== null) window.clearInterval(timer);
    };
  }, []);

  return <canvas ref={canvasRef} className="mc-life" aria-hidden="true" />;
}
