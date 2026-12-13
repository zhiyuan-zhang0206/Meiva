import { nodeBrowserOrigin, nodeSessionFetch } from "./node-session-test-mock";
import { expect, it, vi } from "vitest";

import { INSPECTOR_ACTIVITY_WINDOWS } from "../../contracts/types";

import type { HttpTransport } from "../transport";
import { createFrozenChatApi } from "./api";

const manifest = "a".repeat(64);
const version = "b".repeat(64);
const modified = "2026-12-13T08:00:00Z";
const row = {
  alias: "405", agent: "018f4a49-52fd-7afd-8291-c1e0ec45a122", owner: "fixture-runner",
  original_machine: null, label: null, parent_alias: null, harness: "codex",
};
const signedRoster = { agents: [row], snapshot_at: modified, manifest_sha256: manifest };

async function open(respond: HttpTransport["fetch"], roster: object = signedRoster) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, init) =>
    path === "/api/node/chat/agents" ? Promise.resolve(Response.json(roster)) : respond(path, init));
  const expire = vi.fn();
  const api = createFrozenChatApi({
    fetch: nodeSessionFetch(fetch, "fixture-context"), now: () => 0, openUpload: vi.fn(),
    keys: { randomUUID: () => "fixture", getRandomValues: (bytes) => bytes },
  }, vi.fn(), expire, true, nodeBrowserOrigin);
  await api.login("viewer", "fixture-context");
  return { api, fetch, expire };
}

it("reads the signed Markdown workspace document through the original To User adapter", async () => {
  const { api, fetch } = await open(() => Promise.resolve(Response.json({
    state: "ready", content: "# Reviewed fixture", modified_at: modified, version,
  })));
  expect(await api.getToUser(405)).toEqual({
    content: "# Reviewed fixture", modified_at: modified, version, resources: {}, legacy_html: false,
  });
  expect(fetch).toHaveBeenLastCalledWith(`/api/node/chat/agents/405/context/to-user?manifest_sha256=${manifest}`, expect.objectContaining({
    method: "GET", mode: "same-origin", credentials: "same-origin", redirect: "error", cache: "no-store",
    headers: { "X-Meiva-Browser-Origin": nodeBrowserOrigin() },
  }));
});

it("distinguishes verified empty Markdown from unavailable storage and preserves verified metadata", async () => {
  let response = Response.json({ state: "empty", content: null, modified_at: modified, version });
  const { api, fetch, expire } = await open(() => Promise.resolve(response));
  expect(await api.getOngoing(405)).toEqual({ content: null, modified_at: modified, version });
  expect(fetch.mock.calls[1]?.[0]).toBe(`/api/node/chat/agents/405/context/ongoing?manifest_sha256=${manifest}`);
  response = new Response(null, { status: 503 });
  await expect(api.getToUser(405)).rejects.toMatchObject({ code: "frozen_context_unavailable", retryable: true });
  response = Response.json({ state: "empty", content: "inconsistent", modified_at: null, version: null });
  await expect(api.getToUser(405)).rejects.toMatchObject({ code: "frozen_context_unavailable" });
  expect(expire).not.toHaveBeenCalled();
});

it("does not convert arbitrary file paths or unsigned aliases into archive requests", async () => {
  const { api, fetch } = await open(() => Promise.resolve(new Response(null, { status: 403 })));
  await expect(api.getToUser(405, undefined, ["to_user.md"])).rejects.toMatchObject({ status: 405 });
  await expect(api.getToUser(406)).rejects.toMatchObject({ status: 404 });
  expect(fetch).toHaveBeenCalledTimes(1);
  await expect(api.getToUser(405)).rejects.toMatchObject({ code: "frozen_context_unavailable", status: 403 });
  expect(await api.checkAuth()).toEqual({ authenticated: true });
});

