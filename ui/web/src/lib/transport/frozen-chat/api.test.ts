import { nodeBrowserOrigin, nodeSessionFetch } from "./node-session-test-mock";
import { describe, expect, it, vi } from "vitest";

import type { HttpTransport } from "../transport";
import { createFrozenChatApi } from "./api";

const observedAt = "2026-12-13T08:00:00.000Z";
const rosterPath = "/api/node/chat/live/agents";

function setup(respond: HttpTransport["fetch"]) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, options) =>
    path === rosterPath ? Promise.resolve(Response.json({ agents: [] })) : respond(path, options));
  const openUpload = vi.fn<HttpTransport["openUpload"]>();
  const transport: HttpTransport = {
    fetch: nodeSessionFetch(fetch), openUpload, now: () => 0,
    keys: { randomUUID: () => "fixture", getRandomValues: (data) => data },
  };
  const expire = vi.fn();
  return { api: createFrozenChatApi(transport, expire, nodeBrowserOrigin), fetch, expire, openUpload };
}

it("keeps unsupported actions off the network and closes the Node session on logout", async () => {
  const { api, fetch, openUpload } = setup(() => { throw new Error("Unexpected Node route"); });
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  await expect(api.login("operator", "fixture")).resolves.toEqual({ ok: true });
  await expect(api.interrupt(42)).rejects.toMatchObject({ status: 405 });
  await expect(api.getRuntimeTimeline(42)).rejects.toMatchObject({ status: 404 });
  await expect(api.logout()).resolves.toEqual({ ok: true });
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  expect(() => api.getAgent(42)).toThrow("Sign in");
  expect(fetch.mock.calls.map(([path]) => path)).toEqual([]);
  expect(openUpload).not.toHaveBeenCalled();
});

describe("Node Status adapter", () => {
  const observation = { scope: "live_node_hosts", full_cluster_status: "unavailable", observed_at: observedAt,
    nodes: [{ node: "node-a", state: "responding", observed_at: observedAt, agent_count: null, up_since_at: null,
      services: [{ service: "entry_gateway", state: "responding", observed_at: observedAt }] }] };
  const usage = { scope: "live_host_usage", node: "node-a", as_of: observedAt,
    recording_since: observedAt, window_hours: 0,
    activity: { agents: 2, started: 3, completed: 1, failed: 0, reconciliation_required: 1 },
    running: 1, tokens: null, cost_usd: null, subscription_cost_usd: null };
  const balance = { provider: "codex", account: "one", node: "node-a",
    observed_at: observedAt, expires_at: "2030-01-01T00:00:00Z",
    windows: [{ group: "default", name: "primary", remaining_percent: 0, duration_minutes: 300,
      resets_at: null }] };
  const balances = { observed_at: observedAt, entries: [balance], unavailable_nodes: [] };

  it("uses the explicit authenticated Node Status paths and leaves legacy methods closed", async () => {
    const { api, fetch } = setup((path) => Promise.resolve(Response.json(
      path.includes("/usage?") ? usage : path.endsWith("/balances") ? balances : observation,
    )));
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 401 });
    await expect(api.nodeStatus.balances?.()).rejects.toMatchObject({ status: 401 });
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).resolves.toEqual(observation);
    await expect(api.nodeStatus.usage(0)).resolves.toEqual(usage);
    await expect(api.nodeStatus.balances?.()).resolves.toEqual(balances);
    await expect(api.getSystemStatus()).rejects.toMatchObject({ status: 405 });
    await expect(api.getStatsDashboard(0)).rejects.toMatchObject({ status: 405 });
    expect(fetch.mock.calls.map(([url, init]) => [url, new Headers(init.headers).get("X-Meiva-Browser-Origin")])).toEqual([
      ["/api/node/status/live", nodeBrowserOrigin()],
      ["/api/node/status/usage?hours=0", nodeBrowserOrigin()],
      ["/api/node/status/balances", nodeBrowserOrigin()],
    ]);
  });

  it("refuses a subscription account repeated by two nodes", async () => {
    const { api } = setup(() => Promise.resolve(Response.json(
      { ...balances, entries: [balance, { ...balance, node: "node-b" }] },
    )));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.balances?.()).rejects.toMatchObject({ status: 502 });
  });

  it("refuses unsupported observations and a usage response for a different window", async () => {
    const { api } = setup((path) => Promise.resolve(Response.json(
      path.includes("/usage?") ? usage : { ...observation, nodes: [...observation.nodes, ...observation.nodes] },
    )));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 502 });
    await expect(api.nodeStatus.usage(24)).rejects.toMatchObject({ status: 502 });
  });

  it("reads live host status with no frozen roster or manifest", async () => {
    const live = { ...observation, scope: "live_node_hosts",
      nodes: [...observation.nodes, { node: "node-b", state: "unavailable",
        observed_at: observedAt, agent_count: null, up_since_at: null,
        services: [{ service: "agent_host_peer", state: "unavailable", observed_at: observedAt }] }] };
    const { api, fetch } = setup(() => Promise.resolve(Response.json(live)));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).resolves.toEqual(live);
    expect(fetch.mock.calls.map(([path]) => path)).toEqual(["/api/node/status/live"]);
  });

  it("invalidates the browser session on an expired operator bearer", async () => {
    const { api, expire } = setup(() => Promise.resolve(new Response(null, { status: 401 })));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 401 });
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
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.usage(0)).resolves.toEqual(populated);
  });

  it("posts attention focus updates to /api/node/attention/focus with keepalive support", async () => {
    const { api, fetch } = setup(() => Promise.resolve(Response.json({ accepted: true }, { status: 202 })));
    await api.login("operator", "fixture");
    await api.recordAttentionFocus({ client_id: "tab-1", agent_id: 405 });
    await api.recordAttentionFocus({ client_id: "tab-1", agent_id: null }, { keepalive: true });
    expect(fetch.mock.calls.map(([path, init]) => [path, init.method, init.keepalive])).toEqual([
      ["/api/node/attention/focus", "POST", undefined],
      ["/api/node/attention/focus", "POST", true],
    ]);
  });
});

