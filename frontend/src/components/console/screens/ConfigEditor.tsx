"use client";

/** A Module's settings, edited in place. Mounted only while it is open. */

import React, { useState } from "react";
import * as api from "@/lib/api";
import type { AdaptedModuleDetail } from "@/lib/adapt";
import type { PatchModuleInput, Zone as WireZone } from "@/lib/types";
import { useWrites } from "../session";
import { actionError, actionErrorText, MONO, type ActionError } from "../shared";
import { FocusInput, HoverButton, HoverSpan } from "../ui";
import * as D from "../viewmodel";
import type { Nav } from "../nav";

// U-19 — structured compute selection. The verbs whose compute tier the
// operator can override per Module, and each verb's §4.2 default (shown in
// the picker so "default" is never a mystery). "" = use the verb default.
type CfgVerb = "diagnose" | "converse" | "propose";
type CfgTierChoice = "" | "cheap" | "strong";
const CFG_VERBS: readonly CfgVerb[] = ["diagnose", "converse", "propose"] as const;
const CFG_VERB_DEFAULTS: Record<CfgVerb, "cheap" | "strong"> = {
  diagnose: "strong",
  converse: "cheap",
  propose: "strong",
};

const text = (v: unknown) => (typeof v === "string" ? v : "");
const isHosted = (provider: unknown) => provider === "anthropic" || provider === "claude";

function tiersOf(compute: Record<string, unknown>): Record<CfgVerb, CfgTierChoice> {
  const raw = (compute.tiers && typeof compute.tiers === "object" && !Array.isArray(compute.tiers) ? compute.tiers : {}) as Record<string, unknown>;
  const pick = (v: unknown): CfgTierChoice => (v === "cheap" || v === "strong" ? v : "");
  return { diagnose: pick(raw.diagnose), converse: pick(raw.converse), propose: pick(raw.propose) };
}