it("uses neither unpinned history nor a response from a prior sign-in", async () => {
  const legacy = await open(() => Promise.resolve(new Response(null)), { agents: [row], snapshot_at: modified });
  await expect(legacy.api.getToUser(405)).rejects.toMatchObject({ code: "frozen_context_unavailable" });
  expect(legacy.fetch).toHaveBeenCalledTimes(1);

  let respond: (value: Response) => void = () => undefined;
  const signed = await open(() => new Promise((resolve) => { respond = resolve; }));
  const result = signed.api.getToUser(405);
  await signed.api.logout();
  respond(Response.json({ state: "ready", content: "# Former session", modified_at: modified, version }));
  await expect(result).rejects.toMatchObject({ name: "AbortError" });
});

it("binds archived Inspector data to the signed owner, Agent and exact manifest", async () => {
  const verified = {
    state: "ready", alias: row.alias, agent: row.agent, owner: row.owner, harness: row.harness,
    manifest_sha256: manifest, spawned_at: modified, llm_model: "fixture-model", reasoning_effort: "medium",
  };
  let reply: object = verified;
  const { api, fetch } = await open(() => Promise.resolve(Response.json(reply)));
  await expect(api.frozenInspector.read(406)).rejects.toMatchObject({ status: 404 });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(api.frozenInspector.manifestSha256()).toBe(manifest);
  expect(api.frozenInspector.identity(405)).toEqual(row);
  expect(api.frozenInspector.identity(406)).toBeUndefined();
  expect(await api.frozenInspector.read(405)).toEqual(verified);
  expect(fetch).toHaveBeenLastCalledWith(`/api/node/chat/agents/405/context/inspector?manifest_sha256=${manifest}`,
    expect.objectContaining({ method: "GET", cache: "no-store", credentials: "same-origin" }));

  for (const bad of [
    { alias: "404" }, { agent: verified.agent.replace(/.$/, "3") }, { owner: "another-owner" },
    { manifest_sha256: version }, { harness: "claude_code" }, { spawned_at: "2026-12-13" },
  ]) {
    reply = { ...verified, ...bad };
    await expect(api.frozenInspector.read(405)).rejects.toMatchObject({ status: 502 });
  }
  await api.logout();
  expect(api.frozenInspector.manifestSha256()).toBeUndefined();
});


it("reads only the five original Activity windows at the exact authenticated archive instant", async () => {
  const asOf = "2026-12-13T08:00:00.123456Z";
  const cost = {
    cost_usd: 0.1, cost_usd_api: 0.1, cost_usd_subscription: 0,
    unpriced_calls: 0, unpriced_calls_api: 0, unpriced_calls_subscription: 0, llm_calls: 4,
    incomplete_usage_reports: 0, tokens_in: 122, tokens_out: 34, tokens_cached: 10,
    tokens_reasoning: 2, cache_hit_pct: 11.81,
  };
  const windows = INSPECTOR_ACTIVITY_WINDOWS.map((hours) => ({
    agent_id: 405, window_hours: hours, applied_window_hours: hours, cost,
  }));
  const activity = { as_of: "2026-12-13T16:00:00.123456+08:00", windows };
  const base = {
    state: "ready", alias: row.alias, agent: row.agent, owner: row.owner, harness: row.harness,
    manifest_sha256: manifest,
  };
  let payload: object = { ...base, activity };
  const { api } = await open(() => Promise.resolve(Response.json(payload)), { ...signedRoster, snapshot_at: asOf });
  expect((await api.frozenInspector.read(405)).activity).toEqual(activity);
  for (const invalid of [
    { ...activity, as_of: "2026-12-13T08:00:00.123455Z" },
    { ...activity, windows: windows.toReversed() },
    { ...activity, windows: [...windows.slice(0, 4), { ...windows[4], agent_id: 406 }] },
    { ...activity, windows: [...windows.slice(0, 4), { ...windows[4], applied_window_hours: 1 }] },
    { ...activity, windows: [...windows.slice(0, 4), { ...windows[4], cost: { ...cost, llm_calls: 1.5 } }] },
  ]) {
    payload = { ...base, activity: invalid };
    await expect(api.frozenInspector.read(405)).rejects.toMatchObject({ status: 502 });
  }
  for (const original of [base, { ...base, activity: null }]) {
    payload = original;
    expect((await api.frozenInspector.read(405)).activity).toBeUndefined();
  }
});