describe("Node Schedules adapter", () => {
  const entry = {
    schedule_key: "macbook-air:machine::1",
    host: "macbook-air",
    scope: "machine",
    scope_agent: null,
    id: 1,
    name: "air-cleanup",
    description: "cleanup",
    command: "python schedule.py",
    enabled: true,
    status: "scheduled",
    last_error: null,
    created_at: null,
    updated_at: null,
    machine: "macbook-air",
    agent_id: null,
    created_by_agent_id: null,
    plugin_name: null,
    managed: true,
    trigger_kind: "cron",
    run_at: null,
    cron_expr: "0 * * * *",
    interval_seconds: null,
    timezone: "UTC",
    timeout_seconds: 600,
    next_launch_at: "2099-01-01T00:00:00Z",
    placement_status: "ok",
    placement_reason: null,
  };
  const snapshot = {
    observed_at: observedAt,
    schedules: [entry],
    unavailable_nodes: ["macmini"],
  };
  const target = { host: "macbook-air", scope: "machine" as const, id: 1, scope_agent: null };

  it("uses signed Node schedule routes and normalizes optional fields", async () => {
    const { api, fetch } = setup((path) => {
      if (path === "/api/node/schedules") return Promise.resolve(Response.json(snapshot));
      if (path.startsWith("/api/node/schedules/runs")) {
        return Promise.resolve(Response.json([
          { id: 10, ran_at: observedAt, ok: true, agent_id: null, note: null, scheduled_for: observedAt },
        ]));
      }
      if (path.startsWith("/api/node/schedules/logs")) {
        return Promise.resolve(Response.json({ source: "latest", lines: ["ok"] }));
      }
      if (path.endsWith("/delete")) return Promise.resolve(Response.json({ status: "deleted" }));
      if (path.endsWith("/stop")) return Promise.resolve(Response.json({ ...entry, enabled: false, status: "stopped" }));
      return Promise.resolve(Response.json(entry));
    });
    await expect(api.nodeSchedules.list()).rejects.toMatchObject({ status: 401 });
    await api.login("operator", "fixture");

    const listed = await api.nodeSchedules.list();
    expect(listed.unavailable_nodes).toEqual(["macmini"]);
    expect(listed.schedules[0]?.created_at).toBe(observedAt);
    expect(listed.schedules[0]?.schedule_key).toBe("macbook-air:machine::1");

    await expect(api.listSchedules()).resolves.toHaveLength(1);
    await expect(api.nodeSchedules.get(target)).resolves.toMatchObject({
      id: 1,
      created_at: "1970-01-01T00:00:00Z",
    });
    const stopped = await api.nodeSchedules.stop(target);
    expect(stopped.enabled).toBe(false);
    await expect(api.nodeSchedules.start(target)).resolves.toMatchObject({ id: 1 });
    await expect(api.nodeSchedules.runNow(target)).resolves.toMatchObject({ id: 1 });
    await expect(api.nodeSchedules.delete({ ...target, scope: "external" })).resolves.toEqual({ status: "deleted" });
    await expect(api.nodeSchedules.runs(target)).resolves.toHaveLength(1);
    await expect(api.nodeSchedules.logs(target)).resolves.toEqual({ source: "latest", lines: ["ok"] });

    expect(fetch.mock.calls.map(([path, init]) => [path, init.method])).toEqual([
      ["/api/node/schedules", "GET"],
      ["/api/node/schedules", "GET"],
      ["/api/node/schedules/item?host=macbook-air&scope=machine&id=1", "GET"],
      ["/api/node/schedules/stop", "POST"],
      ["/api/node/schedules/start", "POST"],
      ["/api/node/schedules/run-now", "POST"],
      ["/api/node/schedules/delete", "POST"],
      ["/api/node/schedules/runs?host=macbook-air&scope=machine&id=1&limit=50", "GET"],
      ["/api/node/schedules/logs?host=macbook-air&scope=machine&id=1&lines=200", "GET"],
    ]);
  });

  it("rejects duplicate schedule_key entries and invalid timestamps with 502", async () => {
    const { api } = setup((path) => {
      if (path.includes("/item?")) {
        return Promise.resolve(Response.json({ ...entry, created_at: "not-a-timestamp" }));
      }
      return Promise.resolve(Response.json({ ...snapshot, schedules: [entry, entry] }));
    });
    await api.login("operator", "fixture");
    await expect(api.nodeSchedules.list()).rejects.toMatchObject({ status: 502 });
    await expect(api.nodeSchedules.get(target)).rejects.toMatchObject({ status: 502 });
  });
});
