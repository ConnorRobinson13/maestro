"use client";

/** Onboard: pick runnables from an engine and give each one an agent. */

import React, { useRef, useState } from "react";
import * as api from "@/lib/api";
import { toModuleId } from "@/lib/adapt";
import type { RunnableRow, Zone as WireZone } from "@/lib/types";
import type { Load } from "../screen-data";
import { actionError, DISPLAY, MONO, type ActionError } from "../shared";
import { FocusInput, HoverButton, HoverSpan, Icon } from "../ui";
import * as D from "../viewmodel";
import type { Nav } from "../nav";

export default function OnboardScreen({ nav }: { nav: Nav }) {
  // Workspace: blank = the host's global env default (sent as null).
  const [workspace, setWorkspace] = useState("");
  // null = discovery not requested yet (the list panel shows a prompt).
  const [runnables, setRunnables] = useState<Load<RunnableRow[]> | null>(null);
  // Selected runnable refs. One → the classic single-config create (custom
  // name/composer); several → bulk onboard (each auto-named + auto-composer,
  // sharing the chosen zone/secret).
  const [selected, setSelected] = useState<string[]>([]);
  // Bulk-onboard progress/result: {created, failures} once a batch has run.
  const [batch, setBatch] = useState<{ created: number; total: number; failures: { ref: string; text: string }[] } | null>(null);
  const [name, setName] = useState("");
  const [composer, setComposer] = useState("");
  const [zone, setZone] = useState<WireZone>("yellow");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ActionError | null>(null);

  // Which request the list belongs to. Editing the workspace makes a list still on
  // its way the wrong one: its refs come from the workspace typed before.
  const asked = useRef(0);
  const browseRunnables = async () => {
    // Same double-fire guard as create — covers the Enter-key path, which
    // isn't protected by the button's disabled state.
    if (runnables?.status === "loading") return;
    const mine = ++asked.current;
    setSelected([]);
    setError(null);
    setBatch(null);
    setRunnables({ status: "loading" });
    try {
      const rows = await api.listRunnables({
        engine: "windmill",
        workspace: workspace.trim() || undefined,
      });
      if (mine === asked.current) setRunnables({ status: "ready", data: rows });
    } catch (err) {
      // Panel-scoped: the runnables panel is the only place this surfaces —
      // error is reserved for the create action so a message never doubles.
      if (mine === asked.current) setRunnables({ status: "error", error: actionError(err, "Could not list runnables").text });
    }
  };

  const createModuleNow = async () => {
    if (selected.length === 0 || busy) return;
    const engineWorkspace = workspace.trim() || null;
    const secretHandle = secret.trim() || undefined;

    // SINGLE select → the classic path: honor the custom name/composer and land
    // on the new module's detail.
    if (selected.length === 1) {
      setBusy(true);
      setError(null);
      try {
        const summary = await api.createModule({
          runnable_ref: selected[0],
          engine: "windmill",
          engine_workspace: engineWorkspace,
          ...(name.trim() ? { name: name.trim() } : {}),
          ...(composer.trim() ? { composer_name: composer.trim() } : {}),
          apply_zone: zone,
          ...(secretHandle ? { secret_handle: secretHandle } : {}),
        });
        // The host registered its agent live (registry_reloaded), so the
        // detail fetch sees it loaded.
        nav.openModule(toModuleId(summary.id));
      } catch (err) {
        setError(actionError(err, "Could not create the module"));
      } finally {
        setBusy(false);
      }
      return;
    }

    // BULK → each runnable auto-names + auto-composer, sharing zone/secret. One
    // createModule per ref; each is independently validated (422/409) so one
    // bad ref never blocks the rest. Report a per-item summary.
    setBusy(true);
    setError(null);
    setBatch(null);
    const refs = selected;
    const failures: { ref: string; text: string }[] = [];
    for (const ref of refs) {
      try {
        await api.createModule({
          runnable_ref: ref,
          engine: "windmill",
          engine_workspace: engineWorkspace,
          apply_zone: zone,
          ...(secretHandle ? { secret_handle: secretHandle } : {}),
        });
      } catch (err) {
        failures.push({ ref, text: actionError(err, "could not onboard").text });
      }
    }
    setBusy(false);
    if (failures.length === 0) {
      // All onboarded — back to the fleet where the new modules now appear.
      nav.go("fleet");
      return;
    }
    // Some failed — keep ONLY the failed refs selected so a retry re-submits them.
    setSelected(failures.map((f) => f.ref));
    setBatch({ created: refs.length - failures.length, total: refs.length, failures });
  };
  return (
    <div style={{ maxWidth: "820px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "20px" }}>
      <div>
        <HoverButton onClick={() => nav.go("fleet")} hoverStyle={{ color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "6px", padding: 0, background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>
          <Icon paths={["m15 18-6-6 6-6"]} size={14} width={2} />Fleet
        </HoverButton>
        <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)", marginTop: "10px" }}>Onboard a module</div>
        <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "7px" }}>Pick a workspace and a runnable — its 1:1 operator agent registers live, no restart.</div>
      </div>

      {/* 1 · engine + workspace */}
      <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "12px" }}>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>1 · Engine & workspace</div>
        <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" }}>
          <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink)", padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule)" }}>windmill</span>
          <FocusInput
            value={workspace}
            onChange={(e) => {
              // Editing the workspace invalidates the browsed list AND
              // the selection — otherwise Create could pair team-A's
              // selected ref with the newly-typed team-B workspace.
              setWorkspace(e.target.value);
              asked.current += 1;
              setRunnables(null);
              setSelected([]);
              setBatch(null);
            }}
            onKeyDown={(e) => { if (e.key === "Enter") void browseRunnables(); }}
            placeholder="Workspace — leave blank for the host default"
            aria-label="Engine workspace"
            focusStyle={{ borderColor: "var(--ink-muted)" }}
            style={{ flex: 1, minWidth: "220px", padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}
          />
          <HoverButton onClick={() => void browseRunnables()} disabled={runnables?.status === "loading"} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "8px 14px", border: "none", cursor: runnables?.status === "loading" ? "not-allowed" : "pointer", background: runnables?.status === "loading" ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
            {runnables?.status === "loading" ? "Browsing…" : "Browse runnables"}
          </HoverButton>
        </div>
      </div>

      {/* 2 · pick a runnable */}
      <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "12px" }}>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>2 · Runnable</div>
        {runnables === null && <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Browse a workspace to list its scripts and flows.</div>}
        {runnables?.status === "loading" && <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading runnables…</div>}
        {runnables?.status === "error" && <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{runnables.error}</div>}
        {runnables?.status === "ready" && runnables.data.length === 0 && (
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No runnables in this workspace.</div>
        )}
        {runnables?.status === "ready" && runnables.data.length > 0 && (() => {
          const allRefs = runnables.data.map((r) => r.ref);
          const allSelected = selected.length > 0 && selected.length === allRefs.length;
          return (
          <div>
            {/* select-all header — check any number, then onboard them in one go */}
            <div style={{ display: "flex", alignItems: "center", gap: "10px", padding: "8px 13px", borderBottom: "1px solid var(--rule)" }}>
              <HoverSpan onClick={() => { setBatch(null); if (!allSelected && allRefs.length > 1) { setName(""); setComposer(""); } setSelected(allSelected ? [] : allRefs); }} hoverStyle={{ color: "var(--ink)" }} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", cursor: "pointer", textDecoration: "underline" }}>{allSelected ? "Clear all" : "Select all"}</HoverSpan>
              <div style={{ flex: 1 }} />
              {selected.length > 0 && <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{selected.length} selected</span>}
            </div>
            <div style={{ display: "flex", flexDirection: "column", maxHeight: "300px", overflowY: "auto" }}>
            {runnables.data.map((r) => {
              const checked = selected.includes(r.ref);
              return (
                <HoverButton key={r.ref} onClick={() => { const nextLen = checked ? selected.length - 1 : selected.length + 1; setBatch(null); if (nextLen > 1) { setName(""); setComposer(""); } setSelected((s) => checked ? s.filter((x) => x !== r.ref) : [...s, r.ref]); }} aria-pressed={checked} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "12px", width: "100%", padding: "11px 13px", background: checked ? "var(--ground-sunken)" : "none", border: "none", borderLeft: checked ? "2px solid var(--ink)" : "2px solid transparent", borderBottom: "1px solid var(--rule)", cursor: "pointer", font: "inherit", textAlign: "left" }}>
                  <span style={{ width: "13px", height: "13px", flex: "none", border: `1.5px solid ${checked ? "var(--ink)" : "var(--rule-strong)"}`, background: checked ? "var(--ink)" : "transparent", display: "inline-flex", alignItems: "center", justifyContent: "center" }}>{checked && <Icon paths={["M20 6 9 17l-5-5"]} size={9} stroke="var(--ink-inverse)" width={3} />}</span>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <span style={{ fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)" }}>{r.ref}</span>
                    {r.summary && <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "2px", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{r.summary}</div>}
                  </div>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", padding: "2px 8px", border: "1px solid var(--rule)", flex: "none" }}>{r.kind}</span>
                </HoverButton>
              );
            })}
            </div>
          </div>
          );
        })()}
      </div>

      {/* 3 · configure + create */}
      <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "14px" }}>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>3 · Configure</div>
        {selected.length > 1 ? (
          <div style={{ padding: "11px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>
            Onboarding <strong style={{ color: "var(--ink)", fontWeight: 700 }}>{selected.length}</strong> runnables — each is auto-named from its ref and gets an auto-assigned operator <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>agent</strong>. The apply zone and secret below apply to all of them.
          </div>
        ) : (
          <>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
              <FocusInput value={name} onChange={(e) => setName(e.target.value)} placeholder={selected.length === 1 ? `Name — default: ${selected[0].split("/").pop()}` : "Module name (optional)"} aria-label="Module name" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
              <FocusInput value={composer} onChange={(e) => setComposer(e.target.value)} placeholder="Agent name — blank to auto-assign" aria-label="Composer name" title="The operator agent's name — a composer, e.g. Bach. You converse with the module by this name." focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
            </div>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "-4px" }}>Each module gets an operator <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>agent</strong> named after a composer — that&apos;s the name you converse with. Leave blank to auto-assign one. <em style={{ color: "var(--ink-muted)" }}>Tip: select several runnables to onboard them in one go.</em></div>
          </>
        )}
        <FocusInput value={secret} onChange={(e) => setSecret(e.target.value)} placeholder="Secret handle — blank for the engine default" aria-label="Secret handle" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
        <div>
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "8px" }}>Apply zone — the Module&apos;s autonomy ceiling</div>
          <div style={{ display: "flex", gap: "8px" }}>
            {(["green", "yellow", "red"] as const).map((z) => {
              const zm = D.zoneMeta(z);
              const active = zone === z;
              return (
                <HoverButton key={z} onClick={() => setZone(z)} aria-label={`Apply zone ${z}`} hoverStyle={{ borderColor: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                  <span style={{ width: "8px", height: "8px", background: zm.c }} />{zm.label}
                </HoverButton>
              );
            })}
          </div>
          {zone === "green" && (
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink)", marginTop: "8px" }}>Green is the trust boundary: the agent may auto-apply green-impact fixes to this runnable. Impact can only pull autonomy down, never up.</div>
          )}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "12px", borderTop: "1px solid var(--rule)", paddingTop: "14px" }}>
          <HoverButton onClick={() => void createModuleNow()} disabled={selected.length === 0 || busy} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "10px 18px", border: "none", cursor: selected.length === 0 || busy ? "not-allowed" : "pointer", background: selected.length === 0 || busy ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
            {busy
              ? (selected.length > 1 ? `Onboarding ${selected.length}…` : "Creating…")
              : (selected.length > 1 ? `Onboard ${selected.length} modules` : "Create module")}
          </HoverButton>
          <HoverButton onClick={() => nav.go("fleet")} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "10px 16px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
          {selected.length === 0 && <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Select at least one runnable to continue.</span>}
        </div>
        {batch && (
          <div role="status" style={{ fontSize: "var(--text-base)", color: "var(--ink)", display: "flex", flexDirection: "column", gap: "4px" }}>
            <span>Onboarded {batch.created} of {batch.total}. {batch.failures.length} failed — the failed ones stay selected so you can fix and retry:</span>
            {batch.failures.map((f) => (
              <span key={f.ref} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--bad)" }}>{f.ref} — {f.text}</span>
            ))}
          </div>
        )}
        {error && (
          <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>
            {error.text}{" "}
            {error.auth && (
              <HoverSpan onClick={nav.openSettings} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", color: "var(--ink-muted)" }}>Open settings</HoverSpan>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