export default function ConfigEditor({ moduleId, detail: cur, nav, onClose, onSaved }: {
  moduleId: number; detail: AdaptedModuleDetail; nav: Nav; onClose: () => void; onSaved: () => void;
}) {
  // Filled in from the host's row as it was when the editor opened.
  const [composer, setComposer] = useState(cur.mod.composer);
  // An unset zone reads as "red", the most careful. It is only sent if changed.
  const [zone, setZone] = useState<WireZone>(cur.mod.applyZone as WireZone);
  const [secret, setSecret] = useState("");
  const [provider, setProvider] = useState<"ollama" | "anthropic">(isHosted(cur.compute.provider) ? "anthropic" : "ollama");
  const [endpoint, setEndpoint] = useState(text(cur.compute.endpoint));
  const [cheapModel, setCheapModel] = useState(text(cur.compute.cheap_model));
  const [strongModel, setStrongModel] = useState(text(cur.compute.strong_model));
  const [tiers, setTiers] = useState(() => tiersOf(cur.compute));
  const [error, setError] = useState<ActionError | null>(null);
  const [archiveConfirm, setArchiveConfirm] = useState(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const { busy, run } = useWrites();
  const saving = busy(`config:${moduleId}`);
  const archiving = busy(`archive:${moduleId}`);

  /** Only what changed. */
  const changes = (): PatchModuleInput => {
    const body: PatchModuleInput = {};
    const name = composer.trim();
    if (name && name !== cur.mod.composer) body.composer_name = name;
    if (zone !== cur.mod.applyZone) body.apply_zone = zone;
    // The wire never exposes the current secret handle, so the field is
    // write-only: blank = keep whatever is set now.
    if (secret.trim()) body.secret_handle = secret.trim();
    // Compose compute_config from the structured control. Start from the
    // current server config so keys this control doesn't own survive a save.
    const prevCompute = cur.compute;
    const nextCompute: Record<string, unknown> = { ...prevCompute };
    const prevProvider = typeof prevCompute.provider === "string" ? prevCompute.provider : null;
    const prevIsHosted = isHosted(prevProvider);
    if (prevProvider !== null && (provider === "anthropic") === prevIsHosted) {
      // Same choice the row already expresses (incl. the "claude" alias) —
      // keep the stored spelling so an untouched provider never reads as a change.
      nextCompute.provider = prevProvider;
    } else if (provider === "anthropic") {
      nextCompute.provider = "anthropic";
    } else if (prevProvider !== null) {
      nextCompute.provider = "ollama";
    } // else: local Ollama is the implied default — leave the key absent.
    const setOrDrop = (key: string, raw: string) => {
      const v = raw.trim();
      if (v) nextCompute[key] = v;
      else delete nextCompute[key];
    };
    // The endpoint is an Ollama concern (local vs offboard box, DESIGN §4.2);
    // when hosted is selected the field is hidden and left untouched so a
    // round-trip back to Ollama keeps it.
    if (provider === "ollama") setOrDrop("endpoint", endpoint);
    setOrDrop("cheap_model", cheapModel);
    setOrDrop("strong_model", strongModel);
    const tierOverrides: Record<string, string> = {};
    for (const verb of CFG_VERBS) {
      if (tiers[verb]) tierOverrides[verb] = tiers[verb];
    }
    if (Object.keys(tierOverrides).length > 0) nextCompute.tiers = tierOverrides;
    else delete nextCompute.tiers;
    if (JSON.stringify(nextCompute) !== JSON.stringify(prevCompute)) {
      body.compute_config = nextCompute;
    }
    return body;
  };

  const save = () => run(`config:${moduleId}`, async () => {
    const body = changes();
    if (Object.keys(body).length === 0) return onClose();
    setError(null);
    try {
      await api.patchModule(moduleId, body);
      onSaved();
      onClose();
    } catch (err) {
      setError(actionError(err, "Could not update the module"));
    }
  });

  const archive = () => run(`archive:${moduleId}`, async () => {
    setArchiveError(null);
    try {
      await api.archiveModule(moduleId);
      nav.go("fleet");
    } catch (err) {
      setArchiveError(actionErrorText(err));
    }
  });

  return (
    <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "14px" }}>
      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>Module configuration</div>
      <div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
          <FocusInput value={composer} onChange={(e) => setComposer(e.target.value)} placeholder="Agent name (composer)" aria-label="Composer name" title="The operator agent's name — a composer, e.g. Bach. You converse with the module by this name." focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
          <FocusInput value={secret} onChange={(e) => setSecret(e.target.value)} placeholder="Secret handle — blank to keep current" aria-label="Secret handle" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
        </div>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "6px" }}>The <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>composer</strong> is this module&apos;s operator agent — the name you converse with (Bach, Chopin…). Rename it here anytime.</div>
      </div>
      <div>
        <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "8px" }}>Apply zone — the Module&apos;s autonomy ceiling</div>
        <div style={{ display: "flex", gap: "8px" }}>
          {(["green", "yellow", "red"] as const).map((z) => {
            const zm = D.zoneMeta(z);
            const active = zone === z;
            return (
              <HoverButton key={z} onClick={() => setZone(z)} aria-label={`Set apply zone ${z}`} hoverStyle={{ borderColor: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                <span style={{ width: "8px", height: "8px", background: zm.c }} />{zm.label}
              </HoverButton>
            );
          })}
        </div>
        {zone === "green" && (
          <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink)", marginTop: "8px" }}>Green is the trust boundary: the agent may auto-apply green-impact fixes to this runnable. Impact can only pull autonomy down, never up.</div>
        )}
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
        <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Compute — where this agent&apos;s LLM calls run</div>
        <div style={{ display: "flex", gap: "8px" }}>
          {([["ollama", "Local Ollama"], ["anthropic", "Hosted Claude"]] as const).map(([p, label]) => {
            const active = provider === p;
            return (
              <HoverButton key={p} onClick={() => setProvider(p)} aria-label={`Use ${label.toLowerCase()}`} hoverStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                {label}
              </HoverButton>
            );
          })}
        </div>
        {provider === "ollama" && (
          <FocusInput value={endpoint} onChange={(e) => setEndpoint(e.target.value)} placeholder="Ollama endpoint — blank for the local default" aria-label="Ollama endpoint" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
        )}
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
          <FocusInput value={cheapModel} onChange={(e) => setCheapModel(e.target.value)} placeholder="Cheap-tier model — blank for provider default" aria-label="Cheap tier model" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
          <FocusInput value={strongModel} onChange={(e) => setStrongModel(e.target.value)} placeholder="Strong-tier model — blank for provider default" aria-label="Strong tier model" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
        </div>
        <div style={{ display: "flex", gap: "10px", flexWrap: "wrap" }}>
          {CFG_VERBS.map((verb) => (
            <label key={verb} style={{ display: "flex", alignItems: "center", gap: "7px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>
              {verb}
              <select value={tiers[verb]} onChange={(e) => setTiers((t) => ({ ...t, [verb]: e.target.value as CfgTierChoice }))} aria-label={`Tier for ${verb}`} style={{ padding: "6px 8px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>
                <option value="">default ({CFG_VERB_DEFAULTS[verb]})</option>
                <option value="cheap">cheap</option>
                <option value="strong">strong</option>
              </select>
            </label>
          ))}
        </div>
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: "12px", borderTop: "1px solid var(--rule)", paddingTop: "14px" }}>
        <HoverButton onClick={() => void save()} disabled={saving} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "9px 16px", border: "none", cursor: saving ? "not-allowed" : "pointer", background: saving ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
          {saving ? "Saving…" : "Save changes"}
        </HoverButton>
        <HoverButton onClick={onClose} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
        <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Only changed fields are sent; the agent picks them up on its next action.</span>
        <div style={{ flex: 1 }} />
        {!archiveConfirm ? (
          <HoverButton onClick={() => { setArchiveConfirm(true); setArchiveError(null); }} hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Archive module</HoverButton>
        ) : (
          <div style={{ display: "flex", alignItems: "center", gap: "9px" }}>
            <span style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>Agent goes dormant. Restore anytime in Settings.</span>
            <HoverButton onClick={() => void archive()} disabled={archiving} hoverStyle={{ background: "var(--warn)" }} style={{ padding: "9px 14px", border: "none", cursor: archiving ? "not-allowed" : "pointer", background: archiving ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>{archiving ? "Archiving…" : "Confirm archive"}</HoverButton>
            <HoverButton onClick={() => setArchiveConfirm(false)} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
          </div>
        )}
      </div>
      {archiveError && (
        <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{archiveError}</div>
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
  );
}
