import { describe, expect, it, vi } from "vitest";

import type { HttpTransport } from "../transport";
import { createFrozenChatApi } from "./api";
import type { LiveChatAgent, LiveTurn } from "./live-wire";

const live: LiveChatAgent = {
  agent: "018f4a49-52fd-7afd-8291-c1e0ec45a121", alias: "42",
  generation: 3, node: "node-x", harness: "claude_code", capabilities: { submit: true, stop: true },
};
const archived = {
  alias: "42", agent: "018f4a49-52fd-7afd-8291-c1e0ec45a121",
  owner: "node-x", original_machine: null, label: null, parent_alias: null, harness: "claude_code",
} as const;
const turn: LiveTurn = {
  inbox_id: 37, inbox_id_decimal: "37", generation: 3,
  status: "running", input: "Fixture", reply: null, cancel_requested: false,
};
const signalled = new AbortController().signal;
const rosterPath = "/api/node/chat/live/agents";

async function connected(respond: HttpTransport["fetch"], pin?: string) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, options) =>
    path === "/api/node/chat/agents"
      ? Promise.resolve(Response.json({ agents: [archived], snapshot_at: "2026-12-13T08:00:00Z", manifest_sha256: pin }))
      : respond(path, options));
  const transport: HttpTransport = {
    fetch, openUpload: vi.fn(), now: () => 0,
    keys: { randomUUID: () => "fixture", getRandomValues: (data) => data },
  };
  const notify = vi.fn();
  const api = createFrozenChatApi(transport, () => { throw new Error("archive timeline outside this fixture"); }, notify);
  await api.login("operator", "fixture");
  return { api, client: api.liveChat, fetch, notify };
}

describe("live Chat transport", () => {
  it("treats a missing or denied live roster as empty without losing signed history", async () => {
    for (const status of [403, 404, 405]) {
      const { api, client, fetch, notify } = await connected(() => Promise.resolve(new Response(null, { status })));
      expect(await client.roster(signalled)).toEqual([]);
      expect(await api.getAgent(42)).toMatchObject({ agent_id: 42 });
      expect(() => client.prepareSubmit(live)).toThrow("unavailable");
      await expect(client.stop(live, turn)).rejects.toMatchObject({ status: 403 });
      await expect(client.timeline(live.agent, null, signalled)).rejects.toMatchObject({ status: 404 });
      expect(await api.checkAuth()).toEqual({ authenticated: true });
      expect(notify).not.toHaveBeenCalled();
      expect(fetch.mock.calls.map(([path]) => path)).toEqual(["/api/node/chat/agents", rosterPath]);
    }
  });

  it("requires unambiguous UUIDs with explicit capabilities and excludes frozen identities", async () => {
    const inputs = [
      [{ ...live, capabilities: undefined }], [live, live],
      [{ ...live, agent: "42" }],
      [live, { ...live, agent: "018f4a49-52fd-7afd-8291-c1e0ec45a122" }],
      [{ ...live, alias: "0042" }], [{ ...live, alias: 42 }],
    ];
    for (const agents of inputs) {
      const { client } = await connected(() => Promise.resolve(Response.json({ agents })));
      await expect(client.roster(signalled)).rejects.toThrow();
      expect(() => client.prepareSubmit(live)).toThrow("unavailable");
    }
  });

  it("uses the same authenticated origin and requires the exact send and cancel receipts", async () => {
    const typed = { ...live, capabilities: { submit: true, stop: true } };
    const base = `/api/node/agents/${live.agent}`;
    const { client, fetch } = await connected((path) => {
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [typed] }));
      if (path === `${base}/inbox?generation=3`) {
        return Promise.resolve(Response.json({
          agent: live.agent, operation_key: "node-send-v2:once", inbox_id: 37, generation: 3, inserted: true,
        }));
      }
      if (path === `${base}/turns/37/cancel?generation=3`) return Promise.resolve(Response.json({ ...turn, agent: live.agent, cancel_requested: true }));
      return Promise.resolve(Response.json({ entries: [turn], next_before_id: 37 }));
    });
    const [row] = await client.roster(signalled);
    expect(await client.timeline(row.agent, null, signalled)).toEqual({ entries: [turn], next_before_id: 37 });
    await expect(client.timeline(row.agent, 37, signalled)).rejects.toThrow("timeline ordering");
    await client.prepareSubmit(row)("node-send-v2:once", "Hello");
    expect(await client.stop(row, turn)).toEqual({ status: "running", cancel_requested: true });
    expect(fetch.mock.calls.slice(1).map(([path, request]) => [
      path, request.method, request.body, request.mode, new Headers(request.headers).get("Authorization"),
    ])).toEqual([
      [rosterPath, "GET", undefined, "same-origin", "Bearer fixture"],
      [`${base}/timeline?order=desc&limit=32&generation=3`, "GET", undefined, "same-origin", "Bearer fixture"],
      [`${base}/timeline?order=desc&limit=32&before_id=37&generation=3`, "GET", undefined, "same-origin", "Bearer fixture"],
      [`${base}/inbox?generation=3`, "POST", '{"operation_key":"node-send-v2:once","content":"Hello"}', "same-origin", "Bearer fixture"],
      [`${base}/turns/37/cancel?generation=3`, "POST", '{"generation":3}', "same-origin", "Bearer fixture"],
    ]);
  });

  it("blocks stale placement and prior login after new grant snapshots", async () => {
    let active = live;
    const { api, client, fetch } = await connected(() => Promise.resolve(Response.json({ agents: [active] })));
    const [first] = await client.roster(signalled);
    const stale = client.prepareSubmit(first);
    active = { ...live, node: "node-y", generation: 4, capabilities: { submit: true, stop: false } };
    const [second] = await client.roster(signalled);
    await expect(stale("once", "Hello")).rejects.toMatchObject({ status: 403 });
    await expect(client.stop(second, { ...turn, generation: 4 })).rejects.toMatchObject({ status: 403 });
    const previousLogin = client.prepareSubmit(second);
    await api.logout();
    await api.login("operator", "renewed");
    await client.roster(signalled);
    await expect(previousLogin("once", "Hello")).rejects.toMatchObject({ status: 403 });
    expect(fetch.mock.calls.some(([, options]) => options.method === "POST")).toBe(false);
  });

  it("rejects an unrelated receipt and unsafe cancellation instead of claiming success", async () => {
    const { client, fetch } = await connected((path) =>
      Promise.resolve(Response.json(path === rosterPath ? { agents: [live] } : {
        ...turn, agent: live.agent, operation_key: "different", inserted: false,
      })));
    const [row] = await client.roster(signalled);
    await expect(client.prepareSubmit(row)("once", "Hello")).rejects.toThrow("delivery receipt");
    await expect(client.stop(row, { ...turn, inbox_id_decimal: "38" })).rejects.toMatchObject({ status: 409 });
    await expect(client.stop(row, { ...turn, generation: 2 })).rejects.toMatchObject({ status: 409 });
    await expect(client.stop(row, { ...turn, cancel_requested: true })).rejects.toMatchObject({ status: 409 });
    expect(fetch.mock.calls.filter(([, request]) => request.method === "POST")).toHaveLength(1);
  });

  it("distinguishes a marked ingress rejection from unsupported or unconfirmed responses", async () => {
    for (const [status, disposition, code] of [
      [422, "rejected-before-admission", "rejected-before-admission"],
      [422, null, undefined],
      [503, "rejected-before-admission", undefined],
    ] as const) {
      const { client } = await connected((path) => {
        if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live] }));
        const headers = disposition === null ? undefined : { "X-Meiva-Inbox-Disposition": disposition };
        return Promise.resolve(new Response("ignored", { status, headers }));
      });
      const [row] = await client.roster(signalled);
      const rejected: unknown = await client.prepareSubmit(row)("once", "Example").catch((error: unknown) => error);
      expect(rejected).toMatchObject({ status });
      if (code === undefined) expect(rejected).not.toHaveProperty("code");
      else expect(rejected).toHaveProperty("code", code);
    }
  });

  it("rejects repeated or rounded inbox positions when paging", async () => {
    for (const entries of [[turn, turn], [{ ...turn, inbox_id: 9007199254740992, inbox_id_decimal: "9007199254740993" }]]) {
      const { client } = await connected((path) => Promise.resolve(Response.json(path === rosterPath
        ? { agents: [live] } : { entries, next_before_id: null })));
      await client.roster(signalled);
      await expect(client.timeline(live.agent, null, signalled)).rejects.toThrow("timeline");
    }
  });
});


