"use client";

/**
 * Proposal review: the governance verdict, the diff, and the operator's
 * decision.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "@/lib/api";
import {
  adaptApplyOutcome,
  adaptModuleDetail,
  adaptProposalDetail,
  extractHunkStart,
  REJECTED_OUTCOME,
  type ActionOutcomeView,
  type ProposalModuleContext,
} from "@/lib/adapt";
import { useEventRouter } from "../event-routing";
import { screenKey as K, useScreenData, type ScreenSource } from "../screen-data";
import { useLiveEvents, useWrites } from "../session";
import { actionErrorText, DISPLAY, mark, MONO, ScreenMessage } from "../shared";
import { FocusInput, HoverButton, Icon } from "../ui";
import * as D from "../viewmodel";
import type { Nav } from "../nav";

type Confirm = null | "approve" | "rollback" | "force";

/**
 * A proposal plus the module context its header renders — one composition,
 * used by the proposal screen's fetch and by every post-write refresh of it.
 */
async function loadProposalWithContext(id: number): Promise<{ prop: D.Prop; mod: D.Mod }> {
  const detail = await api.getProposal(id);
  const modDetail = await api.getModule(detail.module_id);
  const { mod } = adaptModuleDetail(modDetail);
  const ctx: ProposalModuleContext = { name: mod.name, composer: mod.composer, runnableRef: modDetail.runnable_ref };
  return { prop: adaptProposalDetail(detail, ctx), mod };
}

