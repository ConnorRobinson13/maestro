"use client";

/** Archived Modules: off the board, ready to restore. */

import React, { useState } from "react";
import * as api from "@/lib/api";
import type { ModuleSummary } from "@/lib/types";
import { screenKey as K, useScreenData, type ScreenSource } from "../screen-data";
import { useWrites } from "../session";
import { actionErrorText, DISPLAY, MONO, ScreenMessage } from "../shared";
import { FocusInput, HoverButton, Icon } from "../ui";
import type { Nav } from "../nav";

export const ARCHIVED: ScreenSource<ModuleSummary[]> = {
  key: K.archived,
  fetch: () => api.listArchivedModules(),
};

export default function ArchivedScreen({ nav }: { nav: Nav }) {
  const slot = useScreenData(ARCHIVED);
  const archived = slot.state;
  const { busy, run } = useWrites();
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);

  const restore = (id: number) => run(`restore:${id}`, async () => {
    setError(null);
    try {
      await api.unarchiveModule(id);
      slot.refresh();
    } catch (err) {
      setError(actionErrorText(err));
    }
  });

  return (
    <div style={{ maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
      <div style={{ display: "flex", alignItems: "flex-start", gap: "14px" }}>
        <HoverButton onClick={() => nav.go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", justifyContent: "center", width: "38px", height: "38px", flex: "none", marginTop: "2px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
          <Icon paths={["M19 12H5", "M12 19l-7-7 7-7"]} size={17} width={2} />
        </HoverButton>
        <div style={{ flex: 1 }}>
          <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Archived modules</div>
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Off the board, agents dormant — no watching, no cost. History is preserved; restore any of them to bring the agent back.</div>
        </div>
      </div>
      {archived.status === "ready" && archived.data.length > 0 && (
        <FocusInput value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search archived modules…" aria-label="Search archived modules" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ width: "100%", maxWidth: "360px", padding: "10px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontSize: "var(--text-base)" }} />
      )}
      {archived.status === "loading" && <ScreenMessage tone="loading" title="Loading archived modules…" />}
      {archived.status === "error" && <ScreenMessage tone="error" title="Could not load archived modules" detail={archived.error} onRetry={slot.reload} />}
      {archived.status === "ready" && archived.data.length === 0 && (
        <ScreenMessage tone="empty" title="No archived modules" detail="Modules you archive from their detail page land here, ready to restore." />
      )}
      {archived.status === "ready" && archived.data.length > 0 && (() => {
        const q = query.trim().toLowerCase();
        const rows = q
          ? archived.data.filter((m) => m.name.toLowerCase().includes(q) || (m.composer_name ?? "").toLowerCase().includes(q) || (m.runnable_ref ?? "").toLowerCase().includes(q))
          : archived.data;
        return (
          <div style={{ display: "flex", flexDirection: "column", gap: "9px" }}>
            {rows.length === 0 && <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No archived modules match “{query.trim()}”.</span>}
            {rows.map((m) => (
              <div key={m.id} style={{ display: "flex", alignItems: "center", gap: "12px", padding: "12px 15px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)" }}>
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{m.name}</div>
                  <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "3px", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{m.composer_name ?? "—"}{m.runnable_ref ? ` · ${m.runnable_ref}` : ""}</div>
                </div>
                <HoverButton onClick={() => void restore(m.id)} disabled={busy(`restore:${m.id}`)} aria-label={`Unarchive ${m.name}`} hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ padding: "8px 14px", background: "none", border: "1px solid var(--rule-strong)", color: busy(`restore:${m.id}`) ? "var(--ink-muted)" : "var(--ink-muted)", cursor: busy(`restore:${m.id}`) ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", flex: "none" }}>{busy(`restore:${m.id}`) ? "Restoring…" : "Unarchive"}</HoverButton>
              </div>
            ))}
            {error && <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{error}</div>}
          </div>
        );
      })()}
    </div>
  );
}