const pin = "a".repeat(64);
it("binds live authorization to the signed numeric identity without using the archived owner, harness or pin", async () => {
  const active = { ...live, node: "current-node", harness: "codex", generation: 5 };
  const { api, client } = await connected(() => Promise.resolve(Response.json({ agents: [active] })), pin);
  expect(await client.roster(signalled)).toEqual([active]);
  expect(await api.getAgent(42)).toMatchObject({ agent_id: 42, agent_uuid: archived.agent });
});

it("keeps signed history readable when a live roster row has a different UUID or alias", async () => {
  for (const wrong of [{ agent: "018f4a49-52fd-7afd-8291-c1e0ec45a122" }, { alias: "43" }, { alias: null }]) {
    const { api, client } = await connected(() => Promise.resolve(Response.json({ agents: [{ ...live, ...wrong }] })), pin);
    expect(await client.roster(signalled)).toEqual([]);
    expect(await api.getAgent(42)).toMatchObject({ agent_id: 42 });
    expect(() => client.prepareSubmit(live)).toThrow("unavailable");
  }
});

it("rejects older and newer generations on the numeric live route without closing the archive", async () => {
  let reply = turn;
  const { api, client } = await connected((path) => Promise.resolve(Response.json(path === rosterPath
    ? { agents: [live] } : { entries: [reply], next_before_id: null })), pin);
  const [bound] = await client.roster(signalled);
  expect(await client.timeline(bound.agent, null, signalled)).toMatchObject({ entries: [turn] });
  for (const generation of [bound.generation - 1, bound.generation + 1]) {
    reply = { ...turn, generation };
    await expect(client.timeline(bound.agent, null, signalled)).rejects.toMatchObject({ status: 409 });
    expect(await api.getAgent(42)).toMatchObject({ agent_id: 42 });
  }
});
