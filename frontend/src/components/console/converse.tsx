"use client";

/**
 * Converse: one chat thread per Module.
 *
 * `useConverse` belongs to the console and not to the module screen, because a
 * thread and a reply still on its way both survive leaving that screen. The side
 * panel and the full-screen view are the same thread at two sizes.
 */

import React, { useCallback, useEffect, useRef, useState } from "react";
import * as api from "@/lib/api";
import type { Zone as WireZone } from "@/lib/types";
import * as D from "./viewmodel";
import { FocusInput, HoverButton, Icon } from "./ui";
import { RichText } from "./richtext";
import { actionErrorText, MONO } from "./shared";

/** A single Converse turn. `invoked` means the turn ran the script: "ok", "failed",
 * "unknown" when the engine stopped answering, or "past" for a run read back from
 * history. `notInvoked` is why a run that was asked for did not start.
 * `invokeAllowed` is false on a read-only turn. `error` marks a failed turn, with
 * a retry. `sid` tags a fresh reply so it is typed out once; history has none. */
interface ChatMsg { role: string; text: string; invoked?: "ok" | "failed" | "unknown" | "past"; notInvoked?: string; zone?: WireZone; invokeAllowed?: boolean; error?: boolean; retryText?: string; sid?: number }

/** The greeting a module's converse thread starts from. A module with no
 * in-session messages yet shows exactly this — never another module's thread.
 * Read-only: appends always build a fresh array, never mutate this. */
const CHAT_SEED: ChatMsg[] = [
  { role: "agent", text: "I'm this module's operator agent. Ask me about its runs, failures, or any proposal I've drafted." },
];

/** Who the full-screen view is talking to. */
interface Agent { composer: string; name: string }

export interface Converse {
  thread: ChatMsg[];
  input: string;
  setInput: (text: string) => void;
  /** Off unless the operator turns it on: replies are read-only by default. */
  allowInvoke: boolean;
  toggleInvoke: () => void;
  pending: boolean;
  send: (text: string) => void;
  /** The one reply being typed out, by `sid`. */
  streamKey: number | null;
  endStream: () => void;
  /** Set while the full-screen view is open. */
  expanded: Agent | null;
  expand: (agent: Agent) => void;
  collapse: () => void;
}

/** The thread of the Module on screen, or of none. `visit` changes each time a
 * screen is opened, and a thread with nothing in it is read again then. */
export function useConverse(moduleId: number | null, visit: number): Converse {
  const [chatByModule, setChatByModule] = useState<Record<number, ChatMsg[]>>({});
  const chat = moduleId != null ? (chatByModule[moduleId] ?? CHAT_SEED) : CHAT_SEED;
  const [chatInput, setChatInput] = useState("");
  // Governance surface: OFF by default — the agent replies read-only unless
  // the operator explicitly opts a turn into letting it invoke the runnable.
  // It holds for one message and one visit: it turns itself off on sending, and
  // cannot be left on to run another Module's script.
  const [armedFor, setArmedFor] = useState<number | null>(null);
  const allowInvoke = armedFor === visit;
  const [chatPending, setChatPending] = useState(false);
  // Typewriter reveal: `streamKey` names the single agent reply currently being
  // revealed (matched against a message's `sid`); it's cleared when the reveal
  // finishes so a remount (module switch, chat expand) shows the reply whole.
  const [streamKey, setStreamKey] = useState<number | null>(null);
  const streamSeq = useRef(0);
  const clearStream = useCallback(() => setStreamKey(null), []);
  const [expanded, setExpanded] = useState<Agent | null>(null);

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
    setArmedFor(null);
    setChatPending(true);
    try {
      const result = await api.converse(mid, v, allowInvoke);
      // React 18 batches these two setStates into one commit, so the reply
      // bubble mounts with its reveal already active (no whole-then-reanimate
      // flash on first paint).
      const sid = (streamSeq.current += 1);
      const run = result.invoked;
      const invoked = !run ? undefined : run.success === null ? "unknown" : run.success ? "ok" : "failed";
      append({ role: "agent", text: result.reply, invoked, notInvoked: result.not_invoked ?? undefined, zone: result.zone, invokeAllowed: allowInvoke, sid });
      setStreamKey(sid);
    } catch (err) {
      append({ role: "agent", text: actionErrorText(err), error: true, retryText: v });
    } finally {
      setChatPending(false);
    }
  }, [moduleId, chatPending, allowInvoke]);

  // ---- converse history rehydration (U-17): a module's thread survives
  // reload by re-reading its `conversation` events (module_agent.converse
  // persists {message, reply}; invoke() persists {invoked, ...}). An existing
  // in-session thread ALWAYS wins — rehydration only seeds an empty one, so
  // it can never clobber messages sent this session (H-03 isolation holds:
  // events are fetched per-module and written under that module's key). ----
  useEffect(() => {
    if (moduleId == null) return;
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
            if (p.invoked === true) history.push({ role: "agent", text: e.summary ?? "invoked the runnable", invoked: "past" });
          }
          if (history.length === 0) return m; // keep the lazy CHAT_SEED default
          return { ...m, [mid]: [...CHAT_SEED, ...history] };
        });
      })
      .catch(() => { /* history is best-effort — the seed greeting remains */ });
    return () => { cancelled = true; };
  }, [moduleId, visit]);
  return {
    thread: chat,
    input: chatInput,
    setInput: setChatInput,
    allowInvoke,
    toggleInvoke: useCallback(() => setArmedFor((v) => (v === visit ? null : visit)), [visit]),
    pending: chatPending,
    send: useCallback((text: string) => { void sendMessage(text); }, [sendMessage]),
    streamKey,
    endStream: clearStream,
    expanded,
    expand: setExpanded,
    collapse: useCallback(() => setExpanded(null), []),
  };
}

