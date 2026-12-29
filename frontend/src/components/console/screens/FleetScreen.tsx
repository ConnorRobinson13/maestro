"use client";

/** The board: every Module, grouped by what needs attention. */

import React from "react";
import * as api from "@/lib/api";
import { adaptModuleSummary } from "@/lib/adapt";
import type { Zone as WireZone } from "@/lib/types";
import CostPanel from "../CostPanel";
import { useEventRouter } from "../event-routing";
import { screenKey as K, useScreenData, type ScreenSource } from "../screen-data";
import { useLiveEvents } from "../session";
import { DISPLAY, mark, MONO, ScreenMessage } from "../shared";
import { HoverButton, HoverSpan, Icon } from "../ui";
import * as D from "../viewmodel";
import type { Nav } from "../nav";

/** How the operator has the board arranged. The console keeps it, so it is still
 * there on the way back from a Module. A null dimension is off. Workspace uses
 * "" for the host default. */
export interface FleetView {
  openGroups: Record<string, boolean>;
  filter: { engine: string | null; workspace: string | null; zone: WireZone | null; status: D.Zone | null };
}
const NO_FILTER: FleetView["filter"] = { engine: null, workspace: null, zone: null, status: null };
export const FIRST_FLEET_VIEW: FleetView = {
  openGroups: { red: true, yellow: true, green: false, offline: false },
  filter: NO_FILTER,
};

const GROUPS = [
  { key: "red", label: "Needs attention", z: "red" as D.Zone, sub: "Repeated failures or blocked changes" },
  { key: "yellow", label: "Awaiting approval", z: "yellow" as D.Zone, sub: "Proposals waiting on your decision" },
  { key: "green", label: "Healthy", z: "green" as D.Zone, sub: "Running clean within rails" },
  { key: "offline", label: "Offline", z: "offline" as D.Zone, sub: "No operator agent loaded" },
];

const SOURCE: ScreenSource<D.Mod[]> = {
  key: K.fleet,
  fetch: async () => (await api.listModules()).map(adaptModuleSummary),
};

