"use client";

/**
 * Maestro operator console — a faithful React port of the Claude Design source
 * "Maestro Console.dc.html" (project 1a7e403b). Four screens (fleet / module /
 * proposal / dlq), a settings drawer, a full-screen converse, the green/yellow/
 * red governance state machine, a syntax-highlighted diff, and keyboard nav
 * (Esc to dismiss, g→f fleet, g→d dlq).
 *
 * The console is inline-styled (not Tailwind). Every colour, face and size is
 * a token from ./console.css, which holds the "Connor Robinson" design system
 * values: light ground, hairlines, square corners, no shadows. Crimson means
 * negative, failed or destructive, and nothing else. Data is fetched live from the Maestro host (@/lib/api) and
 * mapped onto the design's view-model shapes via @/lib/adapt; ./viewmodel
 * supplies those shapes plus the pure presentational helpers (zoneMeta,
 * buildDiff, KIND_META, ...).
 *
 * This file is the frame: which screen is showing, the masthead, and the few
 * things that outlive a screen. Each screen in ./screens owns its own state and
 * starts fresh when it is opened. ./screen-data fetches for them and drops a
 * response that lands late, ./event-routing says what a live event asks them to
 * refresh, and ./session holds the socket and the writes still in flight.
 */

import "./console.css";
import React, { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { fromModuleId, fromProposalId } from "@/lib/adapt";
import type { ConnectionState } from "@/lib/useMaestroEvents";
import ConwayBackdrop from "./Backdrop";
import { ConverseFullScreen, useConverse } from "./converse";
import type { Nav, Screen } from "./nav";
import ArchivedScreen from "./screens/ArchivedScreen";
import CostScreen from "./screens/CostScreen";
import DlqScreen from "./screens/DlqScreen";
import FleetScreen, { FIRST_FLEET_VIEW } from "./screens/FleetScreen";
import ModuleScreen from "./screens/ModuleScreen";
import OnboardScreen from "./screens/OnboardScreen";
import ProposalScreen from "./screens/ProposalScreen";
import SettingsDrawer from "./screens/SettingsDrawer";
import { SessionProvider } from "./session";
import { DISPLAY, MONO } from "./shared";
import { COCKPIT_TOUR, Tour } from "./Tour";
import { HoverButton, Icon } from "./ui";

/** Console-facing connection-state label — collapses the hook's raw
 * "connecting"/"open"/"closed" into the three states the masthead indicator
 * shows. "offline" is reserved for "never successfully connected yet" (the
 * very first connect attempt, or a hard `enabled=false`); once we've been
 * live at least once, subsequent "connecting"/"closed" ticks read as
 * "reconnecting" rather than flapping back to "offline". */
type WsIndicator = "live" | "reconnecting" | "offline";


/** Where the operator is. `visit` goes up on every move, so opening a screen
 * again, even the one already showing, starts it over. */
interface Place { screen: Screen; id: number | null; visit: number }

const TOUR_SEEN_KEY = "maestro.tourSeen";
const never = () => () => {};

export default function MaestroConsole() {
  const [place, setPlace] = useState<Place>({ screen: "fleet", id: null, visit: 0 });
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [fleetView, setFleetView] = useState(FIRST_FLEET_VIEW);
  const converse = useConverse(place.screen === "module" ? place.id : null, place.visit);
  const { expanded, collapse } = converse;

  const nav = useMemo<Nav>(() => {
    const to = (screen: Screen, id: number | null = null) => {
      collapse();
      setPlace((at) => ({ screen, id, visit: at.visit + 1 }));
    };
    return {
      go: to,
      openModule: (id) => to("module", fromModuleId(id)),
      openProposal: (id) => to("proposal", fromProposalId(id)),
      openOnboard: () => to("onboard"),
      openArchived: () => { setSettingsOpen(false); to("archived"); },
      openSettings: () => setSettingsOpen(true),
      again: () => setPlace((at) => ({ ...at, visit: at.visit + 1 })),
    };
  }, [collapse]);

  // First-run tour. It opens by itself once, then from the masthead "?". The
  // server cannot know whether it was seen, so it renders without it.
  const unseen = useSyncExternalStore(never, () => !window.localStorage.getItem(TOUR_SEEN_KEY), () => false);
  const [tour, setTour] = useState<"auto" | "open" | "closed">("auto");
  const tourOpen = tour === "open" || (tour === "auto" && unseen);
  const setTourOpen = (open: boolean) => setTour(open ? "open" : "closed");
  const closeTour = () => {
    setTourOpen(false);
    window.localStorage.setItem(TOUR_SEEN_KEY, "1");
  };

  // ---- live delta stream (WS) ----
  const [wsIndicator, setWsIndicator] = useState<WsIndicator>("offline");
  // True once the socket has opened at least once — flips "connecting"/
  // "closed" ticks from "offline" (initial) to "reconnecting" (transient
  // drop) after that point.
  const everConnectedRef = useRef(false);
  const handleWsState = useCallback((state: ConnectionState) => {
    if (state === "open") {
      everConnectedRef.current = true;
      setWsIndicator("live");
    } else {
      setWsIndicator(everConnectedRef.current ? "reconnecting" : "offline");
    }
  }, []);

  // ---- keyboard nav ----
  useEffect(() => {
    let g = false;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { setSettingsOpen(false); collapse(); }
      // g→f / g→d shortcuts must not fire while the operator is TYPING —
      // a "gf"/"gd" bigram in any free-text field (workspace, composer,
      // chat, token…) would otherwise navigate away and discard their input.
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) { g = false; return; }
      if (e.key === "g") g = true;
      else if (g && e.key === "f") { nav.go("fleet"); g = false; }
      else if (g && e.key === "d") { nav.go("dlq"); g = false; }
      else g = false;
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [nav, collapse]);

  return (
    <SessionProvider onState={handleWsState}>
    <div className="mc-root" style={{ minHeight: "100vh", background: "var(--ground)", color: "var(--ink)", fontFamily: "var(--font-editorial)", lineHeight: 1.4, fontSize: "var(--text-base)", WebkitFontSmoothing: "antialiased" }}>

      {/* Ambient backdrop (decorative) — a faint Conway's Game of Life behind
          all content. */}
      <ConwayBackdrop />

      {/* MASTHEAD */}
      <header style={{ position: "sticky", top: 0, zIndex: 20, display: "flex", alignItems: "center", gap: "20px", padding: "13px 28px", background: "var(--ground-sunken)", borderBottom: "1px solid var(--rule-strong)" }}>
        <button onClick={() => nav.go("fleet")} style={{ display: "flex", alignItems: "center", gap: "11px", background: "none", border: "none", padding: 0, cursor: "pointer", font: "inherit", fontFamily: MONO }}>
          <div style={{ textAlign: "left" }}>
            <div style={{ ...DISPLAY, fontSize: "var(--text-lg)", color: "var(--ink)", lineHeight: 1 }}>MAESTRO</div>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-console)", color: "var(--ink-muted)", lineHeight: 1.3, marginTop: "4px" }}>OPERATOR CONSOLE</div>
          </div>
        </button>
        <div style={{ flex: 1 }} />
        <ConnectionIndicator state={wsIndicator} />
        <HoverButton onClick={() => setTourOpen(true)} aria-label="Take the tour" title="Take the tour" hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, color: "var(--ink-muted)", flex: "none", cursor: "pointer", padding: 0 }}>?</HoverButton>
        <HoverButton data-tour="settings" onClick={nav.openSettings} aria-label="Settings" hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", flex: "none", cursor: "pointer", padding: 0 }}><Icon size={15} paths={["M4 21v-7", "M4 10V3", "M12 21v-9", "M12 8V3", "M20 21v-5", "M20 12V3", "M1 14h6", "M9 8h6", "M17 16h6"]} /></HoverButton>
      </header>
      {tourOpen && <Tour steps={COCKPIT_TOUR} onClose={closeTour} />}
      {settingsOpen && <SettingsDrawer nav={nav} onClose={() => setSettingsOpen(false)} />}
      {expanded && <ConverseFullScreen converse={converse} agent={expanded} />}

      <main style={{ position: "relative", zIndex: 1 }}>
        <div key={place.visit} style={{ padding: "28px" }}>
          {place.screen === "fleet" && <FleetScreen nav={nav} view={fleetView} setView={setFleetView} />}
          {place.screen === "onboard" && <OnboardScreen nav={nav} />}
          {place.screen === "proposal" && place.id !== null && <ProposalScreen proposalId={place.id} nav={nav} />}
          {place.screen === "module" && place.id !== null && <ModuleScreen moduleId={place.id} nav={nav} converse={converse} />}
          {place.screen === "dlq" && <DlqScreen />}
          {place.screen === "archived" && <ArchivedScreen nav={nav} />}
          {place.screen === "cost" && <CostScreen nav={nav} />}
        </div>
      </main>
    </div>
    </SessionProvider>
  );
}

// Masthead connection-state marker for the live delta stream. Quiet when
// healthy: connected renders NOTHING — an indicator's value is warning you
// when the stream drops, not announcing that it hasn't. Only the degraded
// states surface, as a subtle dot + word.
const WS_INDICATOR_META: Record<"reconnecting" | "offline", { label: string; color: string }> = {
  reconnecting: { label: "Reconnecting", color: "var(--warn)" },
  offline: { label: "Offline", color: "var(--ink-faint)" },
};
function ConnectionIndicator({ state }: { state: "live" | "reconnecting" | "offline" }) {
  if (state === "live") return null;
  const meta = WS_INDICATOR_META[state];
  return (
    <div role="status" aria-label={`Connection: ${meta.label}`} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "0 6px", fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", flex: "none" }}>
      <span style={{ width: "6px", height: "6px", background: meta.color, flex: "none" }} />
      {meta.label}
    </div>
  );
}