/** Beside the module's detail. */
export function ConversePanel({ converse: c, agent }: { converse: Converse; agent: Agent }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", border: "1px solid var(--rule)", background: "var(--ground-raised)", height: "560px", position: "sticky", top: "84px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: "9px", padding: "13px 16px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
        <Icon paths={["M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"]} size={15} stroke="var(--ink-muted)" />
        <span style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>Converse with {agent.composer}</span>
        <div style={{ flex: 1 }} />
        <HoverButton onClick={() => c.expand(agent)} aria-label="Expand chat" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ width: "26px", height: "26px", display: "flex", alignItems: "center", justifyContent: "center", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)" }}>
          <Icon paths={["M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"]} size={14} />
        </HoverButton>
      </div>
      <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "16px", display: "flex", flexDirection: "column", gap: "12px" }}>
        {c.thread.map((m, i) => (
          <ChatBubble key={i} m={m} onRetry={c.send} size="sm" stream={m.sid != null && m.sid === c.streamKey} onStreamDone={c.endStream} />
        ))}
        {c.pending && <TypingBubble size="sm" />}
      </div>
      <AllowInvokeToggle on={c.allowInvoke} onClick={c.toggleInvoke} />
      <div style={{ padding: "12px", borderTop: "1px solid var(--rule)", display: "flex", gap: "9px" }}>
        <FocusInput value={c.input} onChange={(e) => c.setInput(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") c.send(c.input); }} disabled={c.pending} placeholder="Ask about runs, failures, the fix…" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "10px 12px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
        <HoverButton onClick={() => c.send(c.input)} disabled={c.pending} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "10px 12px", border: "none", cursor: c.pending ? "not-allowed" : "pointer", background: c.pending ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", display: "flex", alignItems: "center" }}>
          <Icon paths={["m22 2-7 20-4-9-9-4Z", "M22 2 11 13"]} size={16} stroke="var(--ink-inverse)" width={2} />
        </HoverButton>
      </div>
    </div>
  );
}