export default function FleetScreen({ nav, view, setView }: { nav: Nav; view: FleetView; setView: (view: FleetView) => void }) {
  const slot = useScreenData(SOURCE);
  const fleet = slot.state;
  useLiveEvents(useEventRouter({ fleet: slot.refresh }));

  const { openGroups } = view;
  const setOpenGroups = (next: FleetView["openGroups"]) => setView({ ...view, openGroups: next });
  const setFilter = (next: FleetView["filter"]) => setView({ ...view, filter: next });
  const allGroupsOpen = GROUPS.every((d) => openGroups[d.key]);

  return (
    <div data-tour="board" style={{ position: "relative", maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "22px" }}>
      <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: "24px" }}>
        <div>
          <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>What needs your attention</div>
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "7px" }}>Every workflow runs under a 1:1 operator agent. Red and amber rise to the top.</div>
        </div>
        <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "10px" }}>
          <div style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{fleet.status === "ready" ? `${fleet.data.length} modules · 1 operator each` : ""}</div>
          <div style={{ display: "flex", gap: "8px" }}>
            {fleet.status === "ready" && (
              <HoverButton data-tour="onboard" onClick={nav.openOnboard} hoverStyle={{ background: "var(--ink-muted)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "6px 11px", background: "var(--ink)", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: "var(--ink-inverse)" }}>
                <Icon paths={["M12 5v14", "M5 12h14"]} size={13} width={2} stroke="var(--ink-inverse)" />
                New module
              </HoverButton>
            )}
            {fleet.status === "ready" && fleet.data.length > 0 && (
              <HoverButton onClick={() => { const open = !allGroupsOpen; setOpenGroups({ red: open, yellow: open, green: open, offline: open }); }} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "6px 11px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>
                <span style={{ transform: allGroupsOpen ? "rotate(180deg)" : "rotate(0deg)", transition: "transform 160ms ease", display: "inline-flex" }}><Icon paths={["m6 9 6 6 6-6"]} size={13} width={2} /></span>
                {allGroupsOpen ? "Collapse all" : "Expand all"}
              </HoverButton>
            )}
          </div>
        </div>
      </div>

      {/* Fleet LLM spend — executive total inline; the per-agent
          breakdown lives on its own cost page (drill-in below). */}
      {fleet.status === "ready" && fleet.data.length > 0 && <CostPanel onViewBreakdown={() => nav.go("cost")} />}

      {fleet.status === "loading" && <ScreenMessage tone="loading" title="Loading modules…" />}
      {fleet.status === "error" && <ScreenMessage tone="error" title="Could not reach the Maestro host" detail={fleet.error} onRetry={slot.reload} />}
      {fleet.status === "ready" && fleet.data.length === 0 && (
        <ScreenMessage
          tone="empty"
          title="No modules registered yet"
          detail="Pick a workspace and a runnable to bring your first Module under an operator agent."
          action={
            <HoverButton onClick={nav.openOnboard} hoverStyle={{ background: "var(--ink-muted)" }} style={{ marginTop: "16px", padding: "9px 16px", border: "none", background: "var(--ink)", color: "var(--ink-inverse)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
              Onboard a module
            </HoverButton>
          }
        />
      )}

      {fleet.status === "ready" && fleet.data.length > 0 && (() => {
        // U-16 general filter: dimensions compose with AND; each chip
        // toggles its dimension between "everything" and one value.
        const all = fleet.data;
        const ff = view.filter;
        const filtered = all.filter((m) =>
          (ff.engine === null || m.engine === ff.engine) &&
          (ff.workspace === null || (m.workspace ?? "") === ff.workspace) &&
          (ff.zone === null || m.applyZone === ff.zone) &&
          (ff.status === null || m.status === ff.status));
        const engines = Array.from(new Set(all.map((m) => m.engine).filter(Boolean))).sort();
        const workspaces = Array.from(new Set(all.map((m) => m.workspace ?? ""))).sort();
        const anyFilter = ff.engine !== null || ff.workspace !== null || ff.zone !== null || ff.status !== null;
        return (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px", marginTop: "2px" }}>
          {/* filter bar — one labeled dropdown per dimension (AND-composed) */}
          <div data-tour="filters" style={{ display: "flex", alignItems: "center", gap: "12px", flexWrap: "wrap", padding: "10px 12px", border: "1px solid var(--rule)", background: "var(--ground-raised)" }}>
            <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginRight: "2px" }}>Filter</span>
            <FilterSelect label="Engine" value={ff.engine} options={engines.map((e) => ({ value: e as string, label: e as string }))} onChange={(v) => setFilter({ ...ff, engine: v })} />
            <FilterSelect label="Workspace" value={ff.workspace} options={workspaces.map((w) => ({ value: w, label: w === "" ? "default workspace" : w }))} onChange={(v) => setFilter({ ...ff, workspace: v })} />
            <FilterSelect label="Rail" value={ff.zone} options={(["green", "yellow", "red"] as const).map((z) => ({ value: z, label: z }))} onChange={(v) => setFilter({ ...ff, zone: v as WireZone | null })} />
            <FilterSelect label="Status" value={ff.status} options={(["red", "yellow", "green", "offline"] as const).map((st) => ({ value: st, label: st === "offline" ? "offline" : D.statusLabel(st).toLowerCase() }))} onChange={(v) => setFilter({ ...ff, status: v as D.Zone | null })} />
            <div style={{ flex: 1 }} />
            {anyFilter && (
              <>
                <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{filtered.length} of {all.length}</span>
                <HoverSpan onClick={() => setFilter(NO_FILTER)} hoverStyle={{ color: "var(--ink)" }} style={{ fontFamily: MONO, textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>Clear</HoverSpan>
              </>
            )}
          </div>
          {GROUPS.map((d) => {
            const mods = filtered.filter((m) => m.status === d.key);
            const open = !!openGroups[d.key];
            const zc = D.zoneMeta(d.z).c;
            const border = d.key === "red" && mods.length ? "var(--bad)" : "var(--rule)";
            return (
              <div key={d.key} style={{ border: `1px solid ${border}`, background: "var(--ground-raised)" }}>
                <HoverButton onClick={() => setOpenGroups({ ...openGroups, [d.key]: !openGroups[d.key] })} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "18px", width: "100%", padding: "16px 20px", background: "none", border: "none", cursor: "pointer", font: "inherit", textAlign: "left" }}>
                  <span style={{ fontFamily: MONO, fontWeight: 600, letterSpacing: "var(--tracking-display)", fontSize: "var(--text-2xl)", color: !mods.length ? "var(--ink-faint)" : d.key === "red" ? "var(--bad)" : "var(--ink)", lineHeight: 1, minWidth: "40px" }}>{mods.length}</span>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)", ...mark(mods.length ? zc : "var(--rule-strong)") }} className="mc-mark">{d.label}</div>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "2px" }}>{d.sub}</div>
                  </div>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{open ? "Hide" : mods.length ? "Show" : ""}</span>
                  <span style={{ flex: "none", transform: open ? "rotate(180deg)" : "rotate(0deg)", transition: "transform 160ms ease", display: "inline-flex" }}><Icon paths={["m6 9 6 6 6-6"]} size={18} stroke="var(--ink-muted)" width={2} /></span>
                </HoverButton>
                {open && (
                  <div style={{ borderTop: "1px solid var(--rule)" }}>
                    {mods.map((m) => {
                      const zm = D.zoneMeta(m.applyZone);
                      const offline = m.status === "offline";
                      return (
                        <HoverButton key={m.id} onClick={() => nav.openModule(m.id)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "14px", width: "100%", padding: "14px 20px", background: "none", border: "none", borderBottom: "1px solid var(--rule)", cursor: "pointer", font: "inherit", textAlign: "left" }}>
                          <div style={{ flex: 1, minWidth: 0, opacity: offline ? 0.62 : 1 }}>
                            <div style={{ display: "flex", alignItems: "baseline", gap: "11px" }}>
                              <span style={{ fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 500, color: "var(--ink)" }}>{m.name}</span>
                              <span title={`Operator agent — converse with ${m.composer}`} style={{ display: "inline-flex", alignItems: "center", gap: "4px", fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)" }}><Icon paths={["M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"]} size={10} stroke="var(--ink-muted)" />{m.composer}</span>
                              {offline && <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", padding: "1px 7px", border: "1px dashed var(--ink-muted)" }}>agent offline</span>}
                            </div>
                            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "3px", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{`${m.engine || "windmill"}${m.workspace ? ` · ${m.workspace}` : ""} · ${m.runnable}`}</div>
                          </div>
                          <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", padding: "3px 9px", border: "1px solid var(--rule)", flex: "none" }}>Apply <span className="mc-mark" style={{ ...mark(zm.c), color: "var(--ink)", fontWeight: 600 }}>{zm.label}</span></span>
                          {m.pending > 0 && m.prop && (
                            <HoverSpan onClick={(e) => { e.stopPropagation(); nav.openProposal(m.prop!); }} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, color: "var(--ink)", padding: "4px 10px", border: "1px solid var(--warn)", background: "var(--ground-raised)", cursor: "pointer", flex: "none" }}>{m.pending} {m.pending === 1 ? "proposal" : "proposals"} ›</HoverSpan>
                          )}
                          <span style={{ flex: "none", display: "inline-flex" }}><Icon paths={["m9 18 6-6-6-6"]} size={16} stroke="var(--ink-muted)" width={1.75} /></span>
                        </HoverButton>
                      );
                    })}
                    {mods.length === 0 && <div style={{ padding: "15px 20px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{anyFilter ? "No modules in this state match the filter." : "No modules in this state."}</div>}
                  </div>
                )}
              </div>
            );
          })}
        </div>
        );
      })()}
    </div>
  );
}

// Sentinel for the "no filter on this dimension" option. A real workspace value
// can be "" (the default workspace), so an empty string can't double as "all" —
// this token never collides with a real engine/workspace/zone/status value.
const FILTER_ALL = "__ALL__";

/** One labeled fleet-filter dropdown (styled to match the compute tier picker).
 * `value === null` means the dimension is off; picking "All …" clears it. */
function FilterSelect({ label, value, options, onChange }: {
  label: string;
  value: string | null;
  options: { value: string; label: string }[];
  onChange: (v: string | null) => void;
}) {
  const active = value !== null;
  return (
    <label style={{ display: "flex", alignItems: "center", gap: "7px" }}>
      <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>{label}</span>
      <select
        aria-label={label}
        value={active ? (value as string) : FILTER_ALL}
        onChange={(e) => onChange(e.target.value === FILTER_ALL ? null : e.target.value)}
        style={{ padding: "5px 8px", background: "var(--ground-sunken)", border: `1px solid ${active ? "var(--ink-muted)" : "var(--rule-strong)"}`, color: active ? "var(--ink)" : "var(--ink-muted)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", cursor: "pointer" }}
      >
        <option value={FILTER_ALL}>All</option>
        {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </label>
  );
}
