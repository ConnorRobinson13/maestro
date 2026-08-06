/**
 * The client's error modes, exercised through `fetch` — no console, no React.
 *
 * The cockpit branches on TWO governance-critical failures: a rollback refused
 * because the engine drifted (force is offered) and a write refused for a
 * missing operator token (the token prompt is shown). Both are types the client
 * raises here, so no caller has to re-derive them from a response body's shape.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  DriftConflictError,
  OperatorAuthRequiredError,
  listModules,
  reloadRegistry,
  rollbackProposal,
} from "../api";
import type { ApplyOutcome } from "../types";

/** Stub `fetch` with one canned response (body serialized as the host would). */
function respondWith(status: number, body: unknown): void {
  const text = body === undefined ? "" : JSON.stringify(body);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: status >= 200 && status < 300,
      status,
      statusText: "Error",
      text: async () => text,
    })),
  );
}

const driftOutcome: ApplyOutcome = {
  status: "conflict",
  zone: "red",
  proposal_id: 3001,
  snapshot_id: 9,
  new_version: null,
  reason: "engine changed since apply (live hash differs from snapshot)",
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("operator auth", () => {
  it("raises OperatorAuthRequiredError when a gated write comes back 401", async () => {
    respondWith(401, { detail: "Unauthorized" });

    const err = await reloadRegistry().catch((e: unknown) => e);

    expect(err).toBeInstanceOf(OperatorAuthRequiredError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as OperatorAuthRequiredError).status).toBe(401);
    expect((err as OperatorAuthRequiredError).reason).toBe("Unauthorized");
    expect((err as Error).name).toBe("OperatorAuthRequiredError");
  });

  it("leaves a 401 on an open read as a plain ApiError — nothing was gated", async () => {
    respondWith(401, { detail: "Unauthorized" });

    const err = await listModules().catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(OperatorAuthRequiredError);
  });
});

describe("drift conflict", () => {
  it("raises DriftConflictError for the rollback guard's raw conflict outcome", async () => {
    respondWith(409, driftOutcome);

    const err = await rollbackProposal(3001).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(DriftConflictError);
    expect((err as DriftConflictError).status).toBe(409);
    expect((err as DriftConflictError).outcome).toEqual(driftOutcome);
    expect((err as DriftConflictError).reason).toBe(driftOutcome.reason);
    expect((err as Error).name).toBe("DriftConflictError");
  });

  it("leaves the rollback route's OTHER 409s as plain ApiErrors — they are not drift", async () => {
    // The status guard ("only an applied proposal can be rolled back") and the
    // "agent not loaded" guard are plain HTTPExceptions. Forcing would just
    // re-hit them, so they must never read as drift.
    respondWith(409, {
      detail: "proposal is rejected — only an applied proposal can be rolled back",
    });

    const err = await rollbackProposal(3001).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(DriftConflictError);
    expect((err as ApiError).reason).toBe(
      "proposal is rejected — only an applied proposal can be rolled back",
    );
  });

  it("still detects drift when the outcome arrives wrapped in `detail`", async () => {
    // The host sends the outcome at the top level today. This pins the check to
    // the same unwrapped `detail` the rest of the error path reads, so the
    // force panel cannot silently stop appearing if that wrapper ever shows up.
    respondWith(409, { detail: driftOutcome });

    const err = await rollbackProposal(3001).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(DriftConflictError);
    expect((err as DriftConflictError).outcome).toEqual(driftOutcome);
    expect((err as DriftConflictError).reason).toBe(driftOutcome.reason);
  });

  it("does not read a non-409 conflict outcome as an error at all", async () => {
    // A conflict the host returns with 200 (approve/apply) is a normal result:
    // the caller renders the outcome, it never throws.
    respondWith(200, driftOutcome);

    await expect(rollbackProposal(3001)).resolves.toEqual(driftOutcome);
  });
});

describe("ApiError.reason", () => {
  it("unwraps a string detail", async () => {
    respondWith(502, { detail: "engine 'windmill' unreachable (ConnectError)" });

    const err = (await reloadRegistry().catch((e: unknown) => e)) as ApiError;

    expect(err.reason).toBe("engine 'windmill' unreachable (ConnectError)");
  });

  it("unwraps the `reason` field of an object body", async () => {
    respondWith(409, driftOutcome);

    const err = (await rollbackProposal(3001).catch((e: unknown) => e)) as ApiError;

    expect(err.reason).toBe(driftOutcome.reason);
  });

  it("falls back to the request summary when the body carries no reason", async () => {
    respondWith(500, { oops: true });

    const err = (await reloadRegistry().catch((e: unknown) => e)) as ApiError;

    expect(err.reason).toBe(err.message);
    expect(err.message).toContain("500");
  });
});
