/**
 * View-model shapes + pure render helpers for the Maestro operator console.
 *
 * The shapes (`Mod`, `Prop`, `EventItem`, `DlqItem`) were ported from the
 * Claude Design source "Maestro Console.dc.html" (project 1a7e403b), which is
 * why they are display-oriented rather than wire-shaped: `MaestroConsole.tsx`
 * renders these directly. Every value of these four shapes comes from the live
 * host: wire rows (`@/lib/types`) mapped onto them by `@/lib/adapt`. The
 * design's prototype fixtures are gone.
 *
 * Everything here is pure: no fetching, no React, no module-level state.
 */

export type Zone = "green" | "yellow" | "red" | "offline";

export interface Mod {
  id: string;
  name: string;
  composer: string;
  runnable: string;
  /** Engine adapter this Module runs on (e.g. "windmill") — U-16 filter/context. */
  engine: string;
  /** Engine workspace override — null means the host's env default (U-13a). */
  workspace: string | null;
  applyZone: Zone;
  status: Zone;
  agentLoaded: boolean;
  pending: number;
  prop: string | null;
  last: string;
  updated: string;
}

export type DiffKind = "hunk" | "ctx" | "add" | "del";
export type DiffRow = [DiffKind, string];

export interface Prop {
  id: string;
  moduleId: string;
  module: string;
  composer: string;
  runnable: string;
  base: string;
  confidence: number;
  impact: Zone;
  /** Zone the Apply gate will enforce — SERVER-computed (U-15), never
   * recomputed client-side. */
  effective: Zone;
  /** SERVER-computed (#144): this red means "the agent could not read the
   * source, so there was nothing to assess", not "this change is risky".
   * Changes only how the verdict READS — `effective` is red either way. */
  unassessable: boolean;
  status: string;
  created: string;
  reasons: string[];
  rationale: string;
  diff: DiffRow[];
  src: string;
}

export interface EventItem {
  mod?: string;
  kind: string;
  summary: string;
  meta: string;
  t: string;
}

export interface DlqItem {
  id: string;
  engine: string;
  runnable: string;
  job: string;
  status: string;
  attempts: number;
  error: string;
  next: string;
}

// ---- meta helpers ----
/** `c` colours marks, bars and borders; `fg` is the readable text colour for the
 * same state (green and amber are too faint for words on a light ground). */
export interface ZoneMeta { c: string; fg: string; soft: string; bd: string; label: string; sub: string }

export function zoneMeta(z: Zone | string): ZoneMeta {
  const M: Record<string, ZoneMeta> = {
    green: { c: "var(--good)", fg: "var(--ink)", soft: "var(--ground-raised)", bd: "var(--good)", label: "Green", sub: "Autonomous" },
    yellow: { c: "var(--warn)", fg: "var(--ink)", soft: "var(--ground-raised)", bd: "var(--warn)", label: "Yellow", sub: "Approval required" },
    red: { c: "var(--bad)", fg: "var(--bad)", soft: "var(--ground-raised)", bd: "var(--bad)", label: "Red", sub: "Blocked" },
    offline: { c: "var(--ink-faint)", fg: "var(--ink-muted)", soft: "var(--ground-raised)", bd: "var(--ink-faint)", label: "Offline", sub: "No agent" },
  };
  return M[z] || M.offline;
}

/**
 * The verdict styling for a proposal the agent could not assess (#144).
 *
 * NOT a zone — it never enters the zone math, and the change it describes is
 * still gated at red. It is a fourth *appearance* for the one case where red
 * means "I had nothing to look at": grey rather than danger-red, because
 * nothing about the change has been found risky. `zoneMeta`-shaped so the
 * verdict panel can swap it in wherever a `ZoneMeta` is expected.
 */
export const UNASSESSABLE_META: ZoneMeta = {
  c: "var(--ink-muted)",
  fg: "var(--ink)",
  soft: "var(--ground-sunken)",
  bd: "var(--rule-strong)",
  label: "Unassessable",
  sub: "Could not be assessed",
};

/** Struck-through eye — "the agent could not see this change". Reads as
 * blindness, deliberately NOT as the danger glyph a red verdict carries. */
export const UNASSESSABLE_ICON = [
  "M9.88 9.88a3 3 0 1 0 4.24 4.24",
  "M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68",
  "M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61",
  "m2 2 20 20",
];

/** The verdict styling a proposal should render with: `unassessable` overrides
 * the effective zone's, so a fail-safe never reads as a risk finding. */
export function verdictMeta(effective: Zone | string, unassessable: boolean): ZoneMeta {
  return unassessable ? UNASSESSABLE_META : zoneMeta(effective);
}

/** The operator-decision banner for a proposal the Apply gate blocks. */
export interface BlockedBanner {
  c: string; bd: string; bg: string; btnBg: string; btnFg: string;
  icon: string[]; title: string; body: string;
}

/**
 * Apply is blocked either way; this says WHICH FACT blocked it (#144).
 *
 * "I assessed this and it is risky" is a finding about the change. "I could
 * not assess this" is a finding about the agent's view of it — a fail-safe
 * firing, with nothing said about the change at all. Rendering them alike is
 * what made a working fail-safe read as the agent proposing something
 * dangerous. The affordance is identical (Apply disabled, Dismiss offered);
 * only the colour, glyph and words differ.
 */
