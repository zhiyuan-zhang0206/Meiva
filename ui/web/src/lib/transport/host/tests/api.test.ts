import { nodeBrowserOrigin, nodeSessionFetch } from "../node-session-test-mock";
import { describe, expect, it, vi } from "vitest";

import type { HttpTransport } from "../../transport";
import { createHostApi, READ_TIMEOUT_MS } from "../api";

const observedAt = "2026-12-13T08:00:00.000Z";

function setup(respond: HttpTransport["fetch"]) {
  const fetch = vi.fn<HttpTransport["fetch"]>(respond);
  const transport: HttpTransport = { fetch: nodeSessionFetch(fetch) };
  const expire = vi.fn();
  return { api: createHostApi(transport, expire, nodeBrowserOrigin), fetch, expire };
}

it("opens and closes the Node session without touching other routes", async () => {
  const { api, fetch } = setup(() => { throw new Error("Unexpected Node route"); });
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  await expect(api.login("fixture")).resolves.toBeUndefined();
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: true });
  await expect(api.logout()).resolves.toBeUndefined();
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  await expect(api.nodeStatus.balances()).rejects.toMatchObject({ status: 401 });
  expect(fetch.mock.calls.map(([path]) => path)).toEqual([]);
});

describe("Node Status adapter", () => {
  const usage = { scope: "live_host_usage", unavailable_hosts: [], node: "node-a", as_of: observedAt,
    recording_since: observedAt, window_hours: 0,
    activity: { agents: 2, started: 3, completed: 1, failed: 0 },
    running: 1, tokens: null, cost_usd: null, subscription_cost_usd: null };
  const balance = { provider: "codex", account: "one", node: "node-a",
    observed_at: observedAt, expires_at: "2030-01-01T00:00:00Z",
    windows: [{ group: "default", name: "primary", remaining_percent: 0, duration_minutes: 300,
      resets_at: null }] };
  const balances = { observed_at: observedAt, entries: [balance], unavailable_hosts: [] };

  it("uses the explicit authenticated Node Status paths", async () => {
    const { api, fetch } = setup((path) => Promise.resolve(Response.json(
      path.includes("/usage?") ? usage : balances,
    )));
    await expect(api.nodeStatus.balances()).rejects.toMatchObject({ status: 401 });
    await api.login("fixture");
    await expect(api.nodeStatus.usage(0)).resolves.toEqual(usage);
    await expect(api.nodeStatus.balances()).resolves.toEqual(balances);
    await expect(api.nodeStatus.refreshBalances()).resolves.toEqual(balances);
    expect(fetch.mock.calls.map(([url, init]) => [url, init.method, new Headers(init.headers).get("X-Meiva-Browser-Origin")])).toEqual([
      ["/api/status/usage?hours=0", "GET", nodeBrowserOrigin()],
      ["/api/status/balances", "GET", nodeBrowserOrigin()],
      ["/api/status/balances/refresh", "POST", nodeBrowserOrigin()],
    ]);
  });

  it("refuses a subscription account repeated by two nodes", async () => {
    const { api } = setup(() => Promise.resolve(Response.json(
      { ...balances, entries: [balance, { ...balance, node: "node-b" }] },
    )));
    await api.login("fixture");
    await expect(api.nodeStatus.balances()).rejects.toMatchObject({ status: 502 });
  });

  it("refuses a usage response for a different window", async () => {
    const { api } = setup(() => Promise.resolve(Response.json(usage)));
    await api.login("fixture");
    await expect(api.nodeStatus.usage(24)).rejects.toMatchObject({ status: 502 });
  });

  it("invalidates the browser session on an expired user bearer", async () => {
    const { api, expire } = setup(() => Promise.resolve(new Response(null, { status: 401 })));
    await api.login("fixture");
    await expect(api.nodeStatus.balances()).rejects.toMatchObject({ status: 401 });
    expect(expire).toHaveBeenCalledOnce();
    await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  });

  it("accepts populated cluster usage metrics and attention in LiveHostUsage", async () => {
    const populated = {
      ...usage,
      tokens: { input: 1000, output: 200, cache_read: 500, cache_hit_pct: 50 },
      cost_usd: 0.42,
      subscription_cost_usd: 1.25,
      openai_cost_usd: 0.42,
      anthropic_cost_usd: 0,
      google_cost_usd: 0,
      attention: {
        switches: 2,
        looks: 3,
        glances: 1,
        looks_without_message: 2,
        focused_seconds: 360,
        mean_look_seconds: 120,
        quiet_seconds: null,
        messages: 1,
      },
    };
    const { api } = setup(() => Promise.resolve(Response.json(populated)));
    await api.login("fixture");
    await expect(api.nodeStatus.usage(0)).resolves.toEqual(populated);
  });

  it("posts attention focus updates to /api/attention/focus with keepalive support", async () => {
    const { api, fetch } = setup(() => Promise.resolve(Response.json({ accepted: true }, { status: 202 })));
    await api.login("fixture");
    await api.recordAttentionFocus({ client_id: "tab-1", agent_uuid: "0190a000-0000-7000-8000-000000000305" });
    await api.recordAttentionFocus({ client_id: "tab-1", agent_uuid: null }, { keepalive: true });
    expect(fetch.mock.calls.map(([path, init]) => [path, init.method, init.keepalive])).toEqual([
      ["/api/attention/focus", "POST", undefined],
      ["/api/attention/focus", "POST", true],
    ]);
  });
});

