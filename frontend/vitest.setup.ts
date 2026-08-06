import "@testing-library/jest-dom/vitest";
import { beforeEach } from "vitest";

// jsdom ships no `window.matchMedia`. Provide one that reports reduced-motion,
// so motion-gated UI (the converse typewriter reveal) renders instantly and
// content assertions stay deterministic. A test that wants to exercise the
// animation overrides `window.matchMedia` to report motion allowed.
// jsdom has no 2D canvas context; return null so the Conway backdrop bails
// cleanly (its `if (!ctx) return`) instead of emitting a "Not implemented" error
// under every suite that mounts the console.
if (typeof HTMLCanvasElement !== "undefined") {
  HTMLCanvasElement.prototype.getContext = (() => null) as unknown as typeof HTMLCanvasElement.prototype.getContext;
}

if (typeof window !== "undefined" && typeof window.matchMedia !== "function") {
  window.matchMedia = ((query: string) => ({
    matches: query.includes("prefers-reduced-motion"),
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
}

// The first-run cockpit tour auto-opens when `maestro.tourSeen` is absent.
// Mark it seen by default so existing suites render the console without the
// tour overlay; the tour's own suite clears this to exercise auto-open.
beforeEach(() => {
  window.localStorage.setItem("maestro.tourSeen", "1");
});
