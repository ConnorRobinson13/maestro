"use client";

/**
 * What outlives a screen.
 *
 * A screen owns its own state and loses it when the operator leaves. Two things
 * must not go with it: the live event stream, which is one socket for the whole
 * console, and a write already on its way to the host. Leaving a screen and
 * coming back must still find the button busy, or it could be pressed twice.
 */

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useMaestroEvents, type ConnectionState } from "@/lib/useMaestroEvents";
import type { MaestroEvent } from "@/lib/types";

type Listener = (evt: MaestroEvent) => void;

interface Session {
  subscribe: (listener: Listener) => () => void;
  busy: (key: string) => boolean;
  run: (key: string, write: () => Promise<void>) => Promise<void>;
}

const SessionContext = createContext<Session | null>(null);

function useSession(): Session {
  const session = useContext(SessionContext);
  if (session === null) throw new Error("console screens must render inside <SessionProvider>");
  return session;
}

export function SessionProvider({ onState, children }: { onState: (state: ConnectionState) => void; children: React.ReactNode }) {
  const listeners = useRef(new Set<Listener>());
  const onEvent = useCallback((evt: MaestroEvent) => {
    for (const listener of [...listeners.current]) listener(evt);
  }, []);
  useMaestroEvents(onEvent, { onState });

  const subscribe = useCallback((listener: Listener) => {
    const all = listeners.current;
    all.add(listener);
    return () => { all.delete(listener); };
  }, []);

  // The ref decides, the state renders: two clicks in one frame both see the
  // state from before the first.
  const running = useRef(new Set<string>());
  const [inFlight, setInFlight] = useState<ReadonlySet<string>>(new Set());
  const run = useCallback(async (key: string, write: () => Promise<void>) => {
    if (running.current.has(key)) return;
    running.current.add(key);
    setInFlight(new Set(running.current));
    try {
      await write();
    } finally {
      running.current.delete(key);
      setInFlight(new Set(running.current));
    }
  }, []);

  const session = useMemo<Session>(
    () => ({ subscribe, run, busy: (key) => inFlight.has(key) }),
    [subscribe, run, inFlight],
  );
  return <SessionContext.Provider value={session}>{children}</SessionContext.Provider>;
}

/** Hear every live event for as long as the caller is on screen. */
export function useLiveEvents(listener: Listener): void {
  const { subscribe } = useSession();
  useEffect(() => subscribe(listener), [subscribe, listener]);
}

/**
 * Writes to the host, by name. `run` does nothing while a write of the same name
 * is under way, and `busy` says whether one is, whichever visit started it.
 */
export function useWrites(): Pick<Session, "busy" | "run"> {
  return useSession();
}