export function blockedBanner(unassessable: boolean): BlockedBanner {
  if (!unassessable) {
    return {
      c: "var(--bad)", bd: "var(--bad)", bg: "var(--ground-raised)",
      btnBg: "var(--ground-sunken)", btnFg: "var(--ink-muted)",
      icon: ["M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Z", "m15 9-6 6M9 9l6 6"],
      title: "Blocked — red zone",
      body: "This change cannot be auto-applied. It must be executed by a human, by hand, outside Maestro.",
    };
  }
  return {
    c: UNASSESSABLE_META.c, bd: UNASSESSABLE_META.bd, bg: UNASSESSABLE_META.soft,
    btnBg: "var(--ground-sunken)", btnFg: "var(--ink-muted)",
    icon: UNASSESSABLE_ICON,
    title: "Blocked — nothing to assess",
    body: "The agent had nothing to classify — see what stopped the assessment above. This is the fail-safe working, not a risk finding: nothing here says the change is dangerous. Once the change can be read and diffed, a fresh proposal is classified normally.",
  };
}

export function statusLabel(s: Zone | string): string {
  return ({ green: "Healthy", yellow: "Awaiting approval", red: "Needs attention", offline: "Agent offline" } as Record<string, string>)[s];
}

// (The client-side `rank`/`stricter` zone math was removed in U-15 — the
// effective zone is SERVER-computed on every proposal payload and the console
// only renders it.)

// ---- diff syntax highlighting ----
export interface Seg { color: string; v: string }
export interface BuiltLine { k: DiffKind | "src"; a: number | ""; b: number | ""; sign: string; bg: string; signColor: string; segs: Seg[] }

function segColor(t: string): string {
  return (({ com: "var(--ink-muted)", str: "var(--ink-muted)", kw: "var(--ink)", num: "var(--ink)", fn: "var(--ink)", ident: "var(--ink)", ws: "var(--ink)", punct: "var(--ink-muted)" }) as Record<string, string>)[t] || "var(--ink)";
}

export function tokenize(line: string): Seg[] {
  const out: Seg[] = [];
  const re = /(\/\/.*$|--.*$|#.*$)|(`[^`]*`|'[^']*'|"[^"]*")|\b(const|let|var|function|return|if|else|for|while|await|async|import|from|export|new|throw|try|catch|continue|typeof|of|in|null|undefined|true|false|class|extends|interface|type|DROP|TABLE|CREATE|SELECT|FROM|TRUNCATE|AS|INSERT|INTO|WHERE)\b|\b(\d+(?:\.\d+)?)\b|([A-Za-z_$][A-Za-z0-9_$]*)(?=\s*\()|([A-Za-z_$][A-Za-z0-9_$]*)|(\s+)|([^\w\s])/g;
  let m: RegExpExecArray | null;
  let guard = 0;
  while ((m = re.exec(line)) && guard++ < 400) {
    if (m[0] === "") { re.lastIndex++; continue; }
    const t = m[1] ? "com" : m[2] ? "str" : m[3] ? "kw" : m[4] ? "num" : m[5] ? "fn" : m[6] ? "ident" : m[7] ? "ws" : "punct";
    out.push({ color: segColor(t), v: m[0] });
  }
  return out;
}

export interface BuiltDiff { lines: BuiltLine[]; add: number; del: number }

export function buildDiff(raw: DiffRow[], hunkOld: number, hunkNew: number): BuiltDiff {
  let a = hunkOld, b = hunkNew, add = 0, del = 0;
  const lines: BuiltLine[] = raw.map((row) => {
    const [k, text] = row;
    let an: number | "" = "", bn: number | "" = "", sign = "", bg = "transparent", signColor = "var(--ink-faint)";
    if (k === "hunk") { bg = "var(--ground-sunken)"; }
    else if (k === "add") { bn = b++; sign = "+"; bg = "var(--good-dim)"; signColor = "var(--ink)"; add++; }
    else if (k === "del") { an = a++; sign = "−"; bg = "var(--bad-dim)"; signColor = "var(--bad)"; del++; }
    else { an = a++; bn = b++; }
    const segs = k === "hunk" ? [{ color: "var(--ink-muted)", v: text }] : tokenize(text);
    return { k, a: an, b: bn, sign, bg, signColor, segs };
  });
  return { lines, add, del };
}

export function srcLines(src: string): BuiltLine[] {
  return src.split("\n").map((t, i) => ({ k: "src" as const, a: i + 1, b: i + 1, sign: "", bg: "transparent", signColor: "var(--ink-faint)", segs: tokenize(t) }));
}

/** Event-kind icon colour + SVG path (timeline). */
export const KIND_META: Record<string, { c: string; path: string }> = {
  failure: { c: "var(--bad)", path: "m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z" },
  diagnosis: { c: "var(--ink-muted)", path: "M22 12h-4l-3 9L9 3l-3 9H2" },
  proposal: { c: "var(--warn)", path: "M12 20h9 M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z" },
  conversation: { c: "var(--ink-muted)", path: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" },
  apply: { c: "var(--good)", path: "M20 6 9 17l-5-5" },
  rollback: { c: "var(--ink-muted)", path: "M3 2v6h6 M3 13a9 9 0 1 0 3-7.7L3 8" },
  health: { c: "var(--good)", path: "M22 12h-4l-3 9L9 3l-3 9H2" },
};
