"use client";

/**
 * CostPanel — per-agent / fleet LLM spend (U-24).
 *
 * Fetches GET /costs (per-Module spend summed from event payloads server-side)
 * and renders one of:
 *   • fleet summary (no `moduleId`, no `detailed`): the executive fleet-total
 *     headline + an optional "View full breakdown" drill-in — shown in the
 *     fleet view. The ranked per-Module table is intentionally NOT inline here;
 *     it lives on the dedicated cost page.
 *   • fleet detail (`detailed`): the executive headline + the ranked per-Module
 *     breakdown table — shown on the dedicated cost page.
 *   • module mode (`moduleId` set): just that Module's spend — shown in the
 *     module detail view.
 *
 * Data-fetch follows the console pattern (call `@/lib/api`, hold a Load<> union,
 * refetch when a prop changes). Styling mirrors the console's dark tokens.
 */

import React, { useEffect, useState } from "react";
import { getCosts } from "@/lib/api";
import type { CostModuleRow, CostSummary } from "@/lib/types";

const MONO = "'JetBrains Mono', monospace";

type Load<T> =
  | { status: "loading" }
  | { status: "error"; error: string }
  | { status: "ready"; data: T };

/** LLM spend is usually tiny (cents), so keep 4 decimals under $1, 2 above. */
function usd(n: number): string {
  if (n === 0) return "$0.00";
  if (n < 1) return `$${n.toFixed(4)}`;
  return `$${n.toFixed(2)}`;
}

function tokens(n: number): string {
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
      <div style={{ fontSize: "9px", fontWeight: 500, letterSpacing: "0.18em", textTransform: "uppercase", color: "#58585E" }}>{label}</div>
      <div style={{ fontFamily: MONO, fontSize: "17px", color: "#EFEFEF" }}>{value}</div>
    </div>
  );
}

