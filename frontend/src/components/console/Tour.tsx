/**
 * A lightweight, dependency-free guided tour (coach-marks) for the cockpit.
 *
 * Each step optionally targets a DOM element by its `data-tour="<anchor>"`
 * attribute; the tour dims the rest of the page and spotlights that element
 * (via a big box-shadow "hole"), then shows a copy card next to it. Steps with
 * no anchor — or whose anchor isn't on screen — render a centered card. No
 * portal / no external lib: one fixed overlay driven by getBoundingClientRect,
 * recomputed on step change, resize, and scroll.
 */

import React, { useLayoutEffect, useState } from "react";

export interface TourStep {
  /** `data-tour` value of the element to spotlight; omit for a centered step. */
  anchor?: string;
  title: string;
  body: string;
}

interface Rect { top: number; left: number; width: number; height: number }

const PAD = 6; // spotlight padding around the target

export function Tour({ steps, onClose }: { steps: TourStep[]; onClose: () => void }) {
  const [i, setI] = useState(0);
  const [rect, setRect] = useState<Rect | null>(null);
  const step = steps[i];
  const anchor = step?.anchor;

  useLayoutEffect(() => {
    const measure = () => {
      if (!anchor) { setRect(null); return; }
      const el = document.querySelector(`[data-tour="${anchor}"]`);
      if (!el) { setRect(null); return; }
      const r = el.getBoundingClientRect();
      // jsdom / detached elements report a zero box — fall back to centered.
      if (r.width === 0 && r.height === 0) { setRect(null); return; }
      setRect({ top: r.top, left: r.left, width: r.width, height: r.height });
    };
    // Defer the first measurement out of the effect body (a raf tick) so it's
    // not a synchronous setState-in-effect; listeners keep it fresh after.
    const raf = requestAnimationFrame(measure);
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [anchor]);

  // Escape skips the tour (coach-mark convention).
  useLayoutEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  if (!step) return null;
  const last = i === steps.length - 1;
  const next = () => (last ? onClose() : setI((n) => n + 1));
  const back = () => setI((n) => Math.max(0, n - 1));

  // Card placement: below the target if there's room, else above; centered when
  // there's no anchored rect.
  const card: React.CSSProperties = rect
    ? (rect.top + rect.height + 12 + 190 < window.innerHeight
        ? { top: rect.top + rect.height + 14, left: Math.max(16, Math.min(rect.left, window.innerWidth - 340)) }
        : { top: Math.max(16, rect.top - 14 - 176), left: Math.max(16, Math.min(rect.left, window.innerWidth - 340)) })
    : { top: "50%", left: "50%", transform: "translate(-50%, -50%)" };

  return (
    <div role="dialog" aria-label="Cockpit tour" style={{ position: "fixed", inset: 0, zIndex: 80 }}>
      {rect ? (
        // Spotlight: a transparent ring whose huge spread shadow dims everything else.
        <div
          style={{
            position: "fixed", top: rect.top - PAD, left: rect.left - PAD, width: rect.width + PAD * 2, height: rect.height + PAD * 2, boxShadow: "0 0 0 9999px var(--scrim)", border: "1px solid var(--ink)", pointerEvents: "none" }}
        />
      ) : (
        <div onClick={onClose} style={{ position: "fixed", inset: 0, background: "var(--scrim)" }} />
      )}

      <div
        style={{
          position: "fixed", width: "320px", maxWidth: "92vw", background: "var(--ground-raised)", border: "1px solid var(--rule)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "10px", ...card }}
      >
        <div style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>{step.title}</div>
        <div style={{ fontSize: "var(--text-sm)", lineHeight: 1.4, color: "var(--ink-muted)" }}>{step.body}</div>
        <div style={{ display: "flex", alignItems: "center", gap: "10px", marginTop: "4px" }}>
          <span style={{ fontFamily: "var(--font-console)", fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{`${i + 1} / ${steps.length}`}</span>
          <div style={{ flex: 1 }} />
          {!last && (
            <button onClick={onClose} style={{ background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: "var(--font-console)", fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Skip</button>
          )}
          {i > 0 && (
            <button onClick={back} style={{ padding: "7px 12px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: "var(--font-console)", fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Back</button>
          )}
          <button onClick={next} style={{ padding: "7px 14px", background: "var(--ink)", border: "none", cursor: "pointer", font: "inherit", fontFamily: "var(--font-console)", fontSize: "var(--text-xs)", fontWeight: 600, color: "var(--ink-inverse)" }}>{last ? "Done" : "Next"}</button>
        </div>
      </div>
    </div>
  );
}

/** The cockpit's tour script. Anchors match `data-tour` attributes in MaestroConsole. */
export const COCKPIT_TOUR: TourStep[] = [
  {
    title: "Welcome to Maestro",
    body: "Every workflow you onboard gets its own operator agent that watches it, diagnoses failures, and proposes fixes. Here's the quick tour — 5 steps.",
  },
  {
    anchor: "board",
    title: "Your fleet",
    body: "Modules are grouped by health — red needs attention, yellow is awaiting your approval, green is running clean. Click any module to open it.",
  },
  {
    anchor: "filters",
    title: "Filter the fleet",
    body: "Slice by engine, workspace, rail, or status. The dimensions compose, so you can zero in on exactly what you're looking for.",
  },
  {
    anchor: "onboard",
    title: "Onboard scripts",
    body: "Point Maestro at a runnable to create a module. Select several at once to bulk-onboard them — each gets an auto-assigned agent.",
  },
  {
    anchor: "settings",
    title: "Settings",
    body: "Your operator token, the global context every agent sees, and archived modules all live here. Open a module to converse with its agent and approve fixes.",
  },
];
