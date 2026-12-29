"use client";

/** The look and the copy that more than one console screen uses. */

import React from "react";
import * as api from "@/lib/api";
import { HoverButton } from "./ui";
import { describeError } from "./screen-data";

export const MONO = "var(--font-console)";
/** Headings: Fraunces with its axes pinned (see console.css). */
export const DISPLAY: React.CSSProperties = {
  fontFamily: "var(--font-display)", fontVariationSettings: "var(--font-display-axes)",
  fontWeight: 600, letterSpacing: "var(--tracking-display)", wordSpacing: "0.12em", lineHeight: 1.15,
};
/** The colour of an element's square state mark (`.mc-mark` in console.css).
 * State is carried by the mark and the word; the word itself stays ink, since
 * green and amber text is too faint to read on white. */
export const mark = (c: string) => ({ "--mark": c }) as React.CSSProperties;

/** A failed write. `auth` marks a missing operator token, which gets its own
 * copy and a way to Settings. */
export interface ActionError { text: string; auth: boolean }

/** The one copy shown when a write is refused for a missing operator token. */
export const OPERATOR_TOKEN_REQUIRED =
  "Operator token required — set an operator token to perform this action.";
/** Same refusal, on surfaces where pointing at the Settings hotkey fits. */
export const OPERATOR_TOKEN_REQUIRED_SETTINGS =
  "Operator token required — set it in Settings (KS).";

/**
 * Operator-facing text for a failed write action. A gated 401 gets the
 * token copy; anything else the client typed carries its own reason; a
 * non-`ApiError` throw (network failure) falls back to the generic description.
 */
export function actionErrorText(err: unknown): string {
  if (err instanceof api.OperatorAuthRequiredError) return OPERATOR_TOKEN_REQUIRED;
  if (err instanceof api.ApiError) return err.reason;
  return describeError(err);
}

/** The same for an inline form, where a link to Settings sits beside it. */
export function actionError(err: unknown, fallback: string): ActionError {
  if (err instanceof api.OperatorAuthRequiredError) {
    return { text: OPERATOR_TOKEN_REQUIRED_SETTINGS, auth: true };
  }
  return { text: err instanceof api.ApiError ? err.reason : fallback, auth: false };
}

/**
 * Shared loading / error / empty placeholder for a screen's data region.
 * Minimal, on-theme with the rest of the console — not a redesign.
 */
export function ScreenMessage({ tone, title, detail, onRetry, action }: { tone: "loading" | "error" | "empty"; title: string; detail?: string; onRetry?: () => void; action?: React.ReactNode }) {
  const color = tone === "error" ? "var(--bad)" : tone === "empty" ? "var(--ink)" : "var(--ink-muted)";
  const border = tone === "error" ? "var(--bad)" : "var(--rule)";
  return (
    <div role={tone === "error" ? "alert" : "status"} style={{ maxWidth: "560px", margin: "48px auto", textAlign: "center", padding: "36px 24px", border: `1px solid ${border}`, background: "var(--ground-raised)" }}>
      <div style={{ ...DISPLAY, fontSize: "var(--text-lg)", color }}>{title}</div>
      {detail && <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "10px", lineHeight: 1.5, ...(tone === "error" ? { fontFamily: MONO, fontSize: "var(--text-xs)" } : {}) }}>{detail}</div>}
      {onRetry && (
        <HoverButton onClick={onRetry} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ marginTop: "16px", padding: "8px 16px", border: "1px solid var(--rule-strong)", background: "transparent", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>Retry</HoverButton>
      )}
      {action}
    </div>
  );
}
