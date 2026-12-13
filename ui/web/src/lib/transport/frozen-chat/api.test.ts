import { nodeBrowserOrigin, nodeSessionFetch } from "./node-session-test-mock";
import { describe, expect, it, vi } from "vitest";

import type { FrozenChatTimelineOptions, FrozenChatTimelinePage } from "../../contracts/types";
import type { HttpTransport } from "../transport";

import { createFrozenChatApi, FROZEN_CHAT_CHANGED_MESSAGE } from "./api";

const roster = {
  agents: [
    { alias: "42", agent: "018f4a49-52fd-7afd-8291-c1e0ec45a121", owner: "node-a", original_machine: "old-a", label: "Harbor", parent_alias: null, harness: "claude_code" },
    { alias: "43", agent: "018f4a49-52fd-7afd-8291-c1e0ec45a122", owner: "node-b", original_machine: null, label: "Orchard", parent_alias: "42", harness: "codex" },
  ],
  snapshot_at: "2026-12-13T08:00:00.000Z",
};

function setup(respond: HttpTransport["fetch"], archiveEnabled = true) {
  const fetch = vi.fn(respond);
  const openUpload = vi.fn<HttpTransport["openUpload"]>();
  const transport: HttpTransport = { fetch: nodeSessionFetch(fetch), openUpload, now: () => 0, keys: { randomUUID: () => "fixture", getRandomValues: (data) => data } };
  const adapt = vi.fn((_page: FrozenChatTimelinePage, _options: FrozenChatTimelineOptions): never => { throw new Error("adapter reached"); });
  const expire = vi.fn();
  return { api: createFrozenChatApi(transport, adapt, expire, archiveEnabled, nodeBrowserOrigin), fetch, adapt, expire, openUpload };
}

function item(id: string) {
  return { id, legacy_id: "9007199254740993", kind: "input", created_at: roster.snapshot_at, content: "Fixture", reply_unavailable: false, attachment_unavailable: false, seen: null };
}

