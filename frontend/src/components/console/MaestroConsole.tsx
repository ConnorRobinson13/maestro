"use client";

/**
 * Maestro operator console — a faithful React port of the Claude Design source
 * "Maestro Console.dc.html" (project 1a7e403b). Four screens (fleet / module /
 * proposal / dlq), a settings drawer, a full-screen converse, the green/yellow/
 * red governance state machine, a syntax-highlighted diff, and keyboard nav
 * (Esc to dismiss, g→f fleet, g→d dlq).
 *
 * The console is inline-styled (not Tailwind). Every colour, face and size is
 * a token from ./console.css, which holds the "Connor Robinson" design system
 * values: light ground, hairlines, square corners, no shadows. Crimson means
 * negative, failed or destructive, and nothing else. Data is fetched live from the Maestro host (@/lib/api) and
 * mapped onto the design's view-model shapes via @/lib/adapt; ./viewmodel
 * supplies those shapes plus the pure presentational helpers (zoneMeta,
 * buildDiff, KIND_META, ...). ./screen-data owns each screen's fetch, guard
 * and store, so a response that lands late can never clobber the screen the
 * operator is now on; ./event-routing owns what an incoming live delta asks
 * those screens to refresh, so this file holds no event-type switch.
 */

import "./console.css";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FocusInput, HoverButton, HoverSpan, Icon, RoninMark, RoninMarkMasthead } from "./ui";
import { Tour, COCKPIT_TOUR } from "./Tour";
import { RichText } from "./richtext";
import CostPanel from "./CostPanel";
import ConwayBackdrop from "./Backdrop";
import * as D from "./viewmodel";
import * as api from "@/lib/api";
import { API_BASE } from "@/lib/config";
import {
  adaptApplyOutcome,
  adaptFailureRow,
  adaptModuleDetail,
  adaptModuleSummary,
  adaptProposalDetail,
  extractHunkStart,
  failureOutcomeLabel,
  formatRelativeTime,
  fromDlqId,
  fromModuleId,
  fromProposalId,
  REJECTED_OUTCOME,
  toModuleId,
  toProposalId,
  type ActionOutcomeView,
  type AdaptedModuleDetail,
  type FailureOutcome,
  type ProposalModuleContext,
} from "@/lib/adapt";
import { describeError, screenKey as K, useScreenData, type Load, type ScreenSource } from "./screen-data";
import { useEventRouter } from "./event-routing";
import { useMaestroEvents, type ConnectionState } from "@/lib/useMaestroEvents";
import type { GlobalContextRow, MemoryRow, ModuleSummary, PatchModuleInput, ProposalRow, RunnableRow, Zone as WireZone } from "@/lib/types";

type Screen = "fleet" | "module" | "proposal" | "dlq" | "onboard" | "archived" | "cost";
type Confirm = null | "approve" | "rollback" | "force";
/** Row-scoped write-action failure (DLQ replay) — `auth` distinguishes the
 * 401 operator-token-required treatment from a generic action failure, since
 * the two get different copy/emphasis in the row-scoped error line. */
interface RowError { text: string; auth: boolean }
/** A single Converse turn. `invoked` mirrors `ConverseResult.invoked` — a
 * non-null value means the agent actually ran the runnable this turn, and is
 * rendered as a distinct marker under the reply. `zone` is the governance
 * zone the verb ran under (U-17: surfaced inline on the invoke marker).
 * `invokeAllowed` records whether the turn PERMITTED invoking, so read-only
 * turns are explained rather than silent. `error` marks a chat-level (not
 * row-scoped) failure bubble with a retry affordance. `sid` (stream id) tags a
 * freshly-arrived live agent reply so it can be typewriter-revealed exactly
 * once; rehydrated history carries no `sid` and renders instantly. */
interface ChatMsg { role: string; text: string; invoked?: boolean; zone?: WireZone; invokeAllowed?: boolean; error?: boolean; retryText?: string; sid?: number }

/** The greeting a module's converse thread starts from. A module with no
 * in-session messages yet shows exactly this — never another module's thread.
 * Read-only: appends always build a fresh array, never mutate this. */
const CHAT_SEED: ChatMsg[] = [
  { role: "agent", text: "I'm this module's operator agent. Ask me about its runs, failures, or any proposal I've drafted." },
];

/** Console-facing connection-state label — collapses the hook's raw
 * "connecting"/"open"/"closed" into the three states the masthead indicator
 * shows. "offline" is reserved for "never successfully connected yet" (the
 * very first connect attempt, or a hard `enabled=false`); once we've been
 * live at least once, subsequent "connecting"/"closed" ticks read as
 * "reconnecting" rather than flapping back to "offline". */
type WsIndicator = "live" | "reconnecting" | "offline";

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

const MONO = "var(--font-console)";
/** Headings: Fraunces with its axes pinned (see console.css). */
const DISPLAY: React.CSSProperties = {
  fontFamily: "var(--font-display)", fontVariationSettings: "var(--font-display-axes)",
  fontWeight: 600, letterSpacing: "var(--tracking-display)", wordSpacing: "0.12em", lineHeight: 1.15,
};
/** The colour of an element's square state mark (`.mc-mark` in console.css).
 * State is carried by the mark and the word; the word itself stays ink, since
 * green and amber text is too faint to read on white. */
const mark = (c: string) => ({ "--mark": c }) as React.CSSProperties;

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

/** The one copy shown when a write is refused for a missing operator token. */
const OPERATOR_TOKEN_REQUIRED =
  "Operator token required — set an operator token to perform this action.";
/** Same refusal, on surfaces where pointing at the Settings hotkey fits. */
const OPERATOR_TOKEN_REQUIRED_SETTINGS =
  "Operator token required — set it in Settings (KS).";

/**
 * Operator-facing text for a failed write action. A gated 401 gets the
 * token copy; anything else the client typed carries its own reason; a
 * non-`ApiError` throw (network failure) falls back to the generic description.
 */
function actionErrorText(err: unknown): string {
  if (err instanceof api.OperatorAuthRequiredError) return OPERATOR_TOKEN_REQUIRED;
  if (err instanceof api.ApiError) return err.reason;
  return describeError(err);
}

