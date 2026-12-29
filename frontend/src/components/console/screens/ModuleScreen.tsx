"use client";

/** One Module: its settings, failures, memory, rejected proposals and chat. */

import React, { useMemo, useState } from "react";
import * as api from "@/lib/api";
import {
  adaptModuleDetail,
  failureOutcomeLabel,
  formatRelativeTime,
  toProposalId,
  type AdaptedModuleDetail,
  type FailureOutcome,
} from "@/lib/adapt";
import type { MemoryRow, ProposalRow } from "@/lib/types";
import { ConversePanel, type Converse } from "../converse";
import CostPanel from "../CostPanel";
import { useEventRouter } from "../event-routing";
import { screenKey as K, useScreenData, type ScreenSource } from "../screen-data";
import { useLiveEvents, useWrites } from "../session";
import { actionError, mark, MONO, ScreenMessage, type ActionError } from "../shared";
import { FocusInput, HoverButton, HoverSpan, Icon } from "../ui";
import * as D from "../viewmodel";
import ConfigEditor from "./ConfigEditor";
import type { Nav } from "../nav";

/** Chip color per recent-failure outcome (U-14 strip). Open/unresolved reads
 * as attention (amber), in-flight review as neutral, landed states as their
 * terminal color. */
const OUTCOME_COLORS: Record<FailureOutcome, string> = {
  open: "var(--warn)",
  pending: "var(--ink-faint)",
  approved: "var(--ink-faint)",
  applied: "var(--good)",
  rolled_back: "var(--ink-faint)",
  rejected: "var(--ink-faint)",
  conflict: "var(--bad)",
  failed: "var(--bad)",
  blocked: "var(--bad)",
};


