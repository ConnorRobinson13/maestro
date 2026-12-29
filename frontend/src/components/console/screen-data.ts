"use client";

/**
 * The cockpit's stale-response invariant, with a single owner.
 *
 * ONE RULE: a response may only be written while the identity it was fetched
 * for is still the identity on screen. Everything a screen needs — fetch,
 * guard, adapt and store — lives behind `useScreenData`, keyed on that
 * identity ("fleet", "module:7", "proposal:3001"). A slow module fetch that
 * lands after the operator has opened a different module, a WS-triggered
 * refresh that resolves after they navigated away: dropped, never rendered.
 *
 * The mount fetch and the silent background refresh are the SAME call. A
 * refresh re-runs the one fetch effect, so there is exactly one fetch body and
 * exactly one guard per screen, and adding a screen is one `ScreenSource`.
 *
 * The guard lives in the effect's own lifecycle (`live`), so it needs no ref
 * mirroring what is on screen: React tears the run down when the key changes.
 */

import { useCallback, useEffect, useState } from "react";
import * as api from "@/lib/api";

/** A screen slot's three states. */
export type Load<T> =
  | { status: "loading" }
  | { status: "error"; error: string }
  | { status: "ready"; data: T };

/**
 * Identity of what is on screen. Same key = same data; a different key is a
 * different screen and invalidates anything still in flight for the old one.
 *
 * Branded, because a mistyped key would not fail — it would quietly mean
 * "some other screen" and drop every response. Keys come from `screenKey`
 * below and nowhere else.
 */
declare const brand: unique symbol;
export type ScreenKey = string & { readonly [brand]: "screen-key" };
const asKey = (s: string) => s as ScreenKey;

/** The console's screen identities, in one place. */
export const screenKey = {
  fleet: asKey("fleet"),
  dlq: asKey("dlq"),
  archived: asKey("archived"),
  module: (id: number) => asKey(`module:${id}`),
  proposal: (id: number) => asKey(`proposal:${id}`),
  /** The memory panel re-fetches per search, so the query is part of its identity. */
  memory: (moduleId: number, query: string) => asKey(`module:${moduleId}/memory:${query}`),
  ledger: (moduleId: number) => asKey(`module:${moduleId}/ledger`),
};

/** What to fetch, and the identity it is being fetched under. */
export interface ScreenSource<T> {
  key: ScreenKey;
  /** Fetches AND adapts — the slot stores exactly what the screen renders. */
  fetch: () => Promise<T>;
}

export interface ScreenData<T> {
  /** What the screen renders. `loading` until this key's own fetch lands. */
  state: Load<T>;
  /** Operator-visible refetch (Retry, entering a screen): blank, then fetch. */
  reload: () => void;
  /**
   * Background refetch — no loading flash, last-known data survives a failure.
   * Pass `forKey` when the caller only cares about one identity (a WS event
   * about a single module): the refetch is skipped unless that is what the
   * caller was looking at. The guard does not rest on this — a refetch always
   * targets whatever is on screen now, and a late response is dropped either
   * way; `forKey` only spares a request nobody asked for.
   */
  refresh: (forKey?: ScreenKey) => void;
  /** Rewrite the data already on screen (a row replaced in place after a write). */
  update: (next: (cur: Load<T>) => Load<T>) => void;
}

/** Best-effort message for a failed fetch — surfaced in the error state. */
export function describeError(err: unknown): string {
  if (err instanceof api.ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return "Unknown error";
}

const LOADING: Load<never> = { status: "loading" };

/** The stored slot. `key` is the identity the stored state was fetched for. */
interface Slot<T> {
  key: ScreenKey | null;
  state: Load<T>;
}

/** Nothing fetched yet for anything — renders as `loading` under every key. */
const BLANK: Slot<never> = { key: null, state: LOADING };

/**
 * Fetch, guard, adapt and store one screen's data.
 *
 * `source` must be memoized on exactly the values its `key` encodes: the hook
 * re-fetches when the source object changes, and the key is what the guard
 * compares. `null` means this screen isn't showing — nothing is fetched.
 */
export function useScreenData<T>(source: ScreenSource<T> | null): ScreenData<T> {
  const [slot, setSlot] = useState<Slot<T>>(BLANK);
  // Bumped to re-run the fetch under an unchanged key (Retry, WS refresh).
  const [tick, setTick] = useState(0);
  const key = source?.key ?? null;

  useEffect(() => {
    if (source === null) return;
    const { key: fetchedFor, fetch } = source;
    // THE guard. React tears this run down when the key changes or a refetch
    // supersedes it, so a response that arrives after that writes nothing.
    let live = true;
    fetch().then(
      (data) => {
        if (live) setSlot({ key: fetchedFor, state: { status: "ready", data } });
      },
      (err) => {
        if (!live) return;
        const error = describeError(err);
        // Surface the failure only when there is nothing to keep. That single
        // rule is what makes the mount fetch and the silent refresh the same
        // code: on mount the slot is blank, so the error shows; on a
        // background refresh the last-known data stays put.
        setSlot((prev) =>
          prev.key === fetchedFor && prev.state.status !== "loading"
            ? prev
            : { key: fetchedFor, state: { status: "error", error } },
        );
      },
    );
    return () => {
      live = false;
    };
  }, [source, tick]);

  const reload = useCallback(() => {
    setSlot(BLANK);
    setTick((t) => t + 1);
  }, []);

  const refresh = useCallback(
    (forKey?: ScreenKey) => {
      if (key === null) return;
      if (forKey !== undefined && forKey !== key) return;
      setTick((t) => t + 1);
    },
    [key],
  );

  const update = useCallback(
    (next: (cur: Load<T>) => Load<T>) => {
      setSlot((prev) => (prev.key !== null && prev.key === key ? { key: prev.key, state: next(prev.state) } : prev));
    },
    [key],
  );

  // Read-side half of the guard: data stored under another key is not this
  // screen's data, so it never renders.
  return { state: slot.key !== null && slot.key === key ? slot.state : LOADING, reload, refresh, update };
}
