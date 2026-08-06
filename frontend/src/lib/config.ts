/**
 * Runtime configuration for talking to the Maestro orchestrator host.
 *
 * Both values are read from NEXT_PUBLIC_* env vars (see .env.example) so the
 * same build can point at a local host, a container, or a deployed host without
 * recompiling. Defaults target the docker-compose host mapping (8002:8002).
 *
 * NOTE (host port gotcha): docker-compose publishes the host on :8002. If you
 * run the host directly with uvicorn instead of the container, it may be on a
 * different port (e.g. :8088) — set NEXT_PUBLIC_API_BASE accordingly.
 */

export const API_BASE: string =
  process.env.NEXT_PUBLIC_API_BASE?.replace(/\/$/, "") ?? "http://localhost:8002";

/** WebSocket URL for the live delta stream (§7 `/ws`). */
export const WS_URL: string =
  process.env.NEXT_PUBLIC_WS_URL ??
  API_BASE.replace(/^http/, "ws") + "/ws";
