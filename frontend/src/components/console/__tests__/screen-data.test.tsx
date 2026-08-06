import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useScreenData, screenKey, type ScreenSource } from "../screen-data";
import * as api from "@/lib/api";

/**
 * The stale-response invariant, tested at its own seam — no console mounted.
 *
 * Every case here is the same question asked from a different angle: can a
 * response that was fetched for one screen identity ever reach a different
 * one? The console has ~20 call sites that used to answer that question in
 * four different idioms; this file is where the answer now lives.
 */

/** A promise whose settling this test controls, so races are deterministic. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Renders the hook over a mutable source, the way the console re-keys it. */
function renderScreen<T>(initial: ScreenSource<T> | null) {
  return renderHook(({ source }: { source: ScreenSource<T> | null }) => useScreenData(source), {
    initialProps: { source: initial },
  });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("the stale-response guard", () => {
  it("drops a response that lands after the operator opened another module", async () => {
    const slow = deferred<string>();
    const fresh = deferred<string>();
    const view = renderScreen<string>({ key: screenKey.module(1), fetch: () => slow.promise });

    // Operator navigates to module 2 while module 1 is still in flight.
    view.rerender({ source: { key: screenKey.module(2), fetch: () => fresh.promise } });
    await act(async () => {
      fresh.resolve("module 2");
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: "module 2" });

    // Module 1's answer finally arrives. It must not clobber the screen.
    await act(async () => {
      slow.resolve("module 1");
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: "module 2" });
  });

  it("drops a late FAILURE for a screen the operator has left", async () => {
    const slow = deferred<string>();
    const fresh = deferred<string>();
    const view = renderScreen<string>({ key: screenKey.module(1), fetch: () => slow.promise });

    view.rerender({ source: { key: screenKey.module(2), fetch: () => fresh.promise } });
    await act(async () => {
      fresh.resolve("module 2");
    });
    await act(async () => {
      slow.reject(new Error("module 1 is down"));
    });

    expect(view.result.current.state).toEqual({ status: "ready", data: "module 2" });
  });

  it("shows loading — never the previous screen's data — the moment the key changes", async () => {
    const first = deferred<string>();
    const view = renderScreen<string>({ key: screenKey.module(1), fetch: () => first.promise });
    await act(async () => {
      first.resolve("module 1");
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: "module 1" });

    view.rerender({ source: { key: screenKey.module(2), fetch: () => deferred<string>().promise } });
    expect(view.result.current.state).toEqual({ status: "loading" });
  });

  it("drops a response for a screen the operator left for a non-fetching one", async () => {
    const slow = deferred<string>();
    const fetch = vi.fn(() => slow.promise);
    const view = renderScreen<string>({ key: screenKey.fleet, fetch });

    // Off to a screen with no data of its own (onboarding, cost).
    view.rerender({ source: null });
    await act(async () => {
      slow.resolve("fleet");
    });

    expect(fetch).toHaveBeenCalledTimes(1);
    expect(view.result.current.state).toEqual({ status: "loading" });
  });
});

describe("mount fetch and silent refresh", () => {
  it("run the same fetch", async () => {
    const fetch = vi.fn(async () => "fleet@1");
    const source = { key: screenKey.fleet, fetch };
    const view = renderScreen<string>(source);
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" }));
    expect(fetch).toHaveBeenCalledTimes(1);

    fetch.mockResolvedValue("fleet@2");
    await act(async () => {
      view.result.current.refresh();
    });

    expect(fetch).toHaveBeenCalledTimes(2);
    expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@2" });
  });

  it("never flashes loading on a refresh — the last-known data stays visible", async () => {
    const pending = deferred<string>();
    const fetch = vi
      .fn<() => Promise<string>>()
      .mockResolvedValueOnce("fleet@1")
      .mockImplementation(() => pending.promise);
    const view = renderScreen<string>({ key: screenKey.fleet, fetch });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" }));

    await act(async () => {
      view.result.current.refresh();
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" });
  });

  it("surfaces a failure on mount but keeps the last-known data when a refresh fails", async () => {
    const boom = new api.ApiError(503, "down", "GET /modules → 503: down");
    const fetch = vi.fn<() => Promise<string>>().mockRejectedValueOnce(boom);
    const view = renderScreen<string>({ key: screenKey.fleet, fetch });
    await waitFor(() =>
      expect(view.result.current.state).toEqual({ status: "error", error: "GET /modules → 503: down" }),
    );

    // Recover, then fail a background refresh: the operator keeps their screen.
    fetch.mockResolvedValueOnce("fleet@1");
    await act(async () => {
      view.result.current.reload();
    });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" }));

    fetch.mockRejectedValueOnce(boom);
    await act(async () => {
      view.result.current.refresh();
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" });
  });

  it("blanks to loading on reload, so Retry never shows the failed screen's stale body", async () => {
    const second = deferred<string>();
    const fetch = vi
      .fn<() => Promise<string>>()
      .mockResolvedValueOnce("fleet@1")
      .mockImplementation(() => second.promise);
    const view = renderScreen<string>({ key: screenKey.fleet, fetch });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: "fleet@1" }));

    act(() => {
      view.result.current.reload();
    });
    expect(view.result.current.state).toEqual({ status: "loading" });
  });
});

describe("refresh(forKey)", () => {
  it("refreshes only when that identity is the one on screen", async () => {
    const fetch = vi.fn(async () => "module 7");
    const source = { key: screenKey.module(7), fetch };
    const view = renderScreen<string>(source);
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: "module 7" }));

    // An event about a module the operator is NOT looking at.
    await act(async () => {
      view.result.current.refresh(screenKey.module(9));
    });
    expect(fetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      view.result.current.refresh(screenKey.module(7));
    });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("does nothing while the screen is not showing", async () => {
    const view = renderScreen<string>(null);
    await act(async () => {
      view.result.current.refresh(screenKey.fleet);
    });
    expect(view.result.current.state).toEqual({ status: "loading" });
  });
});

describe("update", () => {
  it("rewrites the data on screen in place", async () => {
    const view = renderScreen<string[]>({ key: screenKey.dlq, fetch: async () => ["a", "b"] });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: ["a", "b"] }));

    act(() => {
      view.result.current.update((cur) =>
        cur.status === "ready" ? { status: "ready", data: cur.data.map((d) => (d === "a" ? "A" : d)) } : cur,
      );
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: ["A", "b"] });
  });

  it("cannot write into a screen that has moved on", async () => {
    const view = renderScreen<string[]>({ key: screenKey.dlq, fetch: async () => ["a"] });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: ["a"] }));
    const staleUpdate = view.result.current.update;

    view.rerender({ source: { key: screenKey.fleet, fetch: async () => ["fleet"] } });
    await waitFor(() => expect(view.result.current.state).toEqual({ status: "ready", data: ["fleet"] }));

    act(() => {
      staleUpdate(() => ({ status: "ready", data: ["clobbered"] }));
    });
    expect(view.result.current.state).toEqual({ status: "ready", data: ["fleet"] });
  });
});