export default function CostPanel({
  moduleId,
  detailed,
  onViewBreakdown,
}: {
  moduleId?: number;
  /** Fleet mode only: render the full ranked per-Module table (the cost page). */
  detailed?: boolean;
  /** Fleet summary only: show a "View full breakdown" drill-in that calls this. */
  onViewBreakdown?: () => void;
}) {
  const [state, setState] = useState<Load<CostSummary>>({ status: "loading" });

  // Mirrors the console's fetch-effect pattern: state is only ever set inside
  // the async callbacks (never synchronously in the effect body), so the
  // initial "loading" render carries through until the fetch resolves.
  useEffect(() => {
    let live = true;
    getCosts()
      .then((data) => { if (live) setState({ status: "ready", data }); })
      .catch((e) => { if (live) setState({ status: "error", error: e?.message ?? "failed to load costs" }); });
    return () => { live = false; };
  }, [moduleId]);

  const wrap: React.CSSProperties = {
    border: "1px solid #2A2A30",
    background: "#1C1C22",
    padding: "16px 18px",
    boxShadow: "inset 0 1px 0 rgba(255,255,255,0.04)",
    display: "flex",
    flexDirection: "column",
    gap: "14px",
  };

  const heading = (
    <div style={{ fontSize: "9px", fontWeight: 500, letterSpacing: "0.22em", textTransform: "uppercase", color: "#58585E" }}>
      {moduleId != null ? "Agent spend" : "Fleet LLM spend"}
    </div>
  );

  if (state.status === "loading") {
    return <div style={wrap} aria-busy="true">{heading}<div style={{ fontSize: "12px", color: "#8A8A92" }}>Loading cost…</div></div>;
  }
  if (state.status === "error") {
    return <div style={wrap}>{heading}<div role="alert" style={{ fontSize: "12px", color: "#E14250" }}>Could not load cost: {state.error}</div></div>;
  }

  const { modules, total } = state.data;

  // ---- module mode: one agent's spend ------------------------------------- //
  if (moduleId != null) {
    const row: CostModuleRow | undefined = modules.find((m) => m.module_id === moduleId);
    const calls = row?.calls ?? 0;
    const cost = row?.cost_usd ?? 0;
    const inTok = row?.input_tokens ?? 0;
    const outTok = row?.output_tokens ?? 0;
    return (
      <div style={wrap}>
        {heading}
        <div style={{ display: "flex", gap: "28px", flexWrap: "wrap" }}>
          <Stat label="Spend" value={usd(cost)} />
          <Stat label="LLM calls" value={String(calls)} />
          <Stat label="Tokens in" value={tokens(inTok)} />
          <Stat label="Tokens out" value={tokens(outTok)} />
        </div>
      </div>
    );
  }

  // ---- fleet mode ---------------------------------------------------------- //
  const execRow = (
    <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: "16px", flexWrap: "wrap" }}>
      {heading}
      <div style={{ display: "flex", gap: "28px", flexWrap: "wrap" }}>
        <Stat label="Fleet total" value={usd(total.cost_usd)} />
        <Stat label="LLM calls" value={String(total.calls)} />
        <Stat label="Tokens in" value={tokens(total.input_tokens)} />
        <Stat label="Tokens out" value={tokens(total.output_tokens)} />
      </div>
    </div>
  );

  // Fleet SUMMARY (default, inline on the board): executive stats only, plus an
  // optional drill-in to the dedicated cost page. No per-Module table here.
  if (!detailed) {
    return (
      <div style={wrap}>
        {execRow}
        {onViewBreakdown && modules.length > 0 && (
          <button
            type="button"
            onClick={onViewBreakdown}
            style={{ alignSelf: "flex-start", display: "inline-flex", alignItems: "center", gap: "7px", padding: 0, background: "none", border: "none", cursor: "pointer", font: "inherit", fontSize: "12px", fontWeight: 600, color: "#E14250" }}
          >
            View full breakdown
            <svg width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M5 12h14" /><path d="M12 5l7 7-7 7" />
            </svg>
          </button>
        )}
      </div>
    );
  }

  // Fleet DETAIL (the cost page): executive stats + the ranked per-Module table.
  const ranked = [...modules].sort((a, b) => b.cost_usd - a.cost_usd);
  return (
    <div style={wrap}>
      {execRow}
      {ranked.length === 0 ? (
        <div style={{ fontSize: "12px", color: "#8A8A92" }}>No modules registered yet.</div>
      ) : (
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "12px" }}>
          <thead>
            <tr style={{ textAlign: "left", color: "#58585E" }}>
              <th style={{ padding: "6px 8px", fontWeight: 500 }}>Module</th>
              <th style={{ padding: "6px 8px", fontWeight: 500 }}>Agent</th>
              <th style={{ padding: "6px 8px", fontWeight: 500, textAlign: "right" }}>Calls</th>
              <th style={{ padding: "6px 8px", fontWeight: 500, textAlign: "right" }}>Tokens</th>
              <th style={{ padding: "6px 8px", fontWeight: 500, textAlign: "right" }}>Spend</th>
            </tr>
          </thead>
          <tbody>
            {ranked.map((m) => (
              <tr key={m.module_id} style={{ borderTop: "1px solid #24242B" }}>
                <td style={{ padding: "7px 8px", fontFamily: MONO, color: "#EFEFEF" }}>{m.name ?? `#${m.module_id}`}</td>
                <td style={{ padding: "7px 8px", color: "#8A8A92" }}>{m.composer_name ?? "—"}</td>
                <td style={{ padding: "7px 8px", textAlign: "right", fontFamily: MONO, color: "#B4B4BC" }}>{m.calls}</td>
                <td style={{ padding: "7px 8px", textAlign: "right", fontFamily: MONO, color: "#B4B4BC" }}>{tokens(m.input_tokens + m.output_tokens)}</td>
                <td style={{ padding: "7px 8px", textAlign: "right", fontFamily: MONO, color: m.cost_usd > 0 ? "#EFEFEF" : "#58585E" }}>{usd(m.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
