"use client";

/** The dead-letter queue: failures that ran out of retries. */

import React, { useState } from "react";
import * as api from "@/lib/api";
import { adaptFailureRow, fromDlqId } from "@/lib/adapt";
import { useEventRouter } from "../event-routing";
import { screenKey as K, useScreenData, type ScreenSource } from "../screen-data";
import { useLiveEvents, useWrites } from "../session";
import { actionErrorText, DISPLAY, MONO, ScreenMessage, type ActionError } from "../shared";
import { HoverButton, Icon } from "../ui";
import * as D from "../viewmodel";

const SOURCE: ScreenSource<D.DlqItem[]> = {
  key: K.dlq,
  fetch: async () => (await api.listDlq()).map(adaptFailureRow),
};

export default function DlqScreen() {
  const slot = useScreenData(SOURCE);
  const dlq = slot.state;
  useLiveEvents(useEventRouter({ dlq: slot.refresh }));

  // By row: one row's failure must not blank the screen or block another row.
  const { busy, run } = useWrites();
  const [rowError, setRowError] = useState<Record<string, ActionError>>({});
  const dismiss = (id: string) => {
    setRowError((e) => { const next = { ...e }; delete next[id]; return next; });
  };

  const replay = (item: D.DlqItem) => run(`replay:${item.id}`, async () => {
    dismiss(item.id);
    try {
      const updated = await api.replayDlq(fromDlqId(item.id));
      // The host's row replaces ours at once. The live event that says the same
      // may never arrive.
      slot.update((s) => s.status === "ready"
        ? { status: "ready", data: s.data.map((d) => (d.id === item.id ? adaptFailureRow(updated) : d)) }
        : s);
    } catch (err) {
      setRowError((e) => ({ ...e, [item.id]: { text: actionErrorText(err), auth: err instanceof api.OperatorAuthRequiredError } }));
    }
  });

  return (
    <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
      <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: "24px" }}>
        <div>
          <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Dead-letter queue</div>
          <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Failures that exhausted their retry budget. Replay re-enqueues the job on its engine.</div>
        </div>
      </div>
      {dlq.status === "loading" && <ScreenMessage tone="loading" title="Loading the dead-letter queue…" />}
      {dlq.status === "error" && <ScreenMessage tone="error" title="Could not reach the Maestro host" detail={dlq.error} onRetry={slot.reload} />}
      {dlq.status === "ready" && dlq.data.length === 0 && (
        <ScreenMessage tone="empty" title="Nothing in the dead-letter queue" detail="Failures that exhaust their retry budget will show up here." />
      )}
      {dlq.status === "ready" && dlq.data.length > 0 && (
        <div style={{ border: "1px solid var(--rule)", overflow: "hidden", background: "var(--ground-raised)" }}>
          <div style={{ display: "grid", gridTemplateColumns: "1.4fr 0.7fr 0.9fr 0.6fr 1.5fr 0.8fr 92px", gap: "14px", padding: "11px 16px", background: "var(--ground-sunken)", borderBottom: "1px solid var(--rule)" }}>
            {["Runnable", "Engine", "Job", "Tries", "Last error", "Next", ""].map((h, i) => (
              <span key={i} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>{h}</span>
            ))}
          </div>
          {dlq.data.map((d) => {
            const replaying = busy(`replay:${d.id}`);
            const rowErr = rowError[d.id];
            return (
              <div key={d.id}>
                <div style={{ display: "grid", gridTemplateColumns: "1.4fr 0.7fr 0.9fr 0.6fr 1.5fr 0.8fr 92px", gap: "14px", alignItems: "center", padding: "13px 16px", borderBottom: rowErr ? "none" : "1px solid var(--rule)" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: "10px", minWidth: 0 }}>
                    <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink)", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{d.runnable}</span>
                  </div>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{d.engine}</span>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{d.job}</span>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: d.attempts >= 5 ? "var(--bad)" : "var(--ink-muted)" }}>{d.attempts}/5</span>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{d.error}</span>
                  <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{d.next}</span>
                  <HoverButton onClick={() => void replay(d)} disabled={replaying} hoverStyle={{ borderColor: "var(--ink-muted)", background: "var(--ground-sunken)" }} style={{ padding: "7px 12px", border: "1px solid var(--rule-strong)", cursor: replaying ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, background: "transparent", color: replaying ? "var(--ink-muted)" : "var(--ink)", display: "flex", alignItems: "center", gap: "6px", justifyContent: "center" }}>
                    <Icon paths={["M3 2v6h6", "M3 13a9 9 0 1 0 3-7.7L3 8"]} size={13} width={2} />{replaying ? "Replaying…" : "Replay"}
                  </HoverButton>
                </div>
                {rowErr && (
                  <div style={{ display: "flex", alignItems: "center", gap: "12px", padding: "9px 16px 13px", borderBottom: "1px solid var(--rule)", background: rowErr.auth ? "var(--ground-raised)" : "var(--bad-dim)" }}>
                    <span style={{ fontSize: "var(--text-base)", color: rowErr.auth ? "var(--ink)" : "var(--bad)" }}>{rowErr.text}</span>
                    <div style={{ flex: 1 }} />
                    <HoverButton onClick={() => dismiss(d.id)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ padding: "5px 10px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", background: "transparent", color: "var(--ink-muted)" }}>Dismiss</HoverButton>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