/** The same thread over the whole window. */
export function ConverseFullScreen({ converse: c, agent }: { converse: Converse; agent: Agent }) {
  return (
    <div style={{ position: "fixed", inset: 0, zIndex: 60, background: "var(--scrim)", display: "flex", flexDirection: "column", padding: "28px" }}>
      <div style={{ flex: 1, minHeight: 0, width: "100%", maxWidth: "920px", margin: "0 auto", display: "flex", flexDirection: "column", background: "var(--ground-raised)", border: "1px solid var(--rule)" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "11px", padding: "16px 20px", borderBottom: "1px solid var(--rule)", background: "var(--ground-sunken)" }}>
          <Icon paths={["M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"]} size={17} stroke="var(--ink-muted)" />
          <div>
            <div style={{ fontSize: "var(--text-base)", fontWeight: 700, color: "var(--ink)" }}>Converse with {agent.composer}</div>
            <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "2px" }}>{agent.name} · operator agent</div>
          </div>
          <div style={{ flex: 1 }} />
          <HoverButton onClick={() => c.collapse()} aria-label="Collapse chat" hoverStyle={{ borderColor: "var(--ink-muted)", color: "var(--ink)" }} style={{ display: "flex", alignItems: "center", gap: "7px", padding: "7px 12px", background: "none", border: "1px solid var(--rule-strong)", cursor: "pointer", color: "var(--ink-muted)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-xs)" }}>
            <Icon paths={["M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"]} size={14} />Minimize
          </HoverButton>
        </div>
        <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px", display: "flex", flexDirection: "column", gap: "16px" }}>
          {c.thread.map((m, i) => (
            <ChatBubble key={i} m={m} onRetry={c.send} size="lg" stream={m.sid != null && m.sid === c.streamKey} onStreamDone={c.endStream} />
          ))}
          {c.pending && <TypingBubble size="lg" />}
        </div>
        <AllowInvokeToggle on={c.allowInvoke} onClick={c.toggleInvoke} />
        <div style={{ padding: "16px 20px", borderTop: "1px solid var(--rule)", display: "flex", gap: "10px" }}>
          <FocusInput value={c.input} onChange={(e) => c.setInput(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") c.send(c.input); }} disabled={c.pending} placeholder="Ask about runs, failures, the fix…" focusStyle={{ borderColor: "var(--ink-muted)" }} style={{ flex: 1, padding: "13px 15px", background: "var(--ground-sunken)", border: "1px solid var(--rule-strong)", color: "var(--ink)", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)" }} />
          <HoverButton onClick={() => c.send(c.input)} disabled={c.pending} hoverStyle={{ background: "var(--ink-muted)" }} style={{ padding: "13px 18px", border: "none", cursor: c.pending ? "not-allowed" : "pointer", background: c.pending ? "var(--ink-faint)" : "var(--ink)", color: "var(--ink-inverse)", display: "flex", alignItems: "center", gap: "8px", font: "inherit", fontFamily: MONO, fontSize: "var(--text-sm)", fontWeight: 600 }}>
            {c.pending ? "Sending…" : "Send"}<Icon paths={["m22 2-7 20-4-9-9-4Z", "M22 2 11 13"]} size={15} stroke="var(--ink-inverse)" width={2} />
          </HoverButton>
        </div>
      </div>
    </div>
  );
}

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

const RUN_LABEL: Record<NonNullable<ChatMsg["invoked"]>, string> = {
  ok: "invoked the runnable",
  past: "invoked the runnable",
  failed: "invoked the runnable — the run failed",
  unknown: "invoked the runnable — no answer yet, it may still be running",
};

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
          <Icon paths={["M13 2 3 14h7l-1 8 10-12h-7z"]} size={11} stroke={m.invoked === "failed" ? "var(--bad)" : m.invoked === "unknown" ? "var(--warn)" : "var(--good)"} width={2} />
          {RUN_LABEL[m.invoked]}
          {invokeZone && <span style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", fontWeight: 600, letterSpacing: "var(--tracking-wide)", textTransform: "uppercase", padding: "1px 7px", background: "var(--ground-raised)", border: `1px solid ${invokeZone.c}`, color: "var(--ink)" }}>{invokeZone.label} zone</span>}
        </div>
      )}
      {m.notInvoked && (
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink)" }}>not run — {m.notInvoked}</div>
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
        <div style={{ fontFamily: MONO, fontSize: "var(--text-2xs)", color: "var(--ink-muted)", marginTop: "1px" }}>{on ? "On — your next message runs this script. Put arguments in it as JSON." : "Off — read-only replies only."}</div>
      </div>
      <span style={{ width: "32px", height: "17px", background: on ? "var(--ink)" : "var(--ink-faint)", flex: "none", padding: "2px", transition: "background 140ms" }}>
        <span style={{ display: "block", width: "13px", height: "13px", background: "var(--ground-raised)", transform: on ? "translateX(15px)" : "translateX(0)", transition: "transform 140ms" }} />
      </span>
    </HoverButton>
  );
}