export default function ModuleScreen({ moduleId, nav, converse }: { moduleId: number; nav: Nav; converse: Converse }) {
  const slot = useScreenData(useMemo<ScreenSource<AdaptedModuleDetail>>(() => ({
    key: K.module(moduleId),
    fetch: async () => adaptModuleDetail(await api.getModule(moduleId)),
  }), [moduleId]));
  const data = slot.state;
  useLiveEvents(useEventRouter({ module: slot.refresh }));
  const memory = useMemoryPanel(moduleId); // here, so it loads alongside the module
  const [cfgOpen, setCfgOpen] = useState(false);

  return (
    <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "20px" }}>
      {data.status === "loading" && <ScreenMessage tone="loading" title="Loading module…" />}
      {data.status === "error" && <ScreenMessage tone="error" title="Could not load this module" detail={data.error} onRetry={() => nav.again()} />}
      {data.status === "ready" && (() => {
        const { mod: curM, failures } = data.data;
        return (
          <>
      <div>
        <HoverButton onClick={() => nav.go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "inline-flex", alignItems: "center", gap: "8px", padding: "7px 12px 7px 10px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600 }}>
          <Icon paths={["M19 12H5", "M12 19l-7-7 7-7"]} size={15} width={2} />Back to fleet
        </HoverButton>
      </div>
      <div style={{ border: `1px solid ${curM.status === "red" ? "var(--bad)" : curM.status === "yellow" ? "var(--warn)" : "var(--rule)"}`, background: "var(--ground-raised)", padding: "20px 22px" }}>
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: "20px", flexWrap: "wrap" }}>
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
              <span style={{ fontFamily: MONO, fontSize: "var(--text-lg)", fontWeight: 500, color: "var(--ink)" }}>{curM.name}</span>
              <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", padding: "3px 9px", border: `1px solid ${D.zoneMeta(curM.status).c}`, color: "var(--ink)", ...mark(D.zoneMeta(curM.status).c) }} className="mc-mark">{D.statusLabel(curM.status)}</span>
            </div>
            <div style={{ display: "flex", gap: "18px", marginTop: "13px", flexWrap: "wrap" }}>
              <MetaCol label="Agent" value={curM.composer} />
              <MetaCol label="Engine" value={curM.workspace ? `windmill · ${curM.workspace}` : "windmill"} />
              <MetaCol label="Runnable" value={curM.runnable} />
            </div>
          </div>
          <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "8px" }}>
            <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
              <HoverButton onClick={() => setCfgOpen((open) => !open)} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "6px 12px", background: cfgOpen ? "var(--ground-sunken)" : "none", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Configure</HoverButton>
              <div style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: "6px 12px", border: "1px solid var(--rule)", background: "var(--ground-raised)" }}>Apply rail <span className="mc-mark" style={{ ...mark(D.zoneMeta(curM.applyZone).c), color: "var(--ink)", fontWeight: 600 }}>{D.zoneMeta(curM.applyZone).label}</span></div>
            </div>
            {curM.pending > 0 && curM.prop && (
              <HoverButton onClick={() => nav.openProposal(curM.prop!)} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "8px 14px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: "var(--ink)", color: "var(--ink-inverse)" }}>Review proposal ›</HoverButton>
            )}
          </div>
        </div>
      </div>

      {/* Per-agent LLM spend (U-24). */}
      <CostPanel moduleId={moduleId} />

              {cfgOpen && (
                <ConfigEditor moduleId={moduleId} detail={data.data} nav={nav} onClose={() => setCfgOpen(false)} onSaved={() => slot.refresh(K.module(moduleId))} />
              )}

      <div style={{ display: "grid", gridTemplateColumns: "minmax(0,1.5fr) minmax(0,1fr)", gap: "20px", alignItems: "start" }}>
        <div style={{ display: "flex", flexDirection: "column", gap: "20px" }}>
          {/* recent failures + outcomes strip (U-14) */}
          <div>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "12px" }}>Recent failures</div>
            <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", overflow: "hidden" }}>
              {failures.map((f) => {
                const km = D.KIND_META["failure"] || { c: "var(--bad)", path: "" };
                const oc = OUTCOME_COLORS[f.outcome] ?? "var(--ink-faint)";
                return (
                  <div key={f.eventId} style={{ display: "flex", gap: "13px", alignItems: "center", padding: "13px 16px", borderBottom: "1px solid var(--rule)" }}>
                    <div style={{ flex: "none", width: "18px", display: "flex", justifyContent: "center" }}><Icon paths={[km.path]} size={15} stroke={km.c} /></div>
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.45, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{f.summary}</div>
                      <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{f.t}</span>
                    </div>
                    <span style={{ fontFamily: MONO, flex: "none", fontSize: "var(--text-2xs)", fontWeight: 600, letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", padding: "3px 9px", border: `1px solid ${oc}`, color: "var(--ink)", ...mark(oc) }} className="mc-mark">{failureOutcomeLabel(f.outcome)}</span>
                    {f.proposalId && (
                      <HoverButton onClick={() => nav.openProposal(f.proposalId!)} hoverStyle={{ color: "var(--ink)" }} style={{ flex: "none", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: 0 }}>{f.proposalId} ›</HoverButton>
                    )}
                  </div>
                );
              })}
              {failures.length === 0 && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No recent failures — running clean.</div>}
            </div>
          </div>

          <MemoryPanel panel={memory} />
          <LedgerPanel moduleId={moduleId} nav={nav} onReopened={() => slot.refresh()} />
        </div>

        <ConversePanel converse={converse} agent={{ composer: curM.composer, name: curM.name }} />
      </div>
          </>
        );
      })()}
    </div>
  );
}

/** What this agent has learned. The query being shown is part of what is
 * fetched, so a search is the same fetch under another key. */
function useMemoryPanel(moduleId: number) {
  const [query, setQuery] = useState("");
  const [applied, setApplied] = useState("");
  const slot = useScreenData(useMemo<ScreenSource<MemoryRow[]>>(() => ({
    key: K.memory(moduleId, applied),
    fetch: () => api.getModuleMemory(moduleId, { ...(applied ? { query: applied } : {}), limit: 20 }),
  }), [moduleId, applied]));
  const search = () => {
    if (slot.state.status === "loading") return;
    setApplied(query.trim());
    slot.reload();
  };
  return { memory: slot.state, query, setQuery, search };
}

