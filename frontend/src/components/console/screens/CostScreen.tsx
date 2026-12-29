"use client";

/** What the fleet's agents have spent on model calls. */

import React from "react";
import CostPanel from "../CostPanel";
import { DISPLAY } from "../shared";
import { HoverButton, Icon } from "../ui";
import type { Nav } from "../nav";

export default function CostScreen({ nav }: { nav: Nav }) {
  return (
    <div style={{ maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
      <div style={{ display: "flex", alignItems: "flex-start", gap: "14px" }}>
        <HoverButton onClick={() => nav.go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", justifyContent: "center", width: "38px", height: "38px", flex: "none", marginTop: "2px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
          <Icon paths={["M19 12H5", "M12 19l-7-7 7-7"]} size={17} width={2} />
        </HoverButton>
        <div style={{ flex: 1 }}>
          <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Fleet LLM spend</div>
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Per-agent breakdown, ranked by spend. Archived Modules are excluded. Summed from each verb&apos;s recorded LLM cost.</div>
        </div>
      </div>
      <CostPanel detailed />
    </div>
  );
}