describe("original Chat's Node API adapter", () => {
  it("authenticates the original Chat without sending the login credential to reader routes", async () => {
    const { api, fetch } = setup(() => Promise.resolve(Response.json(roster)));
    expect(await api.checkAuth()).toEqual({ authenticated: false });
    await expect(api.login("other", "")).rejects.toMatchObject({ status: 401 });
    await expect(api.login("operator", "wrong")).rejects.toMatchObject({ status: 401 });
    expect(await api.login("admin", "fixture")).toEqual({ ok: true });
    expect(await api.checkAuth()).toEqual({ authenticated: true });
    expect(fetch).toHaveBeenLastCalledWith("/api/node/chat/agents", expect.objectContaining({ method: "GET", mode: "same-origin", credentials: "same-origin", redirect: "error", cache: "no-store" }));
    expect((await api.getAgentRoster()).agents.map(({ agent_id, machine, spawner }) => ({ agent_id, machine, spawner }))).toEqual([
      { agent_id: 42, machine: "old-a", spawner: "" }, { agent_id: 43, machine: "node-b", spawner: "agent:42" },
    ]);
    expect((await api.listAgents({ query: "harbor" })).agents.map(({ agent_id }) => agent_id)).toEqual([42]);
    expect(await api.logout()).toEqual({ ok: true });
    expect(await api.checkAuth()).toEqual({ authenticated: false });
    expect(() => api.getAgent(42)).toThrow("Sign in");
  });

  it("keeps all unsupported methods and unknown aliases off the network", async () => {
    const { api, fetch, openUpload } = setup(() => Promise.resolve(Response.json(roster)));
    await api.login("operator", "fixture");
    await expect(api.interrupt(42)).rejects.toMatchObject({ status: 405 });
    await expect(api.getRuntimeTimeline(999)).rejects.toMatchObject({ status: 404 });
    await expect(api.getRuntimeTimeline(42, { before_seq: "-1" })).rejects.toMatchObject({ status: 422 });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(openUpload).not.toHaveBeenCalled();
  });

  it("passes the newest page and then the exact older cursor without moving the head", async () => {
    const first = "9007199254740996";
    const older = "9007199254740995";
    const { api, adapt, fetch } = setup((path) => {
      if (path.endsWith("agents")) return Promise.resolve(Response.json(roster));
      const entries = [item(path.endsWith("after_id=0") ? first : older)];
      return Promise.resolve(Response.json({ entries, next_after_id: path.endsWith("after_id=0") ? first : null }));
    });
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42)).rejects.toThrow("adapter reached");
    await expect(api.getRuntimeTimeline(42, { before_seq: first })).rejects.toThrow("adapter reached");
    expect(fetch).toHaveBeenLastCalledWith(`/api/node/chat/agents/42/timeline?order=desc&after_id=${first}`, expect.anything());
    expect(adapt).toHaveBeenLastCalledWith({ entries: [item(older)], next_after_id: null }, expect.objectContaining({ headSeq: first, direction: "older" }));
  });

  it("reads both sides of an exact older bookmark without changing the newest cursor", async () => {
    const anchor = "9007199254740994";
    const preceding = "9007199254740993";
    const following = "9007199254740995";
    const head = "9007199254741002";
    const { api, adapt, fetch } = setup((path) => {
      if (path.endsWith("agents")) return Promise.resolve(Response.json(roster));
      if (path.endsWith("order=desc&after_id=0")) {
        return Promise.resolve(Response.json({ entries: [item(head)], next_after_id: head }));
      }
      const entries = path.endsWith(`order=desc&after_id=${anchor}`)
        ? [item(preceding)] : [item(anchor), item(following)];
      return Promise.resolve(Response.json({ entries, next_after_id: null }));
    });
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42, { around_seq: anchor })).rejects.toThrow("adapter reached");
    expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual([
      "/api/node/chat/agents/42/timeline?order=desc&after_id=0",
      `/api/node/chat/agents/42/timeline?order=desc&after_id=${anchor}`,
      `/api/node/chat/agents/42/timeline?order=asc&after_id=${preceding}`,
    ]);
    expect(adapt).toHaveBeenLastCalledWith({ entries: [item(preceding), item(anchor), item(following)], next_after_id: null },
      expect.objectContaining({ headSeq: head, direction: "around" }));
  });

  it("does not fetch windows for a stale bookmark past the verified tail", async () => {
    const { api, adapt, fetch } = setup((path) => Promise.resolve(Response.json(path.endsWith("agents")
      ? roster : { entries: [item("3")], next_after_id: null })));
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42, { around_seq: "0" })).rejects.toMatchObject({ status: 422 });
    await expect(api.getRuntimeTimeline(42, { around_seq: "5" })).rejects.toThrow("adapter reached");
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(adapt).toHaveBeenLastCalledWith({ entries: [], next_after_id: null }, expect.objectContaining({ headSeq: "3" }));
  });

  it("refuses an around response that does not include the requested bookmark", async () => {
    const { api, adapt } = setup((path) => {
      if (path.endsWith("agents")) return Promise.resolve(Response.json(roster));
      return Promise.resolve(Response.json({ entries: [item("3")], next_after_id: null }));
    });
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42, { around_seq: "1" })).rejects.toMatchObject({ status: 502 });
    expect(adapt).not.toHaveBeenCalled();
  });

  it("pins every archive window to the authenticated manifest and reports its rotation", async () => {
    const digest = "ab".repeat(32);
    const { api, adapt, fetch, expire } = setup((path) => {
      if (path.endsWith("agents")) return Promise.resolve(Response.json({ ...roster, manifest_sha256: digest }));
      const query = new URL(path, "https://fixture.invalid").searchParams;
      expect(query.get("manifest_sha256")).toBe(digest);
      if (query.get("after_id") === "0") {
        return Promise.resolve(Response.json({ entries: [item("9")], next_after_id: "9" }));
      }
      if (query.get("order") === "desc" && query.get("after_id") === "4") {
        return Promise.resolve(Response.json({ entries: [item("3")], next_after_id: "3" }));
      }
      if (query.get("order") === "asc" && query.get("after_id") === "3") {
        return Promise.resolve(Response.json({ entries: [item("4")], next_after_id: "4" }));
      }
      return Promise.resolve(Response.json({ detail: FROZEN_CHAT_CHANGED_MESSAGE }, { status: 409 }));
    });
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42, { around_seq: "4" })).rejects.toThrow("adapter reached");
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(adapt).toHaveBeenLastCalledWith(expect.anything(), expect.objectContaining({ manifestSha256: digest }));
    await expect(api.getRuntimeTimeline(42, { before_seq: "9" })).rejects.toMatchObject({ status: 409, message: FROZEN_CHAT_CHANGED_MESSAGE });
    await expect(api.getRuntimeTimeline(42, { after_seq: "9" })).rejects.toMatchObject({ status: 409, message: FROZEN_CHAT_CHANGED_MESSAGE });
    expect(expire).not.toHaveBeenCalled();
    expect(await api.checkAuth()).toEqual({ authenticated: true });
  });

  it("rejects a roster with an invalid advertised manifest digest", async () => {
    const { api, fetch } = setup(() => Promise.resolve(Response.json({ ...roster, manifest_sha256: "unverified" })));
    await expect(api.login("operator", "fixture")).rejects.toThrow("Invalid signed Chat manifest digest");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(await api.checkAuth()).toEqual({ authenticated: false });
  });

  it("reports denial as a session end and refuses to provide the signed roster afterward", async () => {
    const { api, expire } = setup((path) => Promise.resolve(path.endsWith("agents") ? Response.json(roster) : new Response(null, { status: 401 })));
    await api.login("operator", "fixture");
    await expect(api.getRuntimeTimeline(42)).rejects.toMatchObject({ status: 401 });
    expect(expire).toHaveBeenCalledTimes(1);
    expect(await api.checkAuth()).toEqual({ authenticated: false });
    expect(() => api.getAgentRoster()).toThrow("Sign in");
  });
});