const primaryBtn: React.CSSProperties = { flex: 1, padding: "11px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: "var(--ink)", color: "var(--ink-inverse)" };
const ghostBtn: React.CSSProperties = { padding: "11px 16px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", background: "transparent", color: "var(--ink-muted)" };

// ApplyStatus ("applied" | "queued" | "blocked" | "conflict" | "failed" |
// "no_op" — types.ts) plus the console-only statuses layered on top: the
// action-derived "rolled_back" (adaptApplyOutcome remaps a rollback's
// "applied" outcome), "rejected" (the reject endpoint's own terminal
// status), and the client-surfaced "auth_required" / "error" (a 401 or any
// other thrown ApiError that isn't the rollback 409 conflict path).
const OUTCOME_COLOR: Record<string, string> = {
  applied: "var(--good)",
  rolled_back: "var(--good)",
  queued: "var(--ink-faint)",
  no_op: "var(--ink-faint)",
  blocked: "var(--bad)",
  conflict: "var(--warn)",
  failed: "var(--bad)",
  rejected: "var(--ink-faint)",
  auth_required: "var(--warn)",
  error: "var(--bad)",
};
const OUTCOME_LABEL: Record<string, string> = {
  applied: "Applied to engine",
  rolled_back: "Rolled back",
  queued: "Queued",
  no_op: "No changes needed",
  blocked: "Blocked",
  conflict: "Conflict — drift detected",
  failed: "Failed",
  rejected: "Rejected",
  auth_required: "Operator token required",
  error: "Action failed",
};
function outcomeColor(s: string) { return OUTCOME_COLOR[s] ?? "var(--ink-faint)"; }
function outcomeLabel(s: string) { return OUTCOME_LABEL[s] ?? ""; }

export default function ProposalScreen({ proposalId, nav }: { proposalId: number; nav: Nav }) {
  const slot = useScreenData(useMemo<ScreenSource<{ prop: D.Prop; mod: D.Mod }>>(() => ({
    key: K.proposal(proposalId),
    fetch: () => loadProposalWithContext(proposalId),
  }), [proposalId]));
  const proposalData = slot.state;
  const { refresh } = slot;

  const [ptab, setPtab] = useState<"diff" | "src">("diff");
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [forceText, setForceText] = useState("");
  const [reviewed, setReviewed] = useState(false);
  // Why a plain rollback was refused. Shown beside the offer to force it.
  const [forceReason, setForceReason] = useState<string | null>(null);
  const resetConfirm = useCallback(() => {
    setConfirm(null); setForceText(""); setReviewed(false);
  }, []);

  // What the operator's last action on this visit did. It is not a second copy
  // of the proposal's status, which is the host's row (`prop.status`). It holds
  // what the row cannot say: the reason, the version and snapshot ids a write
  // returned, and the failures that never reached the host. It may lead the row,
  // because the fetch behind a write can lag or fail.
  const [outcome, setOutcome] = useState<ActionOutcomeView | null>(null);
  const showOutcome = useCallback((_id: number, view: ActionOutcomeView | null) => setOutcome(view), []);

  const { busy, run } = useWrites();
  const writeKey = `proposal:${proposalId}`;
  const actionBusy = busy(writeKey);
  useLiveEvents(useEventRouter({ proposal: refresh, openProposalId: proposalId, actionBusy, showOutcome }));

  // A write from an earlier visit reports to a screen that is gone, and its live
  // event is held back while it runs. When it ends, ask the host.
  const inherited = useRef(actionBusy);
  useEffect(() => {
    if (actionBusy || !inherited.current) return;
    inherited.current = false;
    refresh();
  }, [actionBusy, refresh]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") resetConfirm(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [resetConfirm]);

  /** One write at a time. What it returns is the banner; then the host's row is
   * read again. */
  const write = (send: () => Promise<ActionOutcomeView | null>, onError?: (err: unknown) => boolean) =>
    run(writeKey, async () => {
      try {
        setOutcome(await send());
        refresh();
      } catch (err) {
        if (onError?.(err)) return;
        const authRequired = err instanceof api.OperatorAuthRequiredError;
        setOutcome({ status: authRequired ? "auth_required" : "error", reason: actionErrorText(err) });
      }
    });

  const applyNow = () => {
    setConfirm(null); setReviewed(false);
    void write(async () => adaptApplyOutcome(await api.approveProposal(proposalId), "approve"));
  };

  // The zone is the host's (U-15). Green applies in one click, yellow asks first,
  // red has no button that leads here. The apply gate works it out again anyway.
  const approve = () => {
    if (proposalData.status !== "ready") return;
    const eff = proposalData.data.prop.effective;
    if (eff === "green") applyNow();
    else if (eff === "yellow") setConfirm("approve");
  };

  const reject = () => {
    setConfirm(null);
    void write(async () => { await api.rejectProposal(proposalId); return REJECTED_OUTCOME; });
  };

  // Pending again, so there is no outcome to show.
  const reopen = () => write(async () => { await api.reopenProposal(proposalId); return null; });

  const doRollback = (force: boolean) => {
    setConfirm(null); setForceText("");
    void write(
      async () => {
        const result = await (force ? api.rollbackProposal(proposalId, true, proposalId) : api.rollbackProposal(proposalId));
        setForceReason(null);
        return adaptApplyOutcome(result, "rollback");
      },
      // Only drift opens the force panel. Forcing would not fix anything else,
      // and a forced rollback that conflicts again is a real race: retrying it
      // blind could overwrite someone twice.
      (err) => {
        if (force || !(err instanceof api.DriftConflictError)) return false;
        setForceReason(err.reason);
        setConfirm("force");
        return true;
      },
    );
  };

  return (
    <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
      {proposalData.status === "loading" && <ScreenMessage tone="loading" title="Loading proposal…" />}
      {proposalData.status === "error" && <ScreenMessage tone="error" title="Could not load this proposal" detail={proposalData.error} onRetry={slot.reload} />}
      {proposalData.status === "ready" && (() => {
        // Governance verdict: ALL server-provided (U-15) — impact,
        // reasons, and the effective zone the gate will enforce. No
        // client-side zone math remains.
        const { prop: p, mod: pmod } = proposalData.data;
        const [hunkOld, hunkNew] = extractHunkStart(p.diff);
        const built = D.buildDiff(p.diff, hunkOld, hunkNew);
        const eff = p.effective;
        // #144: a red the agent could not assess is not a red it
        // assessed. Same block, different fact — so the verdict panel
        // and the operator-decision block read differently. `eff` is
        // untouched: the gate still says red and Apply stays blocked.
        // Paired with `eff === "red"` so an incoherent payload can
        // never paint "unassessable" over a live Approve button.
        const blind = p.unassessable && eff === "red";
        const effM = D.verdictMeta(eff, blind), impM = D.zoneMeta(p.impact), modM = D.zoneMeta(pmod.applyZone);
        const blocked = D.blockedBanner(blind);
        // Read side of the banner's identity guard: feedback stored
        // for another proposal is not this proposal's, so it never
        // renders. Server status is what shows until this visit's own
        // action says otherwise.
        const o = outcome ?? undefined;
        const effStatus = o ? o.status : p.status;
        const conf = Math.round(p.confidence * 100);
        const confLabel = conf >= 80 ? "High confidence" : conf >= 55 ? "Moderate confidence" : "Low confidence";
        const confColor = conf >= 80 ? "var(--ink)" : conf >= 55 ? "var(--warn)" : "var(--bad)";
        const diffLines = ptab === "diff" ? built.lines : D.srcLines(p.src);
        const isPending = effStatus === "pending" || effStatus === "blocked";
        return (
          <>
      <HoverButton onClick={() => nav.openModule(p.moduleId)} hoverStyle={{ color: "var(--ink)" }} style={{ alignSelf: "flex-start", display: "flex", alignItems: "center", gap: "7px", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, color: "var(--ink-muted)", padding: 0 }}>
        <Icon paths={["m15 18-6-6 6-6"]} size={15} width={1.75} /><span style={{ fontFamily: MONO, fontSize: "var(--text-xs)" }}>{p.module}</span>
      </HoverButton>

      <div style={{ minWidth: 0 }}>
        <div style={{ display: "flex", alignItems: "center", gap: "10px" }}>
          <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{p.id}</span>
          <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", padding: "2px 8px", border: "1px solid var(--rule)" }}>{p.composer} · {p.created}</span>
        </div>
        <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)", marginTop: "8px" }}>Proposed fix for {p.module}</div>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", marginTop: "6px" }}>{`${pmod.engine || "windmill"}${pmod.workspace ? ` · ${pmod.workspace}` : ""} · ${p.runnable} · base ${p.base}`}</div>
      </div>

      {/* GOVERNANCE VERDICT */}
      <div style={{ border: `1px solid ${effM.bd}`, background: "var(--ground-raised)", overflow: "hidden" }}>
        <div style={{ display: "flex", alignItems: "stretch", gap: 0, flexWrap: "wrap" }}>
          <div style={{ flex: 1, minWidth: "260px", padding: "18px 20px", display: "flex", gap: "16px", alignItems: "flex-start" }}>
            <div style={{ width: "46px", height: "46px", flex: "none", background: effM.c, display: "flex", alignItems: "center", justifyContent: "center" }}>
              <Icon paths={blind ? D.UNASSESSABLE_ICON : ["M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"]} size={24} stroke="var(--ink-inverse)" width={2.2} />
            </div>
            <div style={{ minWidth: 0 }}>
              <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>Governance verdict</div>
              <div style={{ display: "flex", alignItems: "baseline", gap: "10px", marginTop: "6px", flexWrap: "wrap" }}>
                <span style={{ ...DISPLAY, fontSize: "var(--text-xl)", color: effM.fg }}>{blind ? effM.label : `${effM.label} zone`}</span>
                <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{effM.sub}</span>
              </div>
              {blind ? (
                <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "5px" }}>There was nothing for the classifier to read, so this change was never assessed — it is <span style={{ color: "var(--ink)" }}>unchecked</span>, not judged risky. Apply stays blocked until it can be assessed.</div>
              ) : (
                <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "5px" }}>Stricter of module rail <span className="mc-mark" style={{ ...mark(modM.c), color: "var(--ink)" }}>{modM.label}</span> and change impact <span className="mc-mark" style={{ ...mark(impM.c), color: "var(--ink)" }}>{impM.label}</span></div>
              )}
            </div>
          </div>
          <div style={{ flex: 1, minWidth: "280px", padding: "18px 20px", borderLeft: "1px solid var(--rule)", }}>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "10px" }}>{blind ? "What stopped the assessment" : "Why this zone"}</div>
            <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
              {p.reasons.map((r, i) => (
                <div key={i} style={{ display: "flex", gap: "11px", alignItems: "flex-start" }}>
                  <span style={{ width: "12px", height: "1px", background: blind ? effM.c : impM.c, flex: "none", marginTop: "12px" }} />
                  <span style={{ fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.45 }}>{r}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* diff + rationale/conf */}
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0,1.55fr) minmax(0,1fr)", gap: "18px", alignItems: "start" }}>
        {/* diff */}
        <div style={{ border: "1px solid var(--rule)", overflow: "hidden", background: "var(--ground-raised)" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "12px", padding: "10px 14px", background: "var(--ground-sunken)", borderBottom: "1px solid var(--rule)" }}>
            <div style={{ display: "flex", gap: "2px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", padding: "2px" }}>
              <button onClick={() => setPtab("diff")} style={{ padding: "4px 11px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", background: ptab === "diff" ? "var(--ink)" : "transparent", color: ptab === "diff" ? "var(--ink-inverse)" : "var(--ink-muted)" }}>Diff</button>
              <button onClick={() => setPtab("src")} style={{ padding: "4px 11px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", background: ptab === "src" ? "var(--ink)" : "transparent", color: ptab === "src" ? "var(--ink-inverse)" : "var(--ink-muted)" }}>New file</button>
            </div>
            <div style={{ flex: 1 }} />
            <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink)" }}>+{built.add}</span>
            <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>−{built.del}</span>
          </div>
          <div style={{ overflowX: "auto", padding: "8px 0" }}>
            {diffLines.map((ln, i) => (
              <div key={i} style={{ display: "flex", alignItems: "stretch", minHeight: "21px", background: ln.bg }}>
                <span style={{ width: "38px", textAlign: "right", paddingRight: "8px", color: "var(--ink-faint)", userSelect: "none", flex: "none", fontFamily: MONO, fontSize: "var(--text-xs)", lineHeight: "21px" }}>{ln.a}</span>
                <span style={{ width: "38px", textAlign: "right", paddingRight: "8px", color: "var(--ink-faint)", userSelect: "none", flex: "none", fontFamily: MONO, fontSize: "var(--text-xs)", lineHeight: "21px" }}>{ln.b}</span>
                <span style={{ width: "18px", textAlign: "center", color: ln.signColor, flex: "none", fontFamily: MONO, fontSize: "var(--text-xs)", lineHeight: "21px" }}>{ln.sign}</span>
                <span style={{ whiteSpace: "pre", flex: 1, minWidth: 0, paddingRight: "14px", fontFamily: MONO, fontSize: "var(--text-xs)", lineHeight: "21px" }}>
                  {ln.segs.map((seg, j) => <span key={j} style={{ color: seg.color }}>{seg.v}</span>)}
                </span>
              </div>
            ))}
          </div>
        </div>

        {/* rationale + confidence + actions */}
        <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
          <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "16px 18px" }}>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "10px" }}>Confidence</div>
            <div style={{ display: "flex", alignItems: "baseline", gap: "8px" }}>
              <span style={{ fontFamily: MONO, fontSize: "var(--text-2xl)", fontWeight: 500, color: "var(--ink)", lineHeight: 1 }}>{conf}<span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>%</span></span>
              <span style={{ fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)", fontWeight: 600 }}>{confLabel}</span>
            </div>
            <div style={{ height: "6px", background: "var(--rule)", overflow: "hidden", marginTop: "12px" }}>
              <div style={{ height: "100%", width: `${conf}%`, background: confColor }} />
            </div>
          </div>

          <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "16px 18px" }}>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "10px" }}>Rationale</div>
            <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.6, textWrap: "pretty" } as React.CSSProperties}>{p.rationale}</div>
          </div>

          {/* ACTIONS */}
          <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "16px 18px" }}>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "12px" }}>Operator decision</div>

            {isPending && (
              <>
                {eff === "green" && (
                  <>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "12px" }}><span className="mc-mark" style={{ ...mark("var(--good)"), color: "var(--ink)", fontWeight: 700 }}>Green zone</span> — applies within rails. One click.</div>
                    <div style={{ display: "flex", gap: "10px" }}>
                      <HoverButton onClick={approve} disabled={actionBusy} hoverStyle={{ background: "var(--ink-muted)" }} style={primaryBtn}>{actionBusy ? "Applying…" : "Approve & apply"}</HoverButton>
                      <HoverButton onClick={reject} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={ghostBtn}>Reject</HoverButton>
                    </div>
                  </>
                )}
                {eff === "yellow" && confirm !== "approve" && (
                  <>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "12px" }}><span className="mc-mark" style={{ ...mark("var(--warn)"), color: "var(--ink)", fontWeight: 700 }}>Yellow zone</span> — explicit confirmation required before apply.</div>
                    <div style={{ display: "flex", gap: "10px" }}>
                      <HoverButton onClick={approve} disabled={actionBusy} hoverStyle={{ background: "var(--ink-muted)" }} style={primaryBtn}>Approve…</HoverButton>
                      <HoverButton onClick={reject} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={ghostBtn}>Reject</HoverButton>
                    </div>
                  </>
                )}
                {eff === "yellow" && confirm === "approve" && (
                  <>
                    <div style={{ border: "1px solid var(--warn)", background: "var(--ground-raised)", padding: "13px 14px", marginBottom: "12px" }}>
                      <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", fontWeight: 700, marginBottom: "4px" }}>This writes to the live engine.</div>
                      <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", lineHeight: 1.5 }}>Approving applies the diff to <span style={{ fontFamily: MONO, color: "var(--ink)" }}>{p.module}</span> via Windmill. A pre-apply snapshot is taken so you can roll back.</div>
                      <label style={{ display: "flex", alignItems: "center", gap: "9px", marginTop: "11px", cursor: "pointer", userSelect: "none" }}>
                        <input type="checkbox" checked={reviewed} onChange={() => setReviewed((v) => !v)} style={{ width: "15px", height: "15px", accentColor: "var(--ink)", cursor: "pointer" }} />
                        <span style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>I have reviewed the diff and impact.</span>
                      </label>
                    </div>
                    <div style={{ display: "flex", gap: "10px" }}>
                      <HoverButton onClick={applyNow} disabled={!reviewed || actionBusy} hoverStyle={reviewed ? { background: "var(--ink-muted)" } : undefined} style={{ flex: 1, padding: "11px", border: "none", cursor: reviewed && !actionBusy ? "pointer" : "not-allowed", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: reviewed ? "var(--ink)" : "var(--ink-faint)", color: reviewed ? "var(--ink-inverse)" : "var(--ink-inverse)" }}>{actionBusy ? "Applying…" : "Confirm & apply"}</HoverButton>
                      <HoverButton onClick={resetConfirm} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={ghostBtn}>Cancel</HoverButton>
                    </div>
                  </>
                )}
                {/* Apply is blocked either way — the banner only says
                    WHICH fact blocked it (#144): a risk the agent
                    found, or a change it never got to look at. */}
                {eff === "red" && (
                  <>
                    <div style={{ border: `1px solid ${blocked.bd}`, background: blocked.bg, padding: "13px 14px", marginBottom: "12px", display: "flex", gap: "11px", alignItems: "flex-start" }}>
                      <span style={{ flex: "none", marginTop: "1px", display: "inline-flex" }}><Icon paths={blocked.icon} size={20} stroke={blocked.c} /></span>
                      <div>
                        <div style={{ fontSize: "var(--text-base)", color: blocked.c, fontWeight: 700, marginBottom: "3px" }}>{blocked.title}</div>
                        <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.5 }}>{blocked.body}</div>
                      </div>
                    </div>
                    <div style={{ display: "flex", gap: "10px" }}>
                      <button disabled style={{ flex: 1, padding: "11px", border: "none", cursor: "not-allowed", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: blocked.btnBg, color: blocked.btnFg }}>Apply blocked</button>
                      <HoverButton onClick={reject} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={ghostBtn}>Dismiss</HoverButton>
                    </div>
                  </>
                )}
              </>
            )}

            {/* A decided proposal. The BANNER is this visit's action
                feedback — its reason and version/snapshot ids exist
                only where the operator's own write returned them, so
                it renders only with `o`. The rollback AFFORDANCE is
                not feedback: it is what a proposal in the applied
                state can still do, so it comes off `effStatus` (the
                server row, unless this visit's action has moved
                ahead of it). Rollback is the cockpit's only path back
                (DESIGN §6 reversibility) and must survive a reload or
                a walk back in via the module timeline. */}
            {!isPending && (
              <>
                {o && (
                <div style={{ border: `1px solid ${outcomeColor(o.status)}`, background: "var(--ground-raised)", padding: "13px 14px", marginBottom: "12px" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: "9px" }}>
                    <span style={{ width: "8px", height: "8px", background: outcomeColor(o.status) }} />
                    <span style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>{outcomeLabel(o.status)}</span>
                  </div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", lineHeight: 1.5, marginTop: "7px" }}>{o.reason}</div>
                  {(o.status === "applied" || o.status === "rolled_back") && (o.version || o.snapshot) && (
                    <div style={{ display: "flex", gap: "16px", marginTop: "9px", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>
                      {o.version && <span>version <span style={{ color: "var(--ink)" }}>{o.version}</span></span>}
                      {o.snapshot && <span>snapshot <span style={{ color: "var(--ink)" }}>{o.snapshot}</span></span>}
                    </div>
                  )}
                  {(o.status === "auth_required" || o.status === "error") && (
                    <HoverButton onClick={() => setOutcome(null)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ marginTop: "10px", padding: "7px 12px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", background: "transparent", color: "var(--ink-muted)" }}>Dismiss</HoverButton>
                  )}
                </div>
                )}

                {effStatus === "applied" && confirm !== "rollback" && confirm !== "force" && (
                  <div style={{ display: "flex", gap: "10px" }}>
                    <HoverButton onClick={() => setConfirm("rollback")} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ flex: 1, padding: "10px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: "transparent", color: "var(--ink)" }}>Roll back</HoverButton>
                    <HoverButton onClick={() => { setConfirm("force"); setForceText(""); setForceReason(null); }} disabled={actionBusy} hoverStyle={{ background: "var(--bad-dim)" }} style={{ padding: "10px 14px", border: "1px solid var(--bad)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", background: "transparent", color: "var(--bad)" }}>Force…</HoverButton>
                  </div>
                )}
                {effStatus === "applied" && confirm === "rollback" && (
                  <>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "10px" }}>Revert <span style={{ fontFamily: MONO, color: "var(--ink)" }}>{p.module}</span> to its pre-apply snapshot?</div>
                    <div style={{ display: "flex", gap: "10px" }}>
                      <HoverButton onClick={() => doRollback(false)} disabled={actionBusy} hoverStyle={{ background: "var(--ink-muted)" }} style={{ flex: 1, padding: "10px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: "var(--ink)", color: "var(--ink-inverse)" }}>{actionBusy ? "Rolling back…" : "Confirm rollback"}</HoverButton>
                      <HoverButton onClick={resetConfirm} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ padding: "10px 14px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", background: "transparent", color: "var(--ink-muted)" }}>Cancel</HoverButton>
                    </div>
                  </>
                )}
                {effStatus === "applied" && confirm === "force" && (
                  <div style={{ border: "1px solid var(--bad)", background: "var(--bad-dim)", padding: "13px 14px" }}>
                    <div style={{ display: "flex", gap: "10px", alignItems: "flex-start", marginBottom: "10px" }}>
                      <span style={{ flex: "none", display: "inline-flex" }}><Icon paths={["m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z", "M12 9v4M12 17h.01"]} size={20} stroke="var(--bad)" /></span>
                      <div>
                        <div style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--bad)", marginBottom: "3px" }}>Force rollback — overrides third-party drift</div>
                        <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", lineHeight: 1.5 }}>The engine changed outside Maestro since apply. Forcing will overwrite those changes with the snapshot. This is the most destructive action.</div>
                        {forceReason && <div style={{ fontSize: "var(--text-2xs)", color: "var(--ink-muted)", lineHeight: 1.5, marginTop: "6px", fontFamily: MONO }}>{forceReason}</div>}
                      </div>
                    </div>
                    <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginBottom: "6px" }}>Type <span style={{ fontFamily: MONO, color: "var(--bad)" }}>{p.module}</span> to confirm</div>
                    <FocusInput value={forceText} onChange={(e) => setForceText(e.target.value)} placeholder={p.module} focusStyle={{ borderColor: "var(--ink)" }} style={{ width: "100%", padding: "9px 11px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", color: "var(--ink)", fontFamily: MONO, fontSize: "var(--text-sm)", marginBottom: "11px" }} />
                    <div style={{ display: "flex", gap: "10px" }}>
                      <HoverButton onClick={() => { if (forceText.trim() === p.module) doRollback(true); }} disabled={forceText.trim() !== p.module || actionBusy} hoverStyle={forceText.trim() === p.module ? { background: "var(--accent-hover)" } : undefined} style={{ flex: 1, padding: "10px", border: "none", cursor: forceText.trim() === p.module && !actionBusy ? "pointer" : "not-allowed", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: forceText.trim() === p.module ? "var(--bad)" : "var(--ink-faint)", color: forceText.trim() === p.module ? "var(--ink-inverse)" : "var(--ink-inverse)" }}>{actionBusy ? "Forcing…" : "Force rollback"}</HoverButton>
                      <HoverButton onClick={resetConfirm} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ padding: "10px 14px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", background: "transparent", color: "var(--ink-muted)" }}>Cancel</HoverButton>
                    </div>
                  </div>
                )}
              </>
            )}

            {/* U-15 undo-reject: rejection is a ledger entry, not a
                deletion — a rejected proposal can be walked back to
                pending review. */}
            {effStatus === "rejected" && (
              <div style={{ marginTop: o ? "0" : undefined }}>
                <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "10px" }}>Rejected — nothing was written. Reopening returns it to pending review; a stale diff still conflicts at the apply gate.</div>
                <HoverButton onClick={() => void reopen()} disabled={actionBusy} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ width: "100%", padding: "10px", border: "1px solid var(--rule-strong)", cursor: actionBusy ? "not-allowed" : "pointer", font: "inherit", fontSize: "var(--text-base)", fontWeight: 700, background: "transparent", color: "var(--ink)" }}>{actionBusy ? "Reopening…" : "Reopen proposal"}</HoverButton>
              </div>
            )}
          </div>
        </div>
      </div>
          </>
        );
      })()}
    </div>
  );
}