function MemoryPanel({ panel: { memory, query, setQuery, search } }: { panel: ReturnType<typeof useMemoryPanel> }) {
  return (
    <div>
      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "12px" }}>Agent memory</div>
      <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", overflow: "hidden" }}>
        <div style={{ display: "flex", gap: "9px", padding: "12px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
          <FocusInput value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") search(); }} placeholder="Search this module's memory…" aria-label="Search module memory" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "8px 12px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
          <HoverButton onClick={() => search()} disabled={memory.status === "loading"} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "8px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: memory.status === "loading" ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>Search</HoverButton>
        </div>
        {memory.status === "loading" && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading memory…</div>}
        {memory.status === "error" && (
          <div style={{ padding: "15px 16px", display: "flex", alignItems: "center", gap: "12px" }}>
            <span role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{memory.error}</span>
            <HoverSpan onClick={() => search()} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Retry</HoverSpan>
          </div>
        )}
        {memory.status === "ready" && memory.data.length === 0 && (
          <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{query.trim() ? "No memory matches this search." : "Nothing learned yet — memory builds as this agent diagnoses failures."}</div>
        )}
        {memory.status === "ready" && memory.data.map((m) => (
          <div key={m.id} style={{ display: "flex", gap: "13px", padding: "12px 16px", borderBottom: "1px solid var(--rule)" }}>
            <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", padding: "2px 8px", border: "1px solid var(--rule)", height: "fit-content" }}>{m.kind ?? "—"}</span>
            <div style={{ flex: 1, minWidth: 0, fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.45 }}>{m.content}</div>
            <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{m.score != null ? `sim ${m.score.toFixed(2)}` : formatRelativeTime(m.created_at)}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

/** Rejected proposals. Nothing an agent proposes is deleted, so any of these can
 * go back to pending. Fetched only while the list is open. */
function LedgerPanel({ moduleId, nav, onReopened }: { moduleId: number; nav: Nav; onReopened: () => void }) {
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<ActionError | null>(null);
  const { busy, run } = useWrites();
  const slot = useScreenData(useMemo<ScreenSource<ProposalRow[]> | null>(() => (!open ? null : {
    key: K.ledger(moduleId),
    fetch: () => api.listProposals(moduleId, { status: "rejected", limit: 20 }),
  }), [moduleId, open]));
  const ledger = slot.state;

  const reload = () => { setError(null); slot.reload(); };
  const toggle = () => { reload(); setOpen(!open); };
  const reopen = (id: number) => run(`reopen:${id}`, async () => {
    setError(null);
    try {
      await api.reopenProposal(id);
      reload();
      onReopened(); // the module's pending count moved too
    } catch (err) {
      setError(actionError(err, "Could not reopen the proposal"));
    }
  });

  return (
    <div>
      <div style={{ display: "flex", alignItems: "center", gap: "12px", marginBottom: "12px" }}>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>Proposal ledger</div>
        <HoverButton onClick={toggle} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "4px 10px", background: open ? "var(--ground-sunken)" : "none", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{open ? "Hide rejected" : "Show rejected"}</HoverButton>
      </div>
      {open && (
        <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", overflow: "hidden" }}>
          {ledger.status === "loading" && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading rejected proposals…</div>}
          {ledger.status === "error" && (
            <div style={{ padding: "15px 16px", display: "flex", alignItems: "center", gap: "12px" }}>
              <span role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{ledger.error}</span>
              <HoverSpan onClick={reload} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Retry</HoverSpan>
            </div>
          )}
          {ledger.status === "ready" && ledger.data.length === 0 && (
            <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No rejected proposals — nothing an agent proposes is ever destroyed; anything rejected would be listed here.</div>
          )}
          {ledger.status === "ready" && ledger.data.map((row) => {
            const pid = toProposalId(row.id);
            const reopening = busy(`reopen:${row.id}`);
            return (
              <div key={row.id} style={{ display: "flex", gap: "13px", alignItems: "center", padding: "12px 16px", borderBottom: "1px solid var(--rule)" }}>
                <HoverButton onClick={() => nav.openProposal(pid)} hoverStyle={{ color: "var(--ink)" }} style={{ flex: "none", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: 0 }}>{pid}</HoverButton>
                <div style={{ flex: 1, minWidth: 0, fontSize: "var(--text-base)", color: "var(--ink-muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{row.rationale || "No rationale recorded."}</div>
                <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{formatRelativeTime(row.created_at)}</span>
                <HoverButton onClick={() => void reopen(row.id)} disabled={reopening} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ flex: "none", padding: "5px 11px", background: "none", border: "1px solid var(--rule-strong)", cursor: reopening ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{reopening ? "Reopening…" : "Reopen"}</HoverButton>
              </div>
            );
          })}
          {error && (
            <div role="alert" style={{ padding: "12px 16px", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>
              {error.text}{" "}
              {error.auth && (
                <HoverSpan onClick={nav.openSettings} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", color: "var(--ink-muted)" }}>Open settings</HoverSpan>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function MetaCol({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>{label}</div>
      <div style={{ fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)", marginTop: "4px" }}>{value}</div>
    </div>
  );
}