describe("readSigned deadline", () => {
  it("times out stalled response headers and aborts the fetch signal", async () => {
    vi.useFakeTimers();
    try {
      let abortedReason: unknown;
      const { api } = setup((_path, init) => new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => {
          abortedReason = init.signal?.reason;
          const reason: unknown = init.signal?.reason;
          reject(reason instanceof Error ? reason : new Error(String(reason)));
        }, { once: true });
      }));
      await api.login("fixture");
      const pending = api.nodeStatus.balances();
      const caught = pending.then(() => null, (error: unknown) => error);
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS - 1);
      expect(abortedReason).toBeUndefined();
      await vi.advanceTimersByTimeAsync(1);
      const error = await caught;
      expect(error).toBeInstanceOf(DOMException);
      expect((error as DOMException).name).toBe("TimeoutError");
      expect(abortedReason).toBe(error);
    } finally {
      vi.useRealTimers();
    }
  });

  it("times out a stalled OK response body even when fetch resolves immediately", async () => {
    vi.useFakeTimers();
    try {
      let cancelled = false;
      const { api } = setup(() => {
        const stream = new ReadableStream<Uint8Array>({
          cancel() {
            cancelled = true;
          },
        });
        return Promise.resolve(new Response(stream, {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }));
      });
      await api.login("fixture");
      const pending = api.nodeStatus.balances();
      const caught = pending.then(() => null, (error: unknown) => error);
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS);
      const error = await caught;
      expect(error).toBeInstanceOf(DOMException);
      expect((error as DOMException).name).toBe("TimeoutError");
      expect(cancelled).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("times out a stalled error response body instead of swallowing it as null", async () => {
    vi.useFakeTimers();
    try {
      let cancelled = false;
      const { api } = setup(() => {
        const stream = new ReadableStream<Uint8Array>({
          cancel() {
            cancelled = true;
          },
        });
        return Promise.resolve(new Response(stream, {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }));
      });
      await api.login("fixture");
      const pending = api.nodeStatus.balances();
      const caught = pending.then(() => null, (error: unknown) => error);
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS);
      const error = await caught;
      expect(error).toBeInstanceOf(DOMException);
      expect((error as DOMException).name).toBe("TimeoutError");
      expect(cancelled).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("preserves caller AbortSignal cancellation and non-abort malformed error bodies", async () => {
    vi.useFakeTimers();
    try {
      const caller = new AbortController();
      const { api } = setup((_path, init) => new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => {
          const reason: unknown = init.signal?.reason;
          reject(reason instanceof Error ? reason : new Error(String(reason)));
        }, { once: true });
      }));
      await api.login("fixture");
      const pending = api.nodeStatus.balances(caller.signal);
      const caught = pending.then(() => null, (error: unknown) => error);
      const reason = new DOMException("User switched conversations.", "AbortError");
      caller.abort(reason);
      expect(await caught).toBe(reason);
    } finally {
      vi.useRealTimers();
    }

    const { api: badJsonApi } = setup(() => Promise.resolve(new Response("<html>bad gateway</html>", {
      status: 502,
      headers: { "Content-Type": "text/html" },
    })));
    await badJsonApi.login("fixture");
    await expect(badJsonApi.nodeStatus.balances()).rejects.toMatchObject({ status: 502 });
  });
});