export default function MaestroConsole() {
  const [screen, setScreen] = useState<Screen>("fleet");
  const [moduleId, setModuleId] = useState<number | null>(null);
  const [proposalId, setProposalId] = useState<number | null>(null);
  const [ptab, setPtab] = useState<"diff" | "src">("diff");
  const [openGroups, setOpenGroups] = useState<Record<string, boolean>>({ red: true, yellow: true, green: false, offline: false });
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [forceText, setForceText] = useState("");
  const [reviewed, setReviewed] = useState(false);
  // ---- the outcome banner: what the operator's LAST ACTION in this visit did
  // to the proposal they are looking at.
  //
  // It is deliberately NOT a second copy of proposal status. The server row
  // (`prop.status`) is the truth for what state a proposal is in; this holds
  // only what that row cannot say — the human reason, the new version and
  // snapshot ids a write returned, and the two client-only failures
  // ("auth_required", "error") that never reached the server at all. It is
  // allowed to LEAD the server row, because the refetch behind a write can lag
  // or fail and the operator must still see what their click did.
  //
  // Staleness is structural rather than remembered: the slot carries the
  // proposal it belongs to and is only read for the proposal on screen, and
  // opening a proposal starts from server truth (see `openProposal`). So no
  // write path has to remember to clear it — a decision made about another
  // proposal, or on an earlier visit to this one, can never render.
  const [outcome, setOutcome] = useState<{ pid: number; view: ActionOutcomeView } | null>(null);
  /** Show the banner for a proposal, or clear it with `null` — both scoped to
   * that proposal, so neither can speak for another one. */
  const showOutcome = useCallback((pid: number, view: ActionOutcomeView | null) => {
    setOutcome((cur) => (view !== null ? { pid, view } : cur?.pid === pid ? null : cur));
  }, []);
  // Populated when a plain rollback 409s (drift conflict) — surfaced inside
  // the force-rollback confirmation UI so the operator sees *why* force is
  // being offered, not just a generic warning.
  const [forceReason, setForceReason] = useState<string | null>(null);
  // Disables the in-flight action's buttons so a slow request can't be fired
  // twice; scoped to a single proposal since only one is ever open at once.
  const [actionBusy, setActionBusy] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [notifyRed, setNotifyRed] = useState(true);
  const [confirmYellow, setConfirmYellow] = useState(true);
  // ---- settings drawer: operator token entry + live host info (U-12) ----
  // `tokenSet` mirrors whether a token currently lives in the client's
  // localStorage-backed store WITHOUT ever holding/rendering the token value
  // itself — the drawer only ever shows "set" / "not set".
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
  // ---- archived modules (feature #6): the Settings "Archived" list. Fetched
  // while the drawer is open, same convention as health/gctx. Per-row busy so
  // one unarchive can't block another. ----
  const [archived, setArchived] = useState<Load<ModuleSummary[]>>({ status: "loading" });
  const [unarchiveBusy, setUnarchiveBusy] = useState<Record<number, boolean>>({});
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveConfirm, setArchiveConfirm] = useState(false);
  // Two separate error slots so a module-detail archive failure and a Settings
  // unarchive failure never bleed onto each other's surface.
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [unarchiveError, setUnarchiveError] = useState<string | null>(null);
  // Free-text filter for the dedicated Archived-modules screen (name / composer
  // / runnable) — the list can grow large, so it gets its own searchable page.
  const [archivedQuery, setArchivedQuery] = useState("");
  const [chatExpanded, setChatExpanded] = useState(false);
  // First-run guided tour. Auto-opens once (localStorage-gated, via a lazy
  // initializer as `tokenSet` above does). Since this value gates a rendered
  // overlay, a first-ever visit re-renders the subtree once after hydration
  // (benign, first-visit only) — the overlay never renders server-side.
  // Reopen anytime from the masthead "?".
  const TOUR_SEEN_KEY = "maestro.tourSeen";
  const [tourOpen, setTourOpen] = useState(() =>
    typeof window !== "undefined" && !window.localStorage.getItem(TOUR_SEEN_KEY),
  );
  const closeTour = () => {
    setTourOpen(false);
    if (typeof window !== "undefined") window.localStorage.setItem(TOUR_SEEN_KEY, "1");
  };
  // Converse threads are PER-MODULE (keyed by module id) so switching modules
  // never bleeds one module's conversation into another's. In-session only —
  // cross-reload persistence + rich formatting are Phase C (U-17). `chat` below
  // is the current module's thread, derived from this map.
  const [chatByModule, setChatByModule] = useState<Record<number, ChatMsg[]>>({});
  const chat = moduleId != null ? (chatByModule[moduleId] ?? CHAT_SEED) : CHAT_SEED;
  const [chatInput, setChatInput] = useState("");
  // Governance surface: OFF by default — the agent replies read-only unless
  // the operator explicitly opts a turn into letting it invoke the runnable.
  const [allowInvoke, setAllowInvoke] = useState(false);
  const [chatPending, setChatPending] = useState(false);
  // Typewriter reveal: `streamKey` names the single agent reply currently being
  // revealed (matched against a message's `sid`); it's cleared when the reveal
  // finishes so a remount (module switch, chat expand) shows the reply whole.
  const [streamKey, setStreamKey] = useState<number | null>(null);
  const streamSeq = useRef(0);
  const clearStream = useCallback(() => setStreamKey(null), []);

  // ---- DLQ replay: per-row busy + error state (a row's action must not
  // crash the screen or block other rows) ----
  const [dlqBusy, setDlqBusy] = useState<Record<string, boolean>>({});
  const [dlqRowError, setDlqRowError] = useState<Record<string, RowError>>({});

  // ---- onboarding / module creation (U-13b) ----
  // Workspace: blank = the host's global env default (sent as null).
  const [obWorkspace, setObWorkspace] = useState("");
  // null = discovery not requested yet (the list panel shows a prompt).
  const [obRunnables, setObRunnables] = useState<Load<RunnableRow[]> | null>(null);
  // Selected runnable refs. One → the classic single-config create (custom
  // name/composer); several → bulk onboard (each auto-named + auto-composer,
  // sharing the chosen zone/secret).
  const [obSelected, setObSelected] = useState<string[]>([]);
  // Bulk-onboard progress/result: {created, failures} once a batch has run.
  const [obBatch, setObBatch] = useState<{ created: number; total: number; failures: { ref: string; text: string }[] } | null>(null);
  const [obName, setObName] = useState("");
  const [obComposer, setObComposer] = useState("");
  const [obZone, setObZone] = useState<WireZone>("yellow");
  const [obSecret, setObSecret] = useState("");
  const [obBusy, setObBusy] = useState(false);
  const [obError, setObError] = useState<RowError | null>(null);

  // ---- module detail: memory panel + inline config editing (U-14) ----
  const [memQuery, setMemQuery] = useState("");
  // The query the panel is actually SHOWING (vs. the one being typed) — part
  // of the memory slot's identity, so a search is a re-key, not a second fetch
  // body. "" = the recent-items view the panel opens on.
  const [memApplied, setMemApplied] = useState("");
  const [cfgOpen, setCfgOpen] = useState(false);
  const [cfgComposer, setCfgComposer] = useState("");
  const [cfgZone, setCfgZone] = useState<WireZone>("yellow");
  const [cfgSecret, setCfgSecret] = useState("");
  // Structured compute selection (U-19): provider + endpoint + per-tier models
  // + per-verb tier overrides, composed into `compute_config` on save. Keys
  // this control doesn't own (e.g. a legacy `model`) are preserved verbatim.
  const [cfgProvider, setCfgProvider] = useState<"ollama" | "anthropic">("ollama");
  const [cfgEndpoint, setCfgEndpoint] = useState("");
  const [cfgCheapModel, setCfgCheapModel] = useState("");
  const [cfgStrongModel, setCfgStrongModel] = useState("");
  const [cfgTiers, setCfgTiers] = useState<Record<CfgVerb, CfgTierChoice>>({ diagnose: "", converse: "", propose: "" });
  const [cfgBusy, setCfgBusy] = useState(false);
  const [cfgError, setCfgError] = useState<RowError | null>(null);

  // ---- module detail: rejected-proposal ledger (U-15 undo-reject) ----
  // Collapsed until expanded, then lazily fetched. Nothing an agent proposes
  // is destroyed — this panel lists the rejected history and can walk entries
  // back to pending via POST /proposals/{id}/reopen.
  const [ledgerOpen, setLedgerOpen] = useState(false);
  const [ledgerBusy, setLedgerBusy] = useState<Record<number, boolean>>({});
  const [ledgerError, setLedgerError] = useState<RowError | null>(null);

  // ---- fleet filter (U-16): ONE general mechanism — slice by any
  // combination of engine / workspace / zone / status. null = dimension off.
  // Workspace uses "" to mean "host default" (a null workspace on the Mod).
  const [fleetFilter, setFleetFilter] = useState<{ engine: string | null; workspace: string | null; zone: WireZone | null; status: D.Zone | null }>({ engine: null, workspace: null, zone: null, status: null });

  // Bumped to re-run the settings-drawer fetch effects below.
  const [reloadTick, setReloadTick] = useState(0);

  // ---- live data: fleet / module detail / proposal detail / dlq ----
  // Each is ONE source — what to fetch plus the identity it is fetched for —
  // handed to `useScreenData`, which owns the fetch, the stale-response guard,
  // and the store (./screen-data). A source is null while its screen isn't
  // showing, so nothing is fetched and nothing late can land.
  const fleetSource = useMemo<ScreenSource<D.Mod[]> | null>(
    () => (screen !== "fleet" ? null : {
      key: K.fleet,
      fetch: async () => (await api.listModules()).map(adaptModuleSummary),
    }),
    [screen],
  );
  const moduleSource = useMemo<ScreenSource<AdaptedModuleDetail> | null>(
    () => (screen !== "module" || moduleId == null ? null : {
      key: K.module(moduleId),
      fetch: async () => adaptModuleDetail(await api.getModule(moduleId)),
    }),
    [screen, moduleId],
  );
  const proposalSource = useMemo<ScreenSource<{ prop: D.Prop; mod: D.Mod }> | null>(
    () => (screen !== "proposal" || proposalId == null ? null : {
      key: K.proposal(proposalId),
      fetch: () => loadProposalWithContext(proposalId),
    }),
    [screen, proposalId],
  );
  const dlqSource = useMemo<ScreenSource<D.DlqItem[]> | null>(
    () => (screen !== "dlq" ? null : {
      key: K.dlq,
      fetch: async () => (await api.listDlq()).map(adaptFailureRow),
    }),
    [screen],
  );
  // Module-detail side panels — same owner, keyed under the module they belong
  // to (the memory panel's applied query is part of its identity; the ledger
  // only has one while it is expanded).
  const memSource = useMemo<ScreenSource<MemoryRow[]> | null>(
    () => (screen !== "module" || moduleId == null ? null : {
      key: K.memory(moduleId, memApplied),
      fetch: () => api.getModuleMemory(moduleId, { ...(memApplied ? { query: memApplied } : {}), limit: 20 }),
    }),
    [screen, moduleId, memApplied],
  );
  const ledgerSource = useMemo<ScreenSource<ProposalRow[]> | null>(
    () => (screen !== "module" || moduleId == null || !ledgerOpen ? null : {
      key: K.ledger(moduleId),
      fetch: () => api.listProposals(moduleId, { status: "rejected", limit: 20 }),
    }),
    [screen, moduleId, ledgerOpen],
  );

  const fleetSlot = useScreenData(fleetSource);
  const moduleSlot = useScreenData(moduleSource);
  const proposalSlot = useScreenData(proposalSource);
  const dlqSlot = useScreenData(dlqSource);
  const memSlot = useScreenData(memSource);
  const ledgerSlot = useScreenData(ledgerSource);
  const fleet = fleetSlot.state;
  const moduleData = moduleSlot.state;
  const proposalData = proposalSlot.state;
  const dlq = dlqSlot.state;
  const memData = memSlot.state;
  const ledger = ledgerSlot.state;

  // ---- live delta stream (WS) ----
  const [wsIndicator, setWsIndicator] = useState<WsIndicator>("offline");
  // True once the socket has opened at least once — flips "connecting"/
  // "closed" ticks from "offline" (initial) to "reconnecting" (transient
  // drop) after that point.
  const everConnectedRef = useRef(false);
  const handleWsState = useCallback((state: ConnectionState) => {
    if (state === "open") {
      everConnectedRef.current = true;
      setWsIndicator("live");
    } else {
      setWsIndicator(everConnectedRef.current ? "reconnecting" : "offline");
    }
  }, []);

  // Loading resets happen here (event handlers), never synchronously inside a
  // useEffect body.
  const retry = () => {
    if (screen === "fleet") fleetSlot.reload();
    else if (screen === "module") { moduleSlot.reload(); setMemQuery(""); setMemApplied(""); memSlot.reload(); }
    else if (screen === "proposal") proposalSlot.reload();
    else if (screen === "dlq") dlqSlot.reload();
    else if (screen === "archived") setArchived({ status: "loading" });
    // Still drives the fetches that don't (yet) go through a screen slot:
    // the settings drawer's health/context/archived, and converse rehydration.
    setReloadTick((t) => t + 1);
  };

  const resetConfirm = () => { setConfirm(null); setForceText(""); setReviewed(false); setForceReason(null); setArchiveConfirm(false); setArchiveError(null); };
  const go = (s: Screen) => {
    resetConfirm();
    if (s === "fleet") fleetSlot.reload();
    if (s === "dlq") dlqSlot.reload();
    setScreen(s);
  };
  const openModule = (id: string) => {
    resetConfirm();
    moduleSlot.reload();
    // Memory, config editor + ledger are per-module — never carry one
    // module's search/edits/history into another's detail screen.
    setMemQuery("");
    setMemApplied("");
    memSlot.reload();
    setCfgOpen(false);
    setCfgError(null);
    setLedgerOpen(false);
    setLedgerBusy({});
    setLedgerError(null);
    setModuleId(fromModuleId(id));
    setScreen("module");
  };
  const openProposal = (id: string) => {
    resetConfirm();
    proposalSlot.reload();
    // Enter on server truth: the banner is this visit's action feedback, so a
    // decision made before the operator navigated away must not greet them.
    setOutcome(null);
    setProposalId(fromProposalId(id));
    setPtab("diff");
    setScreen("proposal");
  };
  /** Open the dedicated Archived-modules screen. Closes the Settings drawer
   * (the entry-point lives there) and clears the search + any stale error. */
  const openArchived = () => {
    resetConfirm();
    setSettingsOpen(false);
    setUnarchiveError(null);
    setArchivedQuery("");
    setArchived({ status: "loading" });
    setScreen("archived");
  };
  /** Enter onboarding with a clean slate — stale selections from a previous
   * visit must never leak into a new create. */
  const openOnboard = () => {
    resetConfirm();
    setObWorkspace("");
    setObRunnables(null);
    setObSelected([]);
    setObName("");
    setObComposer("");
    setObZone("yellow");
    setObSecret("");
    setObBusy(false);
    setObError(null);
    setObBatch(null);
    setScreen("onboard");
  };

  // ---- onboarding actions (U-13b) ----
  /** 401s get the operator-token treatment (same convention as row actions). */
  const onboardError = (err: unknown, fallback: string): RowError => {
    if (err instanceof api.OperatorAuthRequiredError) {
      return { text: OPERATOR_TOKEN_REQUIRED_SETTINGS, auth: true };
    }
    return { text: err instanceof api.ApiError ? err.reason : fallback, auth: false };
  };

  const browseRunnables = async () => {
    // Same double-fire guard as create — covers the Enter-key path, which
    // isn't protected by the button's disabled state.
    if (obRunnables?.status === "loading") return;
    setObSelected([]);
    setObError(null);
    setObBatch(null);
    setObRunnables({ status: "loading" });
    try {
      const rows = await api.listRunnables({
        engine: "windmill",
        workspace: obWorkspace.trim() || undefined,
      });
      setObRunnables({ status: "ready", data: rows });
    } catch (err) {
      // Panel-scoped: the runnables panel is the only place this surfaces —
      // obError is reserved for the create action so a message never doubles.
      setObRunnables({ status: "error", error: onboardError(err, "Could not list runnables").text });
    }
  };

  const createModuleNow = async () => {
    if (obSelected.length === 0 || obBusy) return;
    const workspace = obWorkspace.trim() || null;
    const secret = obSecret.trim() || undefined;

    // SINGLE select → the classic path: honor the custom name/composer and land
    // on the new module's detail.
    if (obSelected.length === 1) {
      setObBusy(true);
      setObError(null);
      try {
        const summary = await api.createModule({
          runnable_ref: obSelected[0],
          engine: "windmill",
          engine_workspace: workspace,
          ...(obName.trim() ? { name: obName.trim() } : {}),
          ...(obComposer.trim() ? { composer_name: obComposer.trim() } : {}),
          apply_zone: obZone,
          ...(secret ? { secret_handle: secret } : {}),
        });
        // The host registered its agent live (registry_reloaded), so the
        // detail fetch sees it loaded.
        openModule(toModuleId(summary.id));
      } catch (err) {
        setObError(onboardError(err, "Could not create the module"));
      } finally {
        setObBusy(false);
      }
      return;
    }

    // BULK → each runnable auto-names + auto-composer, sharing zone/secret. One
    // createModule per ref; each is independently validated (422/409) so one
    // bad ref never blocks the rest. Report a per-item summary.
    setObBusy(true);
    setObError(null);
    setObBatch(null);
    const refs = obSelected;
    const failures: { ref: string; text: string }[] = [];
    for (const ref of refs) {
      try {
        await api.createModule({
          runnable_ref: ref,
          engine: "windmill",
          engine_workspace: workspace,
          apply_zone: obZone,
          ...(secret ? { secret_handle: secret } : {}),
        });
      } catch (err) {
        failures.push({ ref, text: onboardError(err, "could not onboard").text });
      }
    }
    setObBusy(false);
    if (failures.length === 0) {
      // All onboarded — back to the fleet where the new modules now appear.
      go("fleet");
      return;
    }
    // Some failed — keep ONLY the failed refs selected so a retry re-submits them.
    setObSelected(failures.map((f) => f.ref));
    setObBatch({ created: refs.length - failures.length, total: refs.length, failures });
  };

  // ---- keyboard nav ----
  useEffect(() => {
    let g = false;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { setConfirm(null); setForceText(""); setReviewed(false); setSettingsOpen(false); setChatExpanded(false); }
      // g→f / g→d shortcuts must not fire while the operator is TYPING —
      // a "gf"/"gd" bigram in any free-text field (workspace, composer,
      // chat, token…) would otherwise navigate away and discard their input.
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) { g = false; return; }
      if (e.key === "g") g = true;
      else if (g && e.key === "f") { go("fleet"); g = false; }
      else if (g && e.key === "d") { go("dlq"); g = false; }
      else g = false;
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ---- actions: wired to the host (@/lib/api), operator-gated write endpoints ----
  // Best-effort re-fetch of the open proposal + its owning module after a
  // successful write, so status/zone chips reflect server truth. Runs
  // silently (no "loading" flash) — a failed refresh keeps the last-known
  // data + the outcome banner rather than blanking the screen. `forKey` is the
  // stale guard: nothing lands if the operator has moved to another proposal.
  const refreshProposal = useCallback((id: number) => {
    proposalSlot.refresh(K.proposal(id));
  }, [proposalSlot]);

  // ---- module memory search (U-14). Empty query = back to recent items.
  // Applying a query re-keys the memory slot, so the search and the panel's
  // opening fetch are the same fetch. ----
  const searchMemory = () => {
    if (moduleId == null || memData.status === "loading") return;
    setMemApplied(memQuery.trim());
    memSlot.reload();
  };

  // ---- rejected-proposal ledger (U-15). Lazy: keyed on the module it belongs
  // to and sourced only while expanded, so collapsing or leaving the module
  // drops anything still in flight. ----
  /** Fetch the ledger from scratch — the loading row, and no stale row error. */
  const reloadLedger = () => {
    setLedgerError(null);
    ledgerSlot.reload();
  };

  const toggleLedger = () => {
    if (ledgerOpen) {
      setLedgerOpen(false);
      setLedgerError(null);
      return;
    }
    reloadLedger();
    setLedgerOpen(true);
  };

  const reopenFromLedger = async (pid: number) => {
    if (ledgerBusy[pid] || moduleId == null) return;
    setLedgerBusy((b) => ({ ...b, [pid]: true }));
    setLedgerError(null);
    try {
      await api.reopenProposal(pid);
      // Pending again: re-read the ledger list AND the header (pending count
      // + "Review proposal" affordance) from server truth. Both go through the
      // one guarded fetch, so navigating away discards either response.
      reloadLedger();
      moduleSlot.refresh();
    } catch (err) {
      // Harmless if stale: navigation collapses the ledger (error invisible)
      // and re-expanding it clears this.
      setLedgerError(onboardError(err, "Could not reopen the proposal"));
    } finally {
      setLedgerBusy((b) => { const next = { ...b }; delete next[pid]; return next; });
    }
  };

  // ---- inline config editing (U-14): composer / apply zone / secret /
  // compute, via PATCH /modules/{id}. Opens prefilled from server truth;
  // save sends ONLY changed fields (exclude_unset on the host). ----
  const openCfg = () => {
    if (moduleData.status !== "ready") return;
    const { mod, compute } = moduleData.data;
    setCfgComposer(mod.composer);
    // Mod.applyZone defaults unset zones to "red" (most conservative) — safe
    // to prefill: unchanged values are never sent.
    setCfgZone(mod.applyZone as WireZone);
    setCfgSecret("");
    setCfgProvider(compute.provider === "anthropic" || compute.provider === "claude" ? "anthropic" : "ollama");
    setCfgEndpoint(typeof compute.endpoint === "string" ? compute.endpoint : "");
    setCfgCheapModel(typeof compute.cheap_model === "string" ? compute.cheap_model : "");
    setCfgStrongModel(typeof compute.strong_model === "string" ? compute.strong_model : "");
    const rawTiers = (compute.tiers && typeof compute.tiers === "object" && !Array.isArray(compute.tiers) ? compute.tiers : {}) as Record<string, unknown>;
    const pickTier = (v: unknown): CfgTierChoice => (v === "cheap" || v === "strong" ? v : "");
    setCfgTiers({ diagnose: pickTier(rawTiers.diagnose), converse: pickTier(rawTiers.converse), propose: pickTier(rawTiers.propose) });
    setCfgError(null);
    setCfgOpen(true);
  };

  // Close the config panel and disarm any pending Archive confirm/error so
  // reopening never shows a stale armed state.
  const closeCfg = () => {
    setCfgOpen(false);
    setArchiveConfirm(false);
    setArchiveError(null);
  };

  const saveCfg = async () => {
    if (moduleId == null || cfgBusy || moduleData.status !== "ready") return;
    const mid = moduleId;
    const cur = moduleData.data;
    const body: PatchModuleInput = {};
    const composer = cfgComposer.trim();
    if (composer && composer !== cur.mod.composer) body.composer_name = composer;
    if (cfgZone !== cur.mod.applyZone) body.apply_zone = cfgZone;
    // The wire never exposes the current secret handle, so the field is
    // write-only: blank = keep whatever is set now.
    if (cfgSecret.trim()) body.secret_handle = cfgSecret.trim();
    // Compose compute_config from the structured control. Start from the
    // current server config so keys this control doesn't own survive a save.
    const prevCompute = cur.compute;
    const nextCompute: Record<string, unknown> = { ...prevCompute };
    const prevProvider = typeof prevCompute.provider === "string" ? prevCompute.provider : null;
    const prevIsHosted = prevProvider === "anthropic" || prevProvider === "claude";
    if (prevProvider !== null && (cfgProvider === "anthropic") === prevIsHosted) {
      // Same choice the row already expresses (incl. the "claude" alias) —
      // keep the stored spelling so an untouched provider never reads as a change.
      nextCompute.provider = prevProvider;
    } else if (cfgProvider === "anthropic") {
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
    if (cfgProvider === "ollama") setOrDrop("endpoint", cfgEndpoint);
    setOrDrop("cheap_model", cfgCheapModel);
    setOrDrop("strong_model", cfgStrongModel);
    const tierOverrides: Record<string, string> = {};
    for (const verb of CFG_VERBS) {
      if (cfgTiers[verb]) tierOverrides[verb] = cfgTiers[verb];
    }
    if (Object.keys(tierOverrides).length > 0) nextCompute.tiers = tierOverrides;
    else delete nextCompute.tiers;
    if (JSON.stringify(nextCompute) !== JSON.stringify(prevCompute)) {
      body.compute_config = nextCompute;
    }
    if (Object.keys(body).length === 0) {
      setCfgOpen(false);
      return;
    }
    setCfgBusy(true);
    setCfgError(null);
    try {
      await api.patchModule(mid, body);
      setCfgOpen(false);
      // Server truth (incl. the registry-reloaded agent's view) replaces the
      // local copy — silent refresh, same guarded path as the WS refreshes.
      moduleSlot.refresh(K.module(mid));
    } catch (err) {
      setCfgError(onboardError(err, "Could not update the module"));
    } finally {
      setCfgBusy(false);
    }
  };

  // Archive the module currently in detail view: its agent goes dormant and it
  // leaves the board. Returns to the fleet on success; unarchive lives in
  // Settings. Reversible, history preserved.
  const archiveModuleNow = async (id: number) => {
    if (archiveBusy) return;
    setArchiveBusy(true);
    setArchiveError(null);
    try {
      await api.archiveModule(id);
      setCfgOpen(false);
      setArchiveConfirm(false);
      setReloadTick((t) => t + 1);
      go("fleet");
    } catch (err) {
      setArchiveError(actionErrorText(err));
    } finally {
      setArchiveBusy(false);
    }
  };

  // ---- live delta stream: transport (useMaestroEvents) -> policy
  // (./event-routing) -> the screen resources above. What each event type
  // invalidates lives in `routeEvent`; whether an echo of the operator's own
  // in-flight write is allowed to land is the one guard `useEventRouter`
  // states, from the two values only the console knows. ----
  const onMaestroEvent = useEventRouter({
    fleet: fleetSlot.refresh,
    dlq: dlqSlot.refresh,
    module: moduleSlot.refresh,
    proposal: proposalSlot.refresh,
    openProposalId: screen === "proposal" ? proposalId : null,
    actionBusy,
    showOutcome,
  });

  useMaestroEvents(onMaestroEvent, { onState: handleWsState });

  const handleActionError = useCallback((id: number, err: unknown) => {
    // Client-only outcomes: neither ever reaches the server, so nothing but
    // this banner can report them.
    if (err instanceof api.OperatorAuthRequiredError) {
      showOutcome(id, { status: "auth_required", reason: OPERATOR_TOKEN_REQUIRED });
      return;
    }
    showOutcome(id, { status: "error", reason: actionErrorText(err) });
  }, [showOutcome]);

  // The green-path "one click" apply AND the yellow-path "Confirm & apply"
  // both land here — both are the same host call (POST .../approve); only
  // the client-side governance preview (`eff`, computed below) decides
  // whether a confirmation step is interposed first.
  const applyNow = useCallback(async () => {
    if (proposalId == null || actionBusy) return;
    setConfirm(null); setReviewed(false);
    setActionBusy(true);
    try {
      const result = await api.approveProposal(proposalId);
      showOutcome(proposalId, adaptApplyOutcome(result, "approve"));
      refreshProposal(proposalId);
    } catch (err) {
      handleActionError(proposalId, err);
    } finally {
      setActionBusy(false);
    }
  }, [proposalId, actionBusy, refreshProposal, handleActionError, showOutcome]);

  const approve = () => {
    if (proposalData.status !== "ready") return;
    // Server-computed gate zone (U-15) — green auto-applies in one click,
    // yellow interposes the confirmation step, red never routes here. The
    // host's Apply gate re-derives the same zone authoritatively either way.
    const eff = proposalData.data.prop.effective;
    if (eff === "red") return;
    if (eff === "green") return void applyNow();
    setConfirm("approve");
  };

  const reject = async () => {
    if (proposalId == null || actionBusy) return;
    const id = proposalId;
    setConfirm(null);
    setActionBusy(true);
    try {
      await api.rejectProposal(id);
      showOutcome(id, REJECTED_OUTCOME);
      refreshProposal(id);
    } catch (err) {
      handleActionError(id, err);
    } finally {
      setActionBusy(false);
    }
  };

  // U-15 undo-reject from the proposal screen itself: a rejected proposal
  // shows a "Reopen" affordance; success clears the local rejected banner and
  // refetches so the pending review actions come back.
  const reopen = async () => {
    if (proposalId == null || actionBusy) return;
    const id = proposalId;
    setActionBusy(true);
    try {
      await api.reopenProposal(id);
      // Pending again — the rejection banner would now be a lie.
      showOutcome(id, null);
      refreshProposal(id);
    } catch (err) {
      handleActionError(id, err);
    } finally {
      setActionBusy(false);
    }
  };

  const doRollback = async (force: boolean) => {
    if (proposalId == null || actionBusy) return;
    const id = proposalId;
    setConfirm(null); setForceText("");
    setActionBusy(true);
    try {
      const result = force ? await api.rollbackProposal(id, true, id) : await api.rollbackProposal(id);
      setForceReason(null);
      showOutcome(id, adaptApplyOutcome(result, "rollback"));
      refreshProposal(id);
    } catch (err) {
      // Only the client's drift-conflict type opens the force panel — every
      // other rollback failure (the status guard, an unloaded agent, anything
      // non-409) is not drift, and forcing wouldn't fix it, so it lands on the
      // generic error banner. A *forced* rollback that conflicts again (a
      // genuine write race, not drift) also falls through — retrying force
      // blind would risk clobbering a second time.
      if (!force && err instanceof api.DriftConflictError) {
        setForceReason(err.reason);
        setConfirm("force");
      } else {
        handleActionError(id, err);
      }
    } finally {
      setActionBusy(false);
    }
  };
  // ---- converse: real round-trip to the module's operator agent ----
  const sendMessage = useCallback(async (text: string) => {
    if (moduleId == null || chatPending) return;
    const v = text.trim();
    if (!v) return;
    // `mid` is captured non-null past the guard so every append targets THIS
    // module's thread, even if the operator navigates mid-request.
    const mid = moduleId;
    const append = (msg: ChatMsg) =>
      setChatByModule((m) => ({ ...m, [mid]: [...(m[mid] ?? CHAT_SEED), msg] }));
    append({ role: "user", text: v });
    setChatInput("");
    setChatPending(true);
    try {
      const result = await api.converse(mid, v, allowInvoke);
      // React 18 batches these two setStates into one commit, so the reply
      // bubble mounts with its reveal already active (no whole-then-reanimate
      // flash on first paint).
      const sid = (streamSeq.current += 1);
      append({ role: "agent", text: result.reply, invoked: !!result.invoked, zone: result.zone, invokeAllowed: allowInvoke, sid });
      setStreamKey(sid);
    } catch (err) {
      append({ role: "agent", text: actionErrorText(err), error: true, retryText: v });
    } finally {
      setChatPending(false);
    }
  }, [moduleId, chatPending, allowInvoke]);

  const sendChat = () => { void sendMessage(chatInput); };
  const retryChat = (text: string) => { void sendMessage(text); };

  // ---- converse history rehydration (U-17): a module's thread survives
  // reload by re-reading its `conversation` events (module_agent.converse
  // persists {message, reply}; invoke() persists {invoked, ...}). An existing
  // in-session thread ALWAYS wins — rehydration only seeds an empty one, so
  // it can never clobber messages sent this session (H-03 isolation holds:
  // events are fetched per-module and written under that module's key). ----
  useEffect(() => {
    if (screen !== "module" || moduleId == null) return;
    const mid = moduleId;
    let cancelled = false;
    api.listEvents(mid, { kind: "conversation", limit: 20 })
      .then((rows) => {
        if (cancelled) return;
        setChatByModule((m) => {
          if (m[mid]) return m; // in-session thread exists — never clobber
          const history: ChatMsg[] = [];
          for (const e of [...rows].reverse()) { // host returns newest-first
            const p = e.payload ?? {};
            if (typeof p.message === "string" && p.message) history.push({ role: "user", text: p.message });
            if (typeof p.reply === "string" && p.reply) history.push({ role: "agent", text: p.reply });
            // No zone claim on historical invokes — the persisted payload
            // doesn't carry one, and defaulting to green would misstate
            // governance. The marker renders without a zone chip (review fix).
            if (p.invoked === true) history.push({ role: "agent", text: e.summary ?? "invoked the runnable", invoked: true });
          }
          if (history.length === 0) return m; // keep the lazy CHAT_SEED default
          return { ...m, [mid]: [...CHAT_SEED, ...history] };
        });
      })
      .catch(() => { /* history is best-effort — the seed greeting remains */ });
    return () => { cancelled = true; };
  }, [screen, moduleId, reloadTick]);

  // ---- DLQ replay: wired to the host (replayDlq), row-scoped so one row's
  // failure never crashes the screen or blocks another row's action ----
  const replayDlqRow = async (item: D.DlqItem) => {
    if (dlqBusy[item.id]) return;
    setDlqRowError((e) => { if (!(item.id in e)) return e; const next = { ...e }; delete next[item.id]; return next; });
    setDlqBusy((b) => ({ ...b, [item.id]: true }));
    try {
      const updated = await api.replayDlq(fromDlqId(item.id));
      // Update the row in place with server truth — works even if the WS
      // `failure_replayed` refresh (U-10) never arrives.
      dlqSlot.update((s) => s.status === "ready"
        ? { status: "ready", data: s.data.map((d) => (d.id === item.id ? adaptFailureRow(updated) : d)) }
        : s);
    } catch (err) {
      const authRequired = err instanceof api.OperatorAuthRequiredError;
      setDlqRowError((e) => ({ ...e, [item.id]: { text: actionErrorText(err), auth: authRequired } }));
    } finally {
      setDlqBusy((b) => { const next = { ...b }; delete next[item.id]; return next; });
    }
  };
  const dismissDlqRowError = (id: string) => {
    setDlqRowError((e) => { const next = { ...e }; delete next[id]; return next; });
  };

  // ---- settings drawer: live /health, fetched while the drawer is open ----
  // The "loading" reset happens in the click handler that flips
  // `settingsOpen` (openSettings, below) — never synchronously inside this
  // effect body — matching the fleet/module/proposal/dlq fetch effects above.
  useEffect(() => {
    if (!settingsOpen) return;
    let cancelled = false;
    api.health()
      .then((data) => { if (!cancelled) setHealth({ status: "ready", data }); })
      .catch((err) => { if (!cancelled) setHealth({ status: "error", error: describeError(err) }); });
    return () => { cancelled = true; };
  }, [settingsOpen]);

  // The global context is fetched alongside health while the drawer is open —
  // same convention: loading resets live in openSettings, never in the effect.
  useEffect(() => {
    if (!settingsOpen) return;
    let cancelled = false;
    api.getGlobalContext()
      .then((data) => {
        if (cancelled) return;
        setGctx({ status: "ready", data });
        setGctxDraft(data.content);
      })
      .catch((err) => { if (!cancelled) setGctx({ status: "error", error: describeError(err) }); });
    return () => { cancelled = true; };
  }, [settingsOpen]);

  // Archived-modules list — fetched while the Settings drawer is open (for the
  // count on the entry-point) OR while the dedicated Archived screen is showing.
  // `reloadTick` is a dep so an archive/unarchive refetches it live.
  useEffect(() => {
    if (!settingsOpen && screen !== "archived") return;
    let cancelled = false;
    api.listArchivedModules()
      .then((data) => { if (!cancelled) setArchived({ status: "ready", data }); })
      .catch((err) => { if (!cancelled) setArchived({ status: "error", error: describeError(err) }); });
    return () => { cancelled = true; };
  }, [settingsOpen, screen, reloadTick]);

  const openSettings = () => {
    setHealth({ status: "loading" });
    setGctx({ status: "loading" });
    setGctxDraft("");
    setGctxResult(null);
    setArchived({ status: "loading" });
    setUnarchiveError(null);
    setSettingsOpen(true);
  };

  const unarchiveModule = async (id: number) => {
    if (unarchiveBusy[id]) return;
    setUnarchiveBusy((b) => ({ ...b, [id]: true }));
    setUnarchiveError(null);
    try {
      await api.unarchiveModule(id);
      setReloadTick((t) => t + 1); // refetch the archived list (the row leaves it)
    } catch (err) {
      setUnarchiveError(actionErrorText(err));
    } finally {
      setUnarchiveBusy((b) => ({ ...b, [id]: false }));
    }
  };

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

  // ---- derived (screen-agnostic) ----
  // Guarded top-level so the always-mounted full-screen converse overlay can
  // read the current module's name — only reachable once module data is ready.
  const curM = moduleData.status === "ready" ? moduleData.data.mod : null;
  const allGroupsOpen = (["red", "yellow", "green", "offline"] as const).every((k) => openGroups[k]);

  const groupDefs = [
    { key: "red", label: "Needs attention", z: "red" as D.Zone, sub: "Repeated failures or blocked changes" },
    { key: "yellow", label: "Awaiting approval", z: "yellow" as D.Zone, sub: "Proposals waiting on your decision" },
    { key: "green", label: "Healthy", z: "green" as D.Zone, sub: "Running clean within rails" },
    { key: "offline", label: "Offline", z: "offline" as D.Zone, sub: "No operator agent loaded" },
  ];

  // ============================================================ render
  return (
    <div className="mc-root" style={{ minHeight: "100vh", background: "var(--ground)", color: "var(--ink)", fontFamily: "var(--font-editorial)", lineHeight: 1.4, fontSize: "var(--text-base)", WebkitFontSmoothing: "antialiased" }}>

      {/* Ambient backdrop (decorative) — a faint Conway's Game of Life behind
          all content. */}
      <ConwayBackdrop />

      {/* MASTHEAD */}
      <header style={{ position: "sticky", top: 0, zIndex: 20, display: "flex", alignItems: "center", gap: "20px", padding: "13px 28px", background: "var(--ground-sunken)", borderBottom: "1px solid var(--rule-strong)" }}>
        <button onClick={() => go("fleet")} style={{ display: "flex", alignItems: "center", gap: "11px", background: "none", border: "none", padding: 0, cursor: "pointer", font: "inherit", fontFamily: MONO }}>
          <RoninMarkMasthead height={40} style={{ flex: "none" }} />
          <div style={{ textAlign: "left" }}>
            <div style={{ ...DISPLAY, fontSize: "var(--text-lg)", color: "var(--ink)", lineHeight: 1 }}>MAESTRO</div>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-console)", color: "var(--ink-muted)", lineHeight: 1.3, marginTop: "4px" }}>OPERATOR CONSOLE</div>
          </div>
        </button>
        <div style={{ flex: 1 }} />
        <ConnectionIndicator state={wsIndicator} />
        <HoverButton onClick={() => setTourOpen(true)} aria-label="Take the tour" title="Take the tour" hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, color: "var(--ink-muted)", flex: "none", cursor: "pointer", padding: 0 }}>?</HoverButton>
        <HoverButton data-tour="settings" onClick={openSettings} aria-label="Settings" hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", flex: "none", cursor: "pointer", padding: 0 }}><Icon size={15} paths={["M4 21v-7", "M4 10V3", "M12 21v-9", "M12 8V3", "M20 21v-5", "M20 12V3", "M1 14h6", "M9 8h6", "M17 16h6"]} /></HoverButton>
      </header>
      {tourOpen && <Tour steps={COCKPIT_TOUR} onClose={closeTour} />}

      {/* SETTINGS DRAWER */}
      {settingsOpen && (
        <>
          <div onClick={() => setSettingsOpen(false)} style={{ position: "fixed", inset: 0, zIndex: 40, background: "var(--scrim)" }} />
          <div style={{ position: "fixed", top: 0, right: 0, bottom: 0, zIndex: 50, width: "404px", maxWidth: "92vw", background: "var(--ground-raised)", borderLeft: "1px solid var(--rule)", display: "flex", flexDirection: "column" }}>
            <div style={{ display: "flex", alignItems: "center", gap: "12px", padding: "18px 22px", borderBottom: "1px solid var(--rule)" }}>
              <span style={{ ...DISPLAY, fontSize: "var(--text-xl)", color: "var(--ink)" }}>Settings</span>
              <div style={{ flex: 1 }} />
              <HoverButton onClick={() => setSettingsOpen(false)} aria-label="Close" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ width: "30px", height: "30px", display: "flex", alignItems: "center", justifyContent: "center", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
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
                  <HoverButton onClick={openArchived} hoverStyle={{ borderColor: "var(--ink-muted)" }} style={{ display: "flex", alignItems: "center", gap: "10px", padding: "10px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, textAlign: "left" }}>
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
              <Section title="Governance preferences">
                <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                  <Toggle label="Notify me on red-zone flags" on={notifyRed} onClick={() => setNotifyRed((v) => !v)} />
                  <Toggle label="Require reviewed check on yellow applies" on={confirmYellow} onClick={() => setConfirmYellow((v) => !v)} />
                </div>
              </Section>
            </div>
            <div style={{ padding: "16px 22px", borderTop: "1px solid var(--rule)", display: "flex", alignItems: "center", gap: "12px" }}>
              <HoverButton onClick={clearToken} disabled={!tokenSet} hoverStyle={{ background: "var(--bad-dim)" }} style={{ padding: "9px 14px", background: "none", border: `1px solid ${tokenSet ? "var(--bad)" : "var(--rule-strong)"}`, color: tokenSet ? "var(--bad)" : "var(--ink-muted)", cursor: tokenSet ? "pointer" : "not-allowed", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>Sign out</HoverButton>
              <div style={{ flex: 1 }} />
            </div>
          </div>
        </>
      )}

      {/* FULL-SCREEN CONVERSE */}
      {chatExpanded && (
        <div style={{ position: "fixed", inset: 0, zIndex: 60, background: "var(--scrim)", display: "flex", flexDirection: "column", padding: "28px" }}>
          <div style={{ flex: 1, minHeight: 0, width: "100%", maxWidth: "920px", margin: "0 auto", display: "flex", flexDirection: "column", background: "var(--ground-raised)", border: "1px solid var(--rule)" }}>
            <div style={{ display: "flex", alignItems: "center", gap: "11px", padding: "16px 20px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
              <Icon paths={["M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"]} size={17} stroke="var(--ink-muted)" />
              <div>
                <div style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>Converse with {curM?.composer ?? "…"}</div>
                <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "2px" }}>{curM?.name ?? ""} · operator agent</div>
              </div>
              <div style={{ flex: 1 }} />
              <HoverButton onClick={() => setChatExpanded(false)} aria-label="Collapse chat" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 12px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>
                <Icon paths={["M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"]} size={14} />Minimize
              </HoverButton>
            </div>
            <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px", display: "flex", flexDirection: "column", gap: "16px" }}>
              {chat.map((m, i) => (
                <ChatBubble key={i} m={m} onRetry={retryChat} size="lg" stream={m.sid != null && m.sid === streamKey} onStreamDone={clearStream} />
              ))}
              {chatPending && <TypingBubble size="lg" />}
            </div>
            <AllowInvokeToggle on={allowInvoke} onClick={() => setAllowInvoke((v) => !v)} />
            <div style={{ padding: "16px 20px", borderTop: "1px solid var(--rule)", display: "flex", gap: "10px" }}>
              <FocusInput value={chatInput} onChange={(e) => setChatInput(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") sendChat(); }} disabled={chatPending} placeholder="Ask about runs, failures, the fix…" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "13px 15px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
              <HoverButton onClick={sendChat} disabled={chatPending} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "13px 18px", border: "none", cursor: chatPending ? "not-allowed" : "pointer", background: chatPending ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", display: "flex", alignItems: "center", gap: "8px", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
                {chatPending ? "Sending…" : "Send"}<Icon paths={["m22 2-7 20-4-9-9-4Z", "M22 2 11 13"]} size={15} stroke="var(--ink-inverse)" width={2} />
              </HoverButton>
            </div>
          </div>
        </div>
      )}

      {/* MAIN */}
      <main style={{ position: "relative", zIndex: 1 }}>
        <div style={{ padding: "28px" }}>

          {/* ========== FLEET ========== */}
          {screen === "fleet" && (
            <div data-tour="board" style={{ position: "relative", maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "22px" }}>
              <RoninMark width={200} style={{ position: "absolute", top: "-26px", right: "-24px", opacity: 0.035, pointerEvents: "none", userSelect: "none" }} />
              <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: "24px" }}>
                <div>
                  <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>What needs your attention</div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "7px" }}>Every workflow runs under a 1:1 operator agent. Red and amber rise to the top.</div>
                </div>
                <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "10px" }}>
                  <div style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>{fleet.status === "ready" ? `${fleet.data.length} modules · 1 operator each` : ""}</div>
                  <div style={{ display: "flex", gap: "8px" }}>
                    {fleet.status === "ready" && (
                      <HoverButton data-tour="onboard" onClick={openOnboard} hoverStyle={{ background: "var(--ink-muted)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "6px 11px", background: "var(--ink)", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: "var(--ink-inverse)" }}>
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
              {fleet.status === "ready" && fleet.data.length > 0 && <CostPanel onViewBreakdown={() => go("cost")} />}

              {fleet.status === "loading" && <ScreenMessage tone="loading" title="Loading modules…" />}
              {fleet.status === "error" && <ScreenMessage tone="error" title="Could not reach the Maestro host" detail={fleet.error} onRetry={retry} />}
              {fleet.status === "ready" && fleet.data.length === 0 && (
                <ScreenMessage
                  tone="empty"
                  title="No modules registered yet"
                  detail="Pick a workspace and a runnable to bring your first Module under an operator agent."
                  action={
                    <HoverButton onClick={openOnboard} hoverStyle={{ background: "var(--ink-muted)" }} style={{ marginTop: "16px", padding: "9px 16px", border: "none", background: "var(--ink)", color: "var(--ink-inverse)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
                      Onboard a module
                    </HoverButton>
                  }
                />
              )}

              {fleet.status === "ready" && fleet.data.length > 0 && (() => {
                // U-16 general filter: dimensions compose with AND; each chip
                // toggles its dimension between "everything" and one value.
                const all = fleet.data;
                const ff = fleetFilter;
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
                    <FilterSelect label="Engine" value={ff.engine} options={engines.map((e) => ({ value: e as string, label: e as string }))} onChange={(v) => setFleetFilter((s) => ({ ...s, engine: v }))} />
                    <FilterSelect label="Workspace" value={ff.workspace} options={workspaces.map((w) => ({ value: w, label: w === "" ? "default workspace" : w }))} onChange={(v) => setFleetFilter((s) => ({ ...s, workspace: v }))} />
                    <FilterSelect label="Rail" value={ff.zone} options={(["green", "yellow", "red"] as const).map((z) => ({ value: z, label: z }))} onChange={(v) => setFleetFilter((s) => ({ ...s, zone: v as WireZone | null }))} />
                    <FilterSelect label="Status" value={ff.status} options={(["red", "yellow", "green", "offline"] as const).map((st) => ({ value: st, label: st === "offline" ? "offline" : D.statusLabel(st).toLowerCase() }))} onChange={(v) => setFleetFilter((s) => ({ ...s, status: v as D.Zone | null }))} />
                    <div style={{ flex: 1 }} />
                    {anyFilter && (
                      <>
                        <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{filtered.length} of {all.length}</span>
                        <HoverSpan onClick={() => setFleetFilter({ engine: null, workspace: null, zone: null, status: null })} hoverStyle={{ color: "var(--ink)" }} style={{ fontFamily: MONO, textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>Clear</HoverSpan>
                      </>
                    )}
                  </div>
                  {groupDefs.map((d) => {
                    const mods = filtered.filter((m) => m.status === d.key);
                    const open = !!openGroups[d.key];
                    const zc = D.zoneMeta(d.z).c;
                    const border = d.key === "red" && mods.length ? "var(--bad)" : "var(--rule)";
                    return (
                      <div key={d.key} style={{ border: `1px solid ${border}`, background: "var(--ground-raised)" }}>
                        <HoverButton onClick={() => setOpenGroups((s) => ({ ...s, [d.key]: !s[d.key] }))} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "18px", width: "100%", padding: "16px 20px", background: "none", border: "none", cursor: "pointer", font: "inherit", textAlign: "left" }}>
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
                                <HoverButton key={m.id} onClick={() => openModule(m.id)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "14px", width: "100%", padding: "14px 20px", background: "none", border: "none", borderBottom: "1px solid var(--rule)", cursor: "pointer", font: "inherit", textAlign: "left" }}>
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
                                    <HoverSpan onClick={(e) => { e.stopPropagation(); openProposal(m.prop!); }} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, color: "var(--ink)", padding: "4px 10px", border: "1px solid var(--warn)", background: "var(--ground-raised)", cursor: "pointer", flex: "none" }}>{m.pending} {m.pending === 1 ? "proposal" : "proposals"} ›</HoverSpan>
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
          )}

          {/* ========== ONBOARD — create a Module (U-13b) ========== */}
          {screen === "onboard" && (
            <div style={{ maxWidth: "820px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "20px" }}>
              <div>
                <HoverButton onClick={() => go("fleet")} hoverStyle={{ color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "6px", padding: 0, background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>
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
                    value={obWorkspace}
                    onChange={(e) => {
                      // Editing the workspace invalidates the browsed list AND
                      // the selection — otherwise Create could pair team-A's
                      // selected ref with the newly-typed team-B workspace.
                      setObWorkspace(e.target.value);
                      setObRunnables(null);
                      setObSelected([]);
                      setObBatch(null);
                    }}
                    onKeyDown={(e) => { if (e.key === "Enter") void browseRunnables(); }}
                    placeholder="Workspace — leave blank for the host default"
                    aria-label="Engine workspace"
                    focusStyle={{ borderColor: "var(--ink-muted)" }}
                    style={{ flex: 1, minWidth: "220px", padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}
                  />
                  <HoverButton onClick={() => void browseRunnables()} disabled={obRunnables?.status === "loading"} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "8px 14px", border: "none", cursor: obRunnables?.status === "loading" ? "not-allowed" : "pointer", background: obRunnables?.status === "loading" ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
                    {obRunnables?.status === "loading" ? "Browsing…" : "Browse runnables"}
                  </HoverButton>
                </div>
              </div>

              {/* 2 · pick a runnable */}
              <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "12px" }}>
                <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>2 · Runnable</div>
                {obRunnables === null && <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Browse a workspace to list its scripts and flows.</div>}
                {obRunnables?.status === "loading" && <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading runnables…</div>}
                {obRunnables?.status === "error" && <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{obRunnables.error}</div>}
                {obRunnables?.status === "ready" && obRunnables.data.length === 0 && (
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No runnables in this workspace.</div>
                )}
                {obRunnables?.status === "ready" && obRunnables.data.length > 0 && (() => {
                  const allRefs = obRunnables.data.map((r) => r.ref);
                  const allSelected = obSelected.length > 0 && obSelected.length === allRefs.length;
                  return (
                  <div>
                    {/* select-all header — check any number, then onboard them in one go */}
                    <div style={{ display: "flex", alignItems: "center", gap: "10px", padding: "8px 13px", borderBottom: "1px solid var(--rule)" }}>
                      <HoverSpan onClick={() => { setObBatch(null); if (!allSelected && allRefs.length > 1) { setObName(""); setObComposer(""); } setObSelected(allSelected ? [] : allRefs); }} hoverStyle={{ color: "var(--ink)" }} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", cursor: "pointer", textDecoration: "underline" }}>{allSelected ? "Clear all" : "Select all"}</HoverSpan>
                      <div style={{ flex: 1 }} />
                      {obSelected.length > 0 && <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{obSelected.length} selected</span>}
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", maxHeight: "300px", overflowY: "auto" }}>
                    {obRunnables.data.map((r) => {
                      const selected = obSelected.includes(r.ref);
                      return (
                        <HoverButton key={r.ref} onClick={() => { const nextLen = selected ? obSelected.length - 1 : obSelected.length + 1; setObBatch(null); if (nextLen > 1) { setObName(""); setObComposer(""); } setObSelected((s) => selected ? s.filter((x) => x !== r.ref) : [...s, r.ref]); }} aria-pressed={selected} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", gap: "12px", width: "100%", padding: "11px 13px", background: selected ? "var(--ground-sunken)" : "none", border: "none", borderLeft: selected ? "2px solid var(--ink)" : "2px solid transparent", borderBottom: "1px solid var(--rule)", cursor: "pointer", font: "inherit", textAlign: "left" }}>
                          <span style={{ width: "13px", height: "13px", flex: "none", border: `1.5px solid ${selected ? "var(--ink)" : "var(--rule-strong)"}`, background: selected ? "var(--ink)" : "transparent", display: "inline-flex", alignItems: "center", justifyContent: "center" }}>{selected && <Icon paths={["M20 6 9 17l-5-5"]} size={9} stroke="var(--ink-inverse)" width={3} />}</span>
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
                {obSelected.length > 1 ? (
                  <div style={{ padding: "11px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>
                    Onboarding <strong style={{ color: "var(--ink)", fontWeight: 700 }}>{obSelected.length}</strong> runnables — each is auto-named from its ref and gets an auto-assigned operator <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>agent</strong>. The apply zone and secret below apply to all of them.
                  </div>
                ) : (
                  <>
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
                      <FocusInput value={obName} onChange={(e) => setObName(e.target.value)} placeholder={obSelected.length === 1 ? `Name — default: ${obSelected[0].split("/").pop()}` : "Module name (optional)"} aria-label="Module name" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                      <FocusInput value={obComposer} onChange={(e) => setObComposer(e.target.value)} placeholder="Agent name — blank to auto-assign" aria-label="Composer name" title="The operator agent's name — a composer, e.g. Bach. You converse with the module by this name." focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                    </div>
                    <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "-4px" }}>Each module gets an operator <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>agent</strong> named after a composer — that&apos;s the name you converse with. Leave blank to auto-assign one. <em style={{ color: "var(--ink-muted)" }}>Tip: select several runnables to onboard them in one go.</em></div>
                  </>
                )}
                <FocusInput value={obSecret} onChange={(e) => setObSecret(e.target.value)} placeholder="Secret handle — blank for the engine default" aria-label="Secret handle" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                <div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "8px" }}>Apply zone — the Module&apos;s autonomy ceiling</div>
                  <div style={{ display: "flex", gap: "8px" }}>
                    {(["green", "yellow", "red"] as const).map((z) => {
                      const zm = D.zoneMeta(z);
                      const active = obZone === z;
                      return (
                        <HoverButton key={z} onClick={() => setObZone(z)} aria-label={`Apply zone ${z}`} hoverStyle={{ borderColor: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                          <span style={{ width: "8px", height: "8px", background: zm.c }} />{zm.label}
                        </HoverButton>
                      );
                    })}
                  </div>
                  {obZone === "green" && (
                    <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink)", marginTop: "8px" }}>Green is the trust boundary: the agent may auto-apply green-impact fixes to this runnable. Impact can only pull autonomy down, never up.</div>
                  )}
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: "12px", borderTop: "1px solid var(--rule)", paddingTop: "14px" }}>
                  <HoverButton onClick={() => void createModuleNow()} disabled={obSelected.length === 0 || obBusy} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "10px 18px", border: "none", cursor: obSelected.length === 0 || obBusy ? "not-allowed" : "pointer", background: obSelected.length === 0 || obBusy ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
                    {obBusy
                      ? (obSelected.length > 1 ? `Onboarding ${obSelected.length}…` : "Creating…")
                      : (obSelected.length > 1 ? `Onboard ${obSelected.length} modules` : "Create module")}
                  </HoverButton>
                  <HoverButton onClick={() => go("fleet")} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "10px 16px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
                  {obSelected.length === 0 && <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Select at least one runnable to continue.</span>}
                </div>
                {obBatch && (
                  <div role="status" style={{ fontSize: "var(--text-base)", color: "var(--ink)", display: "flex", flexDirection: "column", gap: "4px" }}>
                    <span>Onboarded {obBatch.created} of {obBatch.total}. {obBatch.failures.length} failed — the failed ones stay selected so you can fix and retry:</span>
                    {obBatch.failures.map((f) => (
                      <span key={f.ref} style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--bad)" }}>{f.ref} — {f.text}</span>
                    ))}
                  </div>
                )}
                {obError && (
                  <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>
                    {obError.text}{" "}
                    {obError.auth && (
                      <HoverSpan onClick={openSettings} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", color: "var(--ink-muted)" }}>Open settings</HoverSpan>
                    )}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* ========== PROPOSAL REVIEW ========== */}
          {screen === "proposal" && (
            <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
              {proposalData.status === "loading" && <ScreenMessage tone="loading" title="Loading proposal…" />}
              {proposalData.status === "error" && <ScreenMessage tone="error" title="Could not load this proposal" detail={proposalData.error} onRetry={retry} />}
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
                const o = outcome !== null && outcome.pid === proposalId ? outcome.view : undefined;
                const effStatus = o ? o.status : p.status;
                const conf = Math.round(p.confidence * 100);
                const confLabel = conf >= 80 ? "High confidence" : conf >= 55 ? "Moderate confidence" : "Low confidence";
                const confColor = conf >= 80 ? "var(--ink)" : conf >= 55 ? "var(--warn)" : "var(--bad)";
                const diffLines = ptab === "diff" ? built.lines : D.srcLines(p.src);
                const isPending = effStatus === "pending" || effStatus === "blocked";
                return (
                  <>
              <HoverButton onClick={() => openModule(p.moduleId)} hoverStyle={{ color: "var(--ink)" }} style={{ alignSelf: "flex-start", display: "flex", alignItems: "center", gap: "7px", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, color: "var(--ink-muted)", padding: 0 }}>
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
          )}

          {/* ========== MODULE DETAIL ========== */}
          {screen === "module" && (
            <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "20px" }}>
              {moduleData.status === "loading" && <ScreenMessage tone="loading" title="Loading module…" />}
              {moduleData.status === "error" && <ScreenMessage tone="error" title="Could not load this module" detail={moduleData.error} onRetry={retry} />}
              {moduleData.status === "ready" && (() => {
                const { mod: curM, failures } = moduleData.data;
                return (
                  <>
              <div>
                <HoverButton onClick={() => go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "inline-flex", alignItems: "center", gap: "8px", padding: "7px 12px 7px 10px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600 }}>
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
                      <HoverButton onClick={cfgOpen ? closeCfg : openCfg} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "6px 12px", background: cfgOpen ? "var(--ground-sunken)" : "none", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)" }}>Configure</HoverButton>
                      <div style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: "6px 12px", border: "1px solid var(--rule)", background: "var(--ground-raised)" }}>Apply rail <span className="mc-mark" style={{ ...mark(D.zoneMeta(curM.applyZone).c), color: "var(--ink)", fontWeight: 600 }}>{D.zoneMeta(curM.applyZone).label}</span></div>
                    </div>
                    {curM.pending > 0 && curM.prop && (
                      <HoverButton onClick={() => openProposal(curM.prop!)} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "8px 14px", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600, background: "var(--ink)", color: "var(--ink-inverse)" }}>Review proposal ›</HoverButton>
                    )}
                  </div>
                </div>
              </div>

              {/* Per-agent LLM spend (U-24). */}
              {moduleId != null && <CostPanel moduleId={moduleId} />}

              {/* inline config editing (U-14) — PATCH /modules/{id} */}
              {cfgOpen && (
                <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", padding: "18px 20px", display: "flex", flexDirection: "column", gap: "14px" }}>
                  <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>Module configuration</div>
                  <div>
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
                      <FocusInput value={cfgComposer} onChange={(e) => setCfgComposer(e.target.value)} placeholder="Agent name (composer)" aria-label="Composer name" title="The operator agent's name — a composer, e.g. Bach. You converse with the module by this name." focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                      <FocusInput value={cfgSecret} onChange={(e) => setCfgSecret(e.target.value)} placeholder="Secret handle — blank to keep current" aria-label="Secret handle" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                    </div>
                    <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "6px" }}>The <strong style={{ color: "var(--ink-muted)", fontWeight: 700 }}>composer</strong> is this module&apos;s operator agent — the name you converse with (Bach, Chopin…). Rename it here anytime.</div>
                  </div>
                  <div>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginBottom: "8px" }}>Apply zone — the Module&apos;s autonomy ceiling</div>
                    <div style={{ display: "flex", gap: "8px" }}>
                      {(["green", "yellow", "red"] as const).map((z) => {
                        const zm = D.zoneMeta(z);
                        const active = cfgZone === z;
                        return (
                          <HoverButton key={z} onClick={() => setCfgZone(z)} aria-label={`Set apply zone ${z}`} hoverStyle={{ borderColor: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                            <span style={{ width: "8px", height: "8px", background: zm.c }} />{zm.label}
                          </HoverButton>
                        );
                      })}
                    </div>
                    {cfgZone === "green" && (
                      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink)", marginTop: "8px" }}>Green is the trust boundary: the agent may auto-apply green-impact fixes to this runnable. Impact can only pull autonomy down, never up.</div>
                    )}
                  </div>
                  <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                    <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Compute — where this agent&apos;s LLM calls run</div>
                    <div style={{ display: "flex", gap: "8px" }}>
                      {([["ollama", "Local Ollama"], ["anthropic", "Hosted Claude"]] as const).map(([p, label]) => {
                        const active = cfgProvider === p;
                        return (
                          <HoverButton key={p} onClick={() => setCfgProvider(p)} aria-label={`Use ${label.toLowerCase()}`} hoverStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "7px 13px", background: active ? "var(--ink)" : "var(--ground-raised)", border: `1px solid ${active ? "var(--ink)" : "var(--rule-strong)"}`, cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, color: active ? "var(--ink-inverse)" : "var(--ink-muted)" }}>
                            {label}
                          </HoverButton>
                        );
                      })}
                    </div>
                    {cfgProvider === "ollama" && (
                      <FocusInput value={cfgEndpoint} onChange={(e) => setCfgEndpoint(e.target.value)} placeholder="Ollama endpoint — blank for the local default" aria-label="Ollama endpoint" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                    )}
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
                      <FocusInput value={cfgCheapModel} onChange={(e) => setCfgCheapModel(e.target.value)} placeholder="Cheap-tier model — blank for provider default" aria-label="Cheap tier model" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                      <FocusInput value={cfgStrongModel} onChange={(e) => setCfgStrongModel(e.target.value)} placeholder="Strong-tier model — blank for provider default" aria-label="Strong tier model" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ padding: "8px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                    </div>
                    <div style={{ display: "flex", gap: "10px", flexWrap: "wrap" }}>
                      {CFG_VERBS.map((verb) => (
                        <label key={verb} style={{ display: "flex", alignItems: "center", gap: "7px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>
                          {verb}
                          <select value={cfgTiers[verb]} onChange={(e) => setCfgTiers((t) => ({ ...t, [verb]: e.target.value as CfgTierChoice }))} aria-label={`Tier for ${verb}`} style={{ padding: "6px 8px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>
                            <option value="">default ({CFG_VERB_DEFAULTS[verb]})</option>
                            <option value="cheap">cheap</option>
                            <option value="strong">strong</option>
                          </select>
                        </label>
                      ))}
                    </div>
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: "12px", borderTop: "1px solid var(--rule)", paddingTop: "14px" }}>
                    <HoverButton onClick={() => void saveCfg()} disabled={cfgBusy} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "9px 16px", border: "none", cursor: cfgBusy ? "not-allowed" : "pointer", background: cfgBusy ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
                      {cfgBusy ? "Saving…" : "Save changes"}
                    </HoverButton>
                    <HoverButton onClick={closeCfg} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
                    <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Only changed fields are sent; the agent picks them up on its next action.</span>
                    <div style={{ flex: 1 }} />
                    {!archiveConfirm ? (
                      <HoverButton onClick={() => { setArchiveConfirm(true); setArchiveError(null); }} hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Archive module</HoverButton>
                    ) : (
                      <div style={{ display: "flex", alignItems: "center", gap: "9px" }}>
                        <span style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>Agent goes dormant. Restore anytime in Settings.</span>
                        <HoverButton onClick={() => moduleId != null && void archiveModuleNow(moduleId)} disabled={archiveBusy} hoverStyle={{ background: "var(--warn)" }} style={{ padding: "9px 14px", border: "none", cursor: archiveBusy ? "not-allowed" : "pointer", background: archiveBusy ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>{archiveBusy ? "Archiving…" : "Confirm archive"}</HoverButton>
                        <HoverButton onClick={() => setArchiveConfirm(false)} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "9px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }}>Cancel</HoverButton>
                      </div>
                    )}
                  </div>
                  {archiveError && (
                    <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{archiveError}</div>
                  )}
                  {cfgError && (
                    <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>
                      {cfgError.text}{" "}
                      {cfgError.auth && (
                        <HoverSpan onClick={openSettings} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", color: "var(--ink-muted)" }}>Open settings</HoverSpan>
                      )}
                    </div>
                  )}
                </div>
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
                              <HoverButton onClick={() => openProposal(f.proposalId!)} hoverStyle={{ color: "var(--ink)" }} style={{ flex: "none", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: 0 }}>{f.proposalId} ›</HoverButton>
                            )}
                          </div>
                        );
                      })}
                      {failures.length === 0 && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No recent failures — running clean.</div>}
                    </div>
                  </div>

                  {/* per-Module memory panel (U-14) */}
                  <div>
                    <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)", marginBottom: "12px" }}>Agent memory</div>
                    <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", overflow: "hidden" }}>
                      <div style={{ display: "flex", gap: "9px", padding: "12px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
                        <FocusInput value={memQuery} onChange={(e) => setMemQuery(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") void searchMemory(); }} placeholder="Search this module's memory…" aria-label="Search module memory" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "8px 12px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                        <HoverButton onClick={() => void searchMemory()} disabled={memData.status === "loading"} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "8px 14px", background: "none", border: "1px solid var(--rule-strong)", color: "var(--ink-muted)", cursor: memData.status === "loading" ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>Search</HoverButton>
                      </div>
                      {memData.status === "loading" && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading memory…</div>}
                      {memData.status === "error" && (
                        <div style={{ padding: "15px 16px", display: "flex", alignItems: "center", gap: "12px" }}>
                          <span role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{memData.error}</span>
                          <HoverSpan onClick={() => void searchMemory()} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Retry</HoverSpan>
                        </div>
                      )}
                      {memData.status === "ready" && memData.data.length === 0 && (
                        <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{memQuery.trim() ? "No memory matches this search." : "Nothing learned yet — memory builds as this agent diagnoses failures."}</div>
                      )}
                      {memData.status === "ready" && memData.data.map((m) => (
                        <div key={m.id} style={{ display: "flex", gap: "13px", padding: "12px 16px", borderBottom: "1px solid var(--rule)" }}>
                          <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", padding: "2px 8px", border: "1px solid var(--rule)", height: "fit-content" }}>{m.kind ?? "—"}</span>
                          <div style={{ flex: 1, minWidth: 0, fontSize: "var(--text-base)", color: "var(--ink)", lineHeight: 1.45 }}>{m.content}</div>
                          <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{m.score != null ? `sim ${m.score.toFixed(2)}` : formatRelativeTime(m.created_at)}</span>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* rejected-proposal ledger (U-15 undo-reject) */}
                  <div>
                    <div style={{ display: "flex", alignItems: "center", gap: "12px", marginBottom: "12px" }}>
                      <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 500, letterSpacing: "var(--tracking-console)", textTransform: "uppercase", color: "var(--ink-muted)" }}>Proposal ledger</div>
                      <HoverButton onClick={toggleLedger} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ padding: "4px 10px", background: ledgerOpen ? "var(--ground-sunken)" : "none", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{ledgerOpen ? "Hide rejected" : "Show rejected"}</HoverButton>
                    </div>
                    {ledgerOpen && (
                      <div style={{ border: "1px solid var(--rule)", background: "var(--ground-raised)", overflow: "hidden" }}>
                        {ledger.status === "loading" && <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Loading rejected proposals…</div>}
                        {ledger.status === "error" && (
                          <div style={{ padding: "15px 16px", display: "flex", alignItems: "center", gap: "12px" }}>
                            <span role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{ledger.error}</span>
                            <HoverSpan onClick={reloadLedger} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>Retry</HoverSpan>
                          </div>
                        )}
                        {ledger.status === "ready" && ledger.data.length === 0 && (
                          <div style={{ padding: "15px 16px", fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No rejected proposals — nothing an agent proposes is ever destroyed; anything rejected would be listed here.</div>
                        )}
                        {ledger.status === "ready" && ledger.data.map((row) => {
                          const pid = toProposalId(row.id);
                          const busy = !!ledgerBusy[row.id];
                          return (
                            <div key={row.id} style={{ display: "flex", gap: "13px", alignItems: "center", padding: "12px 16px", borderBottom: "1px solid var(--rule)" }}>
                              <HoverButton onClick={() => openProposal(pid)} hoverStyle={{ color: "var(--ink)" }} style={{ flex: "none", background: "none", border: "none", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--ink-muted)", padding: 0 }}>{pid}</HoverButton>
                              <div style={{ flex: 1, minWidth: 0, fontSize: "var(--text-base)", color: "var(--ink-muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{row.rationale || "No rationale recorded."}</div>
                              <span style={{ flex: "none", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{formatRelativeTime(row.created_at)}</span>
                              <HoverButton onClick={() => void reopenFromLedger(row.id)} disabled={busy} hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ flex: "none", padding: "5px 11px", background: "none", border: "1px solid var(--rule-strong)", cursor: busy ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>{busy ? "Reopening…" : "Reopen"}</HoverButton>
                            </div>
                          );
                        })}
                        {ledgerError && (
                          <div role="alert" style={{ padding: "12px 16px", fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>
                            {ledgerError.text}{" "}
                            {ledgerError.auth && (
                              <HoverSpan onClick={openSettings} hoverStyle={{ color: "var(--ink)" }} style={{ textDecoration: "underline", cursor: "pointer", color: "var(--ink-muted)" }}>Open settings</HoverSpan>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>

                {/* converse */}
                <div style={{ display: "flex", flexDirection: "column", border: "1px solid var(--rule)", background: "var(--ground-raised)", height: "560px", position: "sticky", top: "84px" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: "9px", padding: "13px 16px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
                    <Icon paths={["M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"]} size={15} stroke="var(--ink-muted)" />
                    <span style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>Converse with {curM.composer}</span>
                    <div style={{ flex: 1 }} />
                    <HoverButton onClick={() => setChatExpanded(true)} aria-label="Expand chat" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ width: "26px", height: "26px", display: "flex", alignItems: "center", justifyContent: "center", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
                      <Icon paths={["M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"]} size={14} />
                    </HoverButton>
                  </div>
                  <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "16px", display: "flex", flexDirection: "column", gap: "12px" }}>
                    {chat.map((m, i) => (
                      <ChatBubble key={i} m={m} onRetry={retryChat} size="sm" stream={m.sid != null && m.sid === streamKey} onStreamDone={clearStream} />
                    ))}
                    {chatPending && <TypingBubble size="sm" />}
                  </div>
                  <AllowInvokeToggle on={allowInvoke} onClick={() => setAllowInvoke((v) => !v)} />
                  <div style={{ padding: "12px", borderTop: "1px solid var(--rule)", display: "flex", gap: "9px" }}>
                    <FocusInput value={chatInput} onChange={(e) => setChatInput(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") sendChat(); }} disabled={chatPending} placeholder="Ask about runs, failures, the fix…" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "10px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
                    <HoverButton onClick={sendChat} disabled={chatPending} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "10px 12px", border: "none", cursor: chatPending ? "not-allowed" : "pointer", background: chatPending ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", display: "flex", alignItems: "center" }}>
                      <Icon paths={["m22 2-7 20-4-9-9-4Z", "M22 2 11 13"]} size={16} stroke="var(--ink-inverse)" width={2} />
                    </HoverButton>
                  </div>
                </div>
              </div>
                  </>
                );
              })()}
            </div>
          )}

          {/* ========== DLQ ========== */}
          {screen === "dlq" && (
            <div style={{ maxWidth: "1240px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
              <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: "24px" }}>
                <div>
                  <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Dead-letter queue</div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Failures that exhausted their retry budget. Replay re-enqueues the job on its engine.</div>
                </div>
              </div>
              {dlq.status === "loading" && <ScreenMessage tone="loading" title="Loading the dead-letter queue…" />}
              {dlq.status === "error" && <ScreenMessage tone="error" title="Could not reach the Maestro host" detail={dlq.error} onRetry={retry} />}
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
                    const busy = !!dlqBusy[d.id];
                    const rowErr = dlqRowError[d.id];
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
                          <HoverButton onClick={() => replayDlqRow(d)} disabled={busy} hoverStyle={{ borderColor: "var(--ink-muted)", background: "var(--ground-sunken)" }} style={{ padding: "7px 12px", border: "1px solid var(--rule-strong)", cursor: busy ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", fontWeight: 600, background: "transparent", color: busy ? "var(--ink-muted)" : "var(--ink)", display: "flex", alignItems: "center", gap: "6px", justifyContent: "center" }}>
                            <Icon paths={["M3 2v6h6", "M3 13a9 9 0 1 0 3-7.7L3 8"]} size={13} width={2} />{busy ? "Replaying…" : "Replay"}
                          </HoverButton>
                        </div>
                        {rowErr && (
                          <div style={{ display: "flex", alignItems: "center", gap: "12px", padding: "9px 16px 13px", borderBottom: "1px solid var(--rule)", background: rowErr.auth ? "var(--ground-raised)" : "var(--bad-dim)" }}>
                            <span style={{ fontSize: "var(--text-base)", color: rowErr.auth ? "var(--ink)" : "var(--bad)" }}>{rowErr.text}</span>
                            <div style={{ flex: 1 }} />
                            <HoverButton onClick={() => dismissDlqRowError(d.id)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ padding: "5px 10px", border: "1px solid var(--rule-strong)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", background: "transparent", color: "var(--ink-muted)" }}>Dismiss</HoverButton>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {/* ========== ARCHIVED MODULES ========== */}
          {screen === "archived" && (
            <div style={{ maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
              <div style={{ display: "flex", alignItems: "flex-start", gap: "14px" }}>
                <HoverButton onClick={() => go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", justifyContent: "center", width: "38px", height: "38px", flex: "none", marginTop: "2px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
                  <Icon paths={["M19 12H5", "M12 19l-7-7 7-7"]} size={17} width={2} />
                </HoverButton>
                <div style={{ flex: 1 }}>
                  <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Archived modules</div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Off the board, agents dormant — no watching, no cost. History is preserved; restore any of them to bring the agent back.</div>
                </div>
              </div>
              {archived.status === "ready" && archived.data.length > 0 && (
                <FocusInput value={archivedQuery} onChange={(e) => setArchivedQuery(e.target.value)} placeholder="Search archived modules…" aria-label="Search archived modules" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ width: "100%", maxWidth: "360px", padding: "10px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontSize: "var(--text-base)" }} />
              )}
              {archived.status === "loading" && <ScreenMessage tone="loading" title="Loading archived modules…" />}
              {archived.status === "error" && <ScreenMessage tone="error" title="Could not load archived modules" detail={archived.error} onRetry={retry} />}
              {archived.status === "ready" && archived.data.length === 0 && (
                <ScreenMessage tone="empty" title="No archived modules" detail="Modules you archive from their detail page land here, ready to restore." />
              )}
              {archived.status === "ready" && archived.data.length > 0 && (() => {
                const q = archivedQuery.trim().toLowerCase();
                const rows = q
                  ? archived.data.filter((m) => m.name.toLowerCase().includes(q) || (m.composer_name ?? "").toLowerCase().includes(q) || (m.runnable_ref ?? "").toLowerCase().includes(q))
                  : archived.data;
                return (
                  <div style={{ display: "flex", flexDirection: "column", gap: "9px" }}>
                    {rows.length === 0 && <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>No archived modules match “{archivedQuery.trim()}”.</span>}
                    {rows.map((m) => (
                      <div key={m.id} style={{ display: "flex", alignItems: "center", gap: "12px", padding: "12px 15px", background: "var(--ground-raised)", border: "1px solid var(--rule-strong)" }}>
                        <div style={{ minWidth: 0, flex: 1 }}>
                          <div style={{ fontSize: "var(--text-base)", color: "var(--ink)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{m.name}</div>
                          <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "3px", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{m.composer_name ?? "—"}{m.runnable_ref ? ` · ${m.runnable_ref}` : ""}</div>
                        </div>
                        <HoverButton onClick={() => void unarchiveModule(m.id)} disabled={!!unarchiveBusy[m.id]} aria-label={`Unarchive ${m.name}`} hoverStyle={{ borderColor: "var(--ink)", color: "var(--ink)" }} style={{ padding: "8px 14px", background: "none", border: "1px solid var(--rule-strong)", color: unarchiveBusy[m.id] ? "var(--ink-muted)" : "var(--ink-muted)", cursor: unarchiveBusy[m.id] ? "not-allowed" : "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)", flex: "none" }}>{unarchiveBusy[m.id] ? "Restoring…" : "Unarchive"}</HoverButton>
                      </div>
                    ))}
                    {unarchiveError && <div role="alert" style={{ fontFamily: MONO, fontSize: "var(--text-xs)", color: "var(--bad)" }}>{unarchiveError}</div>}
                  </div>
                );
              })()}
            </div>
          )}

          {/* ========== COST BREAKDOWN ========== */}
          {screen === "cost" && (
            <div style={{ maxWidth: "1040px", margin: "0 auto", display: "flex", flexDirection: "column", gap: "18px" }}>
              <div style={{ display: "flex", alignItems: "flex-start", gap: "14px" }}>
                <HoverButton onClick={() => go("fleet")} aria-label="Back to fleet" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", justifyContent: "center", width: "38px", height: "38px", flex: "none", marginTop: "2px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
                  <Icon paths={["M19 12H5", "M12 19l-7-7 7-7"]} size={17} width={2} />
                </HoverButton>
                <div style={{ flex: 1 }}>
                  <div style={{ ...DISPLAY, fontSize: "var(--text-2xl)", color: "var(--ink)" }}>Fleet LLM spend</div>
                  <div style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)", marginTop: "6px" }}>Per-agent breakdown, ranked by spend. Archived Modules are excluded. Summed from each verb&apos;s recorded LLM cost.</div>
                </div>
              </div>
              <CostPanel detailed />
            </div>
          )}

        </div>
      </main>
    </div>
  );
}

// ---- small presentational helpers ----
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

// Masthead connection-state marker for the live delta stream. Quiet when
// healthy: connected renders NOTHING — an indicator's value is warning you
// when the stream drops, not announcing that it hasn't. Only the degraded
// states surface, as a subtle dot + word.
const WS_INDICATOR_META: Record<"reconnecting" | "offline", { label: string; color: string }> = {
  reconnecting: { label: "Reconnecting", color: "var(--warn)" },
  offline: { label: "Offline", color: "var(--ink-faint)" },
};
function ConnectionIndicator({ state }: { state: "live" | "reconnecting" | "offline" }) {
  if (state === "live") return null;
  const meta = WS_INDICATOR_META[state];
  return (
    <div role="status" aria-label={`Connection: ${meta.label}`} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "0 6px", fontFamily: MONO, fontSize: "var(--text-2xs)", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)", flex: "none" }}>
      <span style={{ width: "6px", height: "6px", background: meta.color, flex: "none" }} />
      {meta.label}
    </div>
  );
}

// ---- converse presentational helpers (shared by the sidebar chat and the
// full-screen chat — same underlying `chat`/`sendMessage`, two sizes) ----

/** A single Converse turn. Error bubbles get a Retry affordance; a turn that
 * actually invoked the runnable (`ConverseResult.invoked` non-null) gets a
 * distinct marker under the reply, so an operator can't mistake a read-only
 * answer for one that ran the runnable. */
/** Stable no-op so `StreamingText`'s `onDone` dep never churns when a caller
 * omits `onStreamDone` (an inline `() => {}` would be a new value each render,
 * re-firing the reveal effect). */
const NOOP = () => {};

/** Typewriter reveal for a live agent reply. When `active`, animates the text
 * in from empty over a short, length-bounded duration (respecting the reader's
 * reduced-motion preference); when inactive it renders whole immediately, so
 * rehydrated history never re-animates. The revealed slice is fed through
 * `RichText` so code/lists still render — only the final slice is a complete
 * string, so partial markdown flickers are momentary and rare in chat prose. */
function StreamingText({ text, active, onDone }: { text: string; active: boolean; onDone: () => void }) {
  const reduceMotion =
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  // Lazy initializer (never a synchronous setState in an effect): start empty
  // only for an active, motion-OK reveal; otherwise start whole.
  const [shown, setShown] = useState(() => (active && !reduceMotion ? 0 : text.length));

  useEffect(() => {
    if (!active || reduceMotion) return; // inactive/reduced: already whole
    let raf = 0;
    let cancelled = false;
    const total = text.length;
    const duration = Math.min(900, Math.max(250, total * 6)); // ~6ms/char, capped
    let start = 0;
    const step = (now: number) => {
      if (cancelled) return;
      if (start === 0) start = now;
      const t = Math.min(1, (now - start) / duration);
      setShown(Math.floor(t * total));
      if (t < 1) raf = requestAnimationFrame(step);
      else { setShown(total); onDone(); }
    };
    raf = requestAnimationFrame(step);
    return () => { cancelled = true; if (raf) cancelAnimationFrame(raf); };
  }, [active, reduceMotion, text, onDone]);

  // `!active` renders whole — covers reduced-motion, rehydrated history, and the
  // case where the shared streamKey is cleared by another mounted instance
  // mid-reveal (so this one snaps to full rather than freezing on a slice).
  return <RichText text={!active || shown >= text.length ? text : text.slice(0, shown)} />;
}

function ChatBubble({ m, onRetry, size, stream, onStreamDone }: { m: ChatMsg; onRetry: (text: string) => void; size: "lg" | "sm"; stream?: boolean; onStreamDone?: () => void }) {
  const isUser = m.role === "user";
  const lg = size === "lg";
  // Zone chip only when the zone is actually KNOWN (live turns carry it;
  // rehydrated invoke markers don't) — never fabricate a green claim.
  const invokeZone = m.zone != null ? D.zoneMeta(m.zone) : null;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: lg ? "5px" : "4px", alignItems: isUser ? "flex-end" : "flex-start" }}>
      <span style={{ fontFamily: MONO, fontSize: lg ? "10px" : "9.5px", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)" }}>{m.error ? "error" : m.role}</span>
      <div style={{
        maxWidth: lg ? "680px" : "90%", minWidth: 0, padding: lg ? "13px 16px" : "10px 13px", fontSize: lg ? "var(--text-base)" : "1rem", lineHeight: lg ? 1.6 : 1.5, background: m.error ? "var(--bad-dim)" : isUser ? "var(--ground-sunken)" : "var(--ground-raised)", border: `1px solid ${m.error ? "var(--bad)" : isUser ? "var(--rule)" : "var(--rule)"}`, color: m.error ? "var(--bad)" : "var(--ink)", overflowWrap: "anywhere" }}>
        {/* Agent replies render as sanitized rich content (fenced/inline code,
            lists) — user text and error copy stay verbatim plain text. A fresh
            live reply is typewriter-revealed; history renders whole. */}
        {!isUser && !m.error ? <StreamingText text={m.text} active={!!stream} onDone={onStreamDone ?? NOOP} /> : m.text}
        {m.error && m.retryText && (
          <div style={{ marginTop: "9px" }}>
            <HoverButton onClick={() => onRetry(m.retryText!)} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ padding: "5px 11px", border: "1px solid var(--bad)", background: "transparent", color: "var(--bad)", cursor: "pointer", font: "inherit", fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600 }}>Retry</HoverButton>
          </div>
        )}
      </div>
      {m.invoked && (
        <div style={{ fontFamily: MONO, display: "flex", alignItems: "center", gap: "6px", fontSize: "var(--text-2xs)", color: "var(--ink)" }}>
          <Icon paths={["M13 2 3 14h7l-1 8 10-12h-7z"]} size={11} stroke="var(--good)" width={2} />
          invoked the runnable
          {invokeZone && <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", padding: "1px 7px", background: "var(--ground-raised)", border: `1px solid ${invokeZone.c}`, color: "var(--ink)" }}>{invokeZone.label} zone</span>}
        </div>
      )}
      {!m.invoked && !isUser && !m.error && m.invokeAllowed === false && (
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)" }}>read-only turn — invoke was not permitted (Allow invoke is off)</div>
      )}
    </div>
  );
}

/** Pending/awaiting-reply indicator — mirrors `ChatBubble`'s agent styling so
 * it reads as "the agent's turn is in flight", not a separate UI language. */
function TypingBubble({ size }: { size: "lg" | "sm" }) {
  const lg = size === "lg";
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: lg ? "5px" : "4px", alignItems: "flex-start" }}>
      <span style={{ fontFamily: MONO, fontSize: lg ? "10px" : "9.5px", letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", color: "var(--ink-muted)" }}>agent</span>
      <div style={{ padding: lg ? "13px 16px" : "10px 13px", fontSize: lg ? "var(--text-base)" : "1rem", background: "var(--ground-sunken)", border: "1px solid var(--rule)", color: "var(--ink-muted)" }}>Thinking…</div>
    </div>
  );
}

/** Governance surface for Converse: default OFF, explicit per-toggle label so
 * an operator can't miss that flipping it lets the agent actually run the
 * runnable (not just answer questions about it). */
function AllowInvokeToggle({ on, onClick }: { on: boolean; onClick: () => void }) {
  return (
    <HoverButton onClick={onClick} aria-pressed={on} hoverStyle={{ background: "var(--ground-sunken)" }} style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px", width: "100%", padding: "9px 16px", background: "none", border: "none", borderTop: "1px solid var(--rule)", cursor: "pointer", font: "inherit", textAlign: "left" }}>
      <div style={{ minWidth: 0 }}>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, color: "var(--ink)" }}>Allow invoke</div>
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "1px" }}>{on ? "On — the agent may run this runnable this turn." : "Off — read-only replies only."}</div>
      </div>
      <span style={{ width: "32px", height: "17px", background: on ? "var(--ink)" : "var(--ink-faint)", flex: "none", padding: "2px", transition: "background 140ms" }}>
        <span style={{ display: "block", width: "13px", height: "13px", background: "var(--ground-raised)", transform: on ? "translateX(15px)" : "translateX(0)", transition: "transform 140ms" }} />
      </span>
    </HoverButton>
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

function SettingRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "14px", padding: "11px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule)" }}>
      <span style={{ fontSize: "var(--text-base)", color: "var(--ink-muted)" }}>{label}</span>
      {children}
    </div>
  );
}

function Toggle({ label, on, onClick }: { label: string; on: boolean; onClick: () => void }) {
  return (
    <HoverButton onClick={onClick} hoverStyle={{ borderColor: "var(--rule)" }} style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "14px", padding: "12px 13px", background: "var(--ground-sunken)", border: "1px solid var(--rule)", cursor: "pointer", font: "inherit", fontFamily: MONO, textAlign: "left" }}>
      <span style={{ fontSize: "var(--text-base)", color: "var(--ink)" }}>{label}</span>
      <span style={{ width: "34px", height: "18px", background: on ? "var(--ink)" : "var(--ink-faint)", flex: "none", padding: "2px", transition: "background 140ms" }}>
        <span style={{ display: "block", width: "14px", height: "14px", background: "var(--ground-raised)", transform: on ? "translateX(16px)" : "translateX(0)", transition: "transform 140ms" }} />
      </span>
    </HoverButton>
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

/**
 * Shared loading / error / empty placeholder for a screen's data region.
 * Minimal, on-theme with the rest of the console — not a redesign.
 */
function ScreenMessage({ tone, title, detail, onRetry, action }: { tone: "loading" | "error" | "empty"; title: string; detail?: string; onRetry?: () => void; action?: React.ReactNode }) {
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
