import { expect, it, vi } from "vitest";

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
    fetch, now: () => 0, openUpload: vi.fn(),
    keys: { randomUUID: () => "fixture", getRandomValues: (bytes) => bytes },
  }, vi.fn(), expire);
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
    headers: { Authorization: "Bearer fixture-context" },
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
