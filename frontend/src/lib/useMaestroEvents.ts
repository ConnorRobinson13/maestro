"use client";

/**
 * React hook for the Maestro live delta stream (§7 `/ws`).
 *
 * Subscribes to the host WebSocket, parses each envelope into the typed
 * `MaestroEvent` union, and invokes `onEvent`. Auto-reconnects with backoff.
 * This is plumbing — the design phase decides what to do with each event
 * (refetch, toast, animate, etc.).
 *
 * Usage:
 *   useMaestroEvents((evt) => {
 *     if (evt.type === "proposal_applied") refetch();
 *   });
 */

import { useEffect, useRef } from "react";
import { WS_URL } from "./config";
import type { MaestroEvent } from "./types";

export type ConnectionState = "connecting" | "open" | "closed";

interface Options {
  /** Disable the connection (e.g. while a token is being entered). */
  enabled?: boolean;
  /** Notified on connection-state changes. */
  onState?: (state: ConnectionState) => void;
}

export function useMaestroEvents(
  onEvent: (event: MaestroEvent) => void,
  opts: Options = {},
): void {
  const { enabled = true, onState } = opts;

  // Keep the latest callbacks in refs so reconnection logic doesn't depend on
  // referentially-unstable props (no churn of the socket on every render).
  const onEventRef = useRef(onEvent);
  const onStateRef = useRef(onState);

  // Sync the latest callbacks into refs after render (React 19 disallows
  // mutating refs during render).
  useEffect(() => {
    onEventRef.current = onEvent;
    onStateRef.current = onState;
  });

  useEffect(() => {
    if (!enabled) return;

    let ws: WebSocket | null = null;
    let closed = false;
    let retry = 0;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

    const connect = () => {
      onStateRef.current?.("connecting");
      ws = new WebSocket(WS_URL);

      ws.onopen = () => {
        retry = 0;
        onStateRef.current?.("open");
      };

      ws.onmessage = (msg) => {
        try {
          const envelope = JSON.parse(msg.data) as MaestroEvent;
          if (envelope && typeof envelope.type === "string") {
            onEventRef.current(envelope);
          }
        } catch {
          // Ignore malformed frames rather than tearing down the stream.
        }
      };

      ws.onclose = () => {
        onStateRef.current?.("closed");
        if (closed) return;
        // Exponential backoff capped at 10s.
        const delay = Math.min(10_000, 500 * 2 ** retry);
        retry += 1;
        reconnectTimer = setTimeout(connect, delay);
      };

      ws.onerror = () => {
        // onclose fires next and handles reconnection.
        ws?.close();
      };
    };

    connect();

    return () => {
      closed = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      ws?.close();
    };
  }, [enabled]);
}
