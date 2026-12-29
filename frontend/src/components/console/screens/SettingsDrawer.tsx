"use client";

/**
 * Settings: the operator token, the host's health, the registry, and the context
 * every agent sees. Everything is read afresh each time the drawer opens.
 */

import React, { useEffect, useState } from "react";
import * as api from "@/lib/api";
import { API_BASE } from "@/lib/config";
import type { GlobalContextRow } from "@/lib/types";
import { describeError, useScreenData, type Load } from "../screen-data";
import { actionErrorText, DISPLAY, MONO } from "../shared";
import { FocusInput, HoverButton, Icon } from "../ui";
import { ARCHIVED } from "./ArchivedScreen";
import type { Nav } from "../nav";

export default function SettingsDrawer({ nav, onClose }: { nav: Nav; onClose: () => void }) {
  const [tokenSet, setTokenSet] = useState(() => api.getOperatorToken() !== null);
  const [tokenInput, setTokenInput] = useState("");
  const [health, setHealth] = useState<Load<{ ok: boolean; agents: number; schema?: api.SchemaHealth }>>({ status: "loading" });
  const [reloadBusy, setReloadBusy] = useState(false);
  const [reloadResult, setReloadResult] = useState<{ ok: true; agents: number } | { ok: false; text: string } | null>(null);
  // ---- global operator context (U-20b): the authored fleet-wide seed,
  // edited from the settings drawer. Server truth carries the length cap. ----
  const [gctx, setGctx] = useState<Load<GlobalContextRow>>({ status: "loading" });
  const [gctxDraft, setGctxDraft] = useState("");
  const [gctxBusy, setGctxBusy] = useState(false);
  const [gctxResult, setGctxResult] = useState<{ ok: true } | { ok: false; text: string } | null>(null);
  const archived = useScreenData(ARCHIVED).state; // for the count on the link

  useEffect(() => {
    let cancelled = false;
    api.health()
      .then((data) => { if (!cancelled) setHealth({ status: "ready", data }); })
      .catch((err) => { if (!cancelled) setHealth({ status: "error", error: describeError(err) }); });
    return () => { cancelled = true; };
  }, []);

  // The global context is fetched alongside health while the drawer is open —
  // same convention: loading resets live in openSettings, never in the effect.
  useEffect(() => {
    let cancelled = false;
    api.getGlobalContext()
      .then((data) => {
        if (cancelled) return;
        setGctx({ status: "ready", data });
        setGctxDraft(data.content);
      })
      .catch((err) => { if (!cancelled) setGctx({ status: "error", error: describeError(err) }); });
    return () => { cancelled = true; };
  }, []);
  const saveGlobalContext = async () => {
    if (gctxBusy || gctx.status !== "ready") return;
    setGctxBusy(true);
    setGctxResult(null);
    try {
      const data = await api.putGlobalContext(gctxDraft);
      setGctx({ status: "ready", data });
      setGctxDraft(data.content);
      setGctxResult({ ok: true });
    } catch (err) {
      setGctxResult({ ok: false, text: actionErrorText(err) });
    } finally {
      setGctxBusy(false);
    }
  };

  // `setOperatorToken` writes straight into the client's localStorage-backed
  // store (@/lib/api) — every request the client makes reads it fresh via
  // `getOperatorToken()`, so the very next gated call after this picks it up
  // with no extra plumbing here.
  const setToken = () => {
    const v = tokenInput.trim();
    if (!v) return;
    api.setOperatorToken(v);
    setTokenSet(true);
    setTokenInput("");
  };

  const clearToken = () => {
    api.setOperatorToken(null);
    setTokenSet(false);
    setTokenInput("");
    setReloadResult(null);
  };

  const reloadRegistryNow = async () => {
    if (reloadBusy) return;
    setReloadBusy(true);
    setReloadResult(null);
    try {
      const result = await api.reloadRegistry();
      setReloadResult({ ok: true, agents: result.agents });
    } catch (err) {
      setReloadResult({ ok: false, text: actionErrorText(err) });
    } finally {
      setReloadBusy(false);
    }
  };
  return (
    <>
      <div onClick={() => onClose()} style={{ position: "fixed", inset: 0, zIndex: 40, background: "var(--scrim)" }} />
      <div style={{ position: "fixed", top: 0, right: 0, bottom: 0, zIndex: 50, width: "404px", maxWidth: "92vw", background: "var(--ground-raised)", borderLeft: "1px solid var(--rule)", display: "flex", flexDirection: "column" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "12px", padding: "18px 22px", borderBottom: "1px solid var(--rule)" }}>
          <span style={{ ...DISPLAY, fontSize: "var(--text-xl)", color: "var(--ink)" }}>Settings</span>
          <div style={{ flex: 1 }} />
          <HoverButton onClick={() => onClose()} aria-label="Close" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", display: "flex", alignItems: "center", justifyContent: "center", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
            <Icon paths={["M18 6 6 18M6 6l12 12"]} size={15} width={2} />
          </HoverButton>
        </div>
        <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "22px", display: "flex", flexDirection: "column", gap: "26px" }}>
          <Section title="Operator">
            <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
              <SettingRow label="Operator token">
                <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: tokenSet ? "var(--ink)" : "var(--ink-muted)" }}>{tokenSet ? "set" : "not set"}</span>
              </SettingRow>
              <div style={{ display: "flex", gap: "8px" }}>
                <FocusInput
                  type="password"
                  value={tokenInput}
                  onChange={(e) => setTokenInput(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter") setToken(); }}
                  placeholder="Paste operator token…"
                  aria-label="Operator token"
                  autoComplete="off"
                  focusStyle={{ borderColor: "var(--ink-muted)" }}
                  style={{ flex: 1, minWidth: 0, padding: "9px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}
                />
                <HoverButton onClick={setToken} disabled={!tokenInput.trim()} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "9px 14px", border: "none", cursor: tokenInput.trim() ? "pointer" : "not-allowed", background: tokenInput.trim() ? "var(--ink)" : "var(--ink-faint)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>Set</HoverButton>
              </div>
            </div>
          </Section>
          <Section title="Instance">
            <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
              <SettingRow label="Host"><span style={{ fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)" }}>{API_BASE}</span></SettingRow>
              <SettingRow label="Health">
                {health.status === "loading" && <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Loading…</span>}
                {health.status === "error" && <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>Unreachable</span>}
                {health.status === "ready" && (
                  <span style={{ display: "flex", alignItems: "center", gap: "8px", fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)" }}>
                    <span style={{ width: "8px", height: "8px", background: health.data.ok ? "var(--good)" : "var(--bad)" }} />
                    {health.data.ok ? "ok" : "degraded"} · {health.data.agents} agent{health.data.agents === 1 ? "" : "s"}
                  </span>
                )}
              </SettingRow>
              {/* The DB's migration version (#145). Named here so a
                  "degraded" host says WHY — schema drift is otherwise
                  invisible without reading the host's logs. */}
              {health.status === "ready" && health.data.schema && (
                <SettingRow label="Schema">
                  <span style={{ display: "flex", alignItems: "center", gap: "8px", fontFamily: MONO, fontSize: "var(--text-sm)", color: "var(--ink)" }}>
                    <span style={{ width: "8px", height: "8px", background: health.data.schema.status === "ok" ? "var(--good)" : "var(--bad)" }} />
                    {health.data.schema.applied ?? "none applied"}
                    {health.data.schema.status !== "ok" && ` · ${health.data.schema.status}`}
                  </span>
                </SettingRow>
              )}
              {health.status === "ready" && health.data.schema && health.data.schema.status !== "ok" && (
                <div style={{ fontSize: "var(--text-base)", color: "var(--bad)" }}>{health.data.schema.detail}</div>
              )}
            </div>
          </Section>
          <Section title="Admin">
            <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
              <HoverButton onClick={() => void reloadRegistryNow()} disabled={reloadBusy} hoverStyle={{ borderColor: "var(--ink-muted)" }} style={{ display: "flex", alignItems: "center", gap: "8px", padding: "10px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: reloadBusy ? "var(--ink-muted)" : "var(--ink)", cursor: reloadBusy ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, textAlign: "left" }}>
                <Icon paths={["M3 2v6h6", "M3 13a9 9 0 1 0 3-7.7L3 8"]} size={13} width={2} />
                {reloadBusy ? "Reloading registry…" : "Reload registry"}
              </HoverButton>
              {reloadResult && reloadResult.ok && (
                <div style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>Registry reloaded — {reloadResult.agents} agent{reloadResult.agents === 1 ? "" : "s"} loaded.</div>
              )}
              {reloadResult && !reloadResult.ok && (
                <div style={{ fontSize: "var(--text-base)", color: "var(--bad)" }}>{reloadResult.text}</div>
              )}
            </div>
          </Section>
          <Section title="Archived modules">
            <div style={{ display: "flex", flexDirection: "column", gap: "9px" }}>
              <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Archived Modules are off the board and their agents are dormant — no watching, no cost. History is preserved; restore anytime.</div>
              <HoverButton onClick={nav.openArchived} hoverStyle={{ borderColor: "var(--ink-muted)" }} style={{ display: "flex", alignItems: "center", gap: "10px", padding: "10px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, textAlign: "left" }}>
                <Icon paths={["M21 8v13H3V8", "M1 3h22v5H1z", "M10 12h4"]} size={14} stroke="var(--ink-muted)" />
                <span style={{ flex: 1 }}>View archived modules{archived.status === "ready" ? ` (${archived.data.length})` : ""}</span>
                <Icon paths={["M5 12h14", "M12 5l7 7-7 7"]} size={14} stroke="var(--ink-muted)" />
              </HoverButton>
            </div>
          </Section>
          <Section title="Operator context">
            <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
              <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Team knowledge EVERY agent sees — domain facts, conventions, guardrails, glossary. It rides every diagnose / propose / converse call, so keep it short. It is readable without a token (like the rest of the cockpit&apos;s read surface) — never paste secrets here; use secret handles.</div>
              {gctx.status === "loading" && <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Loading…</span>}
              {gctx.status === "error" && <span style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>Could not load the global context.</span>}
              {gctx.status === "ready" && (
                <>
                  <textarea value={gctxDraft} onChange={(e) => setGctxDraft(e.target.value)} maxLength={gctx.data.max_chars} aria-label="Global operator context" rows={7} spellCheck={false} style={{ width: "100%", padding: "10px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", fontFamily: MONO, fontSize: "var(--text-xs)", resize: "vertical" }} />
                  <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
                    <HoverButton onClick={() => void saveGlobalContext()} disabled={gctxBusy || gctxDraft === gctx.data.content} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "8px 14px", border: "none", cursor: gctxBusy || gctxDraft === gctx.data.content ? "not-allowed" : "pointer", background: gctxBusy || gctxDraft === gctx.data.content ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600 }}>
                      {gctxBusy ? "Saving…" : "Save context"}
                    </HoverButton>
                    <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: gctxDraft.length >= gctx.data.max_chars ? "var(--ink)" : "var(--ink-muted)" }}>{`${gctxDraft.length} / ${gctx.data.max_chars}`}</span>
                  </div>
                  {gctxResult?.ok && (
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>Context saved — every agent&apos;s next LLM call carries it.</div>
                  )}
                  {gctxResult && !gctxResult.ok && (
                    <div style={{ fontSize: "var(--text-base)", color: "var(--bad)" }}>{gctxResult.text}</div>
                  )}
                </>
              )}
            </div>
          </Section>
        </div>
        <div style={{ padding: "16px 22px", borderTop: "1px solid var(--rule)", display: "flex", alignItems: "center", gap: "12px" }}>
          <HoverButton onClick={clearToken} disabled={!tokenSet} hoverStyle={{ background: "var(--bad-dim)" }} style={{ padding: "9px 14px", background: "none", border: `1px solid ${tokenSet ? "var(--bad)" : "var(--rule-strong)"}`, color: tokenSet ? "var(--bad)" : "var(--ink-muted)", cursor: tokenSet ? "pointer" : "not-allowed", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>Sign out</HoverButton>
          <div style={{ flex: 1 }} />
        </div>
      </div>
    </>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "13px" }}>{title}</div>
      {children}
    </div>
  );
}

function SettingRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "14px", padding: "11px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule)" }}>
      <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{label}</span>
      {children}
    </div>
  );
}