describe("Node Status adapter", () => {
  const pin = "a".repeat(64);
  const observation = { scope: "live_node_owners", full_cluster_status: "unavailable", observed_at: roster.snapshot_at,
    nodes: [{ node: "node-a", state: "responding", observed_at: roster.snapshot_at, agent_count: null, up_since_at: null,
      services: [{ service: "entry_gateway", state: "responding", observed_at: roster.snapshot_at }] }] };
  const usage = { scope: "live_owner_usage", node: "node-a", as_of: roster.snapshot_at,
    recording_since: roster.snapshot_at, window_hours: 0,
    activity: { agents: 2, started: 3, completed: 1, failed: 0, reconciliation_required: 1 },
    running: 1, tokens: null, cost_usd: null, subscription_cost_usd: null };
  const balance = { provider: "codex", account: "one", node: "node-a",
    observed_at: roster.snapshot_at, expires_at: "2030-01-01T00:00:00Z",
    windows: [{ group: "default", name: "primary", remaining_percent: 0, duration_minutes: 300,
      resets_at: null }] };
  const balances = { observed_at: roster.snapshot_at, entries: [balance], unavailable_nodes: [] };

  it("uses the explicit authenticated Node Status paths and leaves legacy methods closed", async () => {
    const { api, fetch } = setup((path) => Promise.resolve(Response.json(
      path.endsWith("agents") ? { ...roster, manifest_sha256: pin }
        : path.includes("/usage?") ? usage : path.endsWith("/balances") ? balances : observation,
    )));
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 401 });
    await expect(api.nodeStatus.balances?.()).rejects.toMatchObject({ status: 401 });
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).resolves.toEqual(observation);
    await expect(api.nodeStatus.usage(0)).resolves.toEqual(usage);
    await expect(api.nodeStatus.balances?.()).resolves.toEqual(balances);
    await expect(api.getSystemStatus()).rejects.toMatchObject({ status: 405 });
    await expect(api.getStatsDashboard(0)).rejects.toMatchObject({ status: 405 });
    expect(fetch.mock.calls.slice(1).map(([url, init]) => [url, new Headers(init.headers).get("X-Meiva-Browser-Origin")])).toEqual([
      ["/api/node/status/live", nodeBrowserOrigin()],
      ["/api/node/status/usage?hours=0", nodeBrowserOrigin()],
      ["/api/node/status/balances", nodeBrowserOrigin()],
    ]);
  });

  it("refuses a subscription account repeated by two nodes", async () => {
    const { api } = setup((path) => Promise.resolve(Response.json(
      path.endsWith("agents") ? { ...roster, manifest_sha256: pin }
        : { ...balances, entries: [balance, { ...balance, node: "node-b" }] },
    )));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.balances?.()).rejects.toMatchObject({ status: 502 });
  });

  it("refuses unsupported observations and a usage response for a different window", async () => {
    const { api } = setup((path) => Promise.resolve(Response.json(
      path.endsWith("agents") ? { ...roster, manifest_sha256: pin }
        : path.includes("/usage?") ? usage : { ...observation, nodes: [...observation.nodes, ...observation.nodes] },
    )));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 502 });
    await expect(api.nodeStatus.usage(24)).rejects.toMatchObject({ status: 502 });
  });

  it("reads live owner status with no frozen roster or manifest", async () => {
    const live = { ...observation, scope: "live_node_owners",
      nodes: [...observation.nodes, { node: "node-b", state: "unavailable",
        observed_at: roster.snapshot_at, agent_count: null, up_since_at: null,
        services: [{ service: "agent_owner_peer", state: "unavailable", observed_at: roster.snapshot_at }] }] };
    const { api, fetch } = setup((path) => Promise.resolve(Response.json(
      path === "/api/node/chat/live/agents" ? { agents: [] } : live,
    )), false);
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).resolves.toEqual(live);
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      "/api/node/chat/live/agents", "/api/node/status/live",
    ]);
  });

  it("invalidates the browser session on an expired operator bearer", async () => {
    const { api, expire } = setup((path) => Promise.resolve(path.endsWith("agents")
      ? Response.json({ ...roster, manifest_sha256: pin }) : new Response(null, { status: 401 })));
    await api.login("operator", "fixture");
    await expect(api.nodeStatus.read()).rejects.toMatchObject({ status: 401 });
    expect(expire).toHaveBeenCalledOnce();
    await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
  });
});
