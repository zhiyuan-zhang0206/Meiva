import { describe, expect, it } from "vitest";

import { createNodeClient, prepareMessage } from "./api";
import { hashPendingContent, loadPendingSends, storePendingSends } from "@/lib/transport/api";

const agent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  generation: 0,
  harness: "claude_code",
  node: "runner",
};
const message = { agent: agent.agent, operation_key: "once", content: "Keep this message" };
const authorization = "Bearer browser-test-token";

it("creates a distinct Node operation identity for each new message", () => {
  const first = prepareMessage(agent.agent, message.content);
  const second = prepareMessage(agent.agent, message.content);
  expect(first).toMatchObject({ agent: agent.agent, content: message.content });
  expect(first.operation_key).toMatch(
    /^node-send-v2:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  );
  expect(second.operation_key).not.toBe(first.operation_key);
});

it("restores the exact retry identity after a reload using only its key and digest", async () => {
  const original = prepareMessage(agent.agent, message.content);
  let stored = "";
  const digest = await hashPendingContent(crypto.subtle, original.operation_key, original.content);
  storePendingSends({ setItem: (_key, value) => { stored = value; } }, new Map([
    [original.agent, { key: original.operation_key, digest }],
  ]));
  expect(stored).not.toContain(original.content);
  expect(stored).not.toContain(authorization);
  const journal = loadPendingSends({ getItem: () => stored });
  expect(journal.get(original.agent)).toEqual({ key: original.operation_key, digest });
  expect(await hashPendingContent(crypto.subtle, original.operation_key, "changed text")).not.toBe(digest);
});

function wire(...answers: Response[]) {
  const requests: { path: string; init: RequestInit }[] = [];
  const client = createNodeClient("browser-test-token", {
    fetch(path, init) {
      requests.push({ path, init });
      const answer = answers.shift();
      return answer === undefined
        ? Promise.reject(new Error("Unexpected Node API request"))
        : Promise.resolve(answer);
    },
  });
  return { client, requests };
}

describe("Node gateway wire contract", () => {
  it("reads the authenticated roster and agent timeline without request bodies", async () => {
    const roster = { agents: [agent] };
    const page = {
      entries: [{ inbox_id: 1, status: "completed", input: "first message", reply: "reply one" }],
      next_after_id: null,
    };
    const { client, requests } = wire(Response.json(roster), Response.json(page));
    const signal = new AbortController().signal;

    await expect(client.roster(signal)).resolves.toEqual({ ...roster, archived_agents: [] });
    await expect(client.timeline(agent.agent, 13, signal)).resolves.toEqual(page);

    expect(requests.map(({ path, init }) => [path, init.method, init.body, init.headers])).toEqual([
      ["/api/node/agents", "GET", undefined, { Authorization: authorization }],
      [`/api/node/agents/${agent.agent}/timeline?after_id=13`, "GET", undefined, { Authorization: authorization }],
    ]);
    expect(requests.map(({ init }) => init.signal)).toEqual([signal, signal]);
  });

  it("reads archived UUIDs and preserves publication cursors above the JavaScript integer range", async () => {
    const publication_id = "9007199254740993";
    const roster = { agents: [], archived_agents: [agent.agent] };
    const page = {
      entries: [{
        publication_id, created_at: "2026-09-01T00:00:00Z", content: null,
        reply_unavailable: true, seen: false,
      }],
      next_after_id: publication_id,
    };
    const { client, requests } = wire(Response.json(roster), Response.json(page));
    const signal = new AbortController().signal;

    await expect(client.roster(signal)).resolves.toEqual(roster);
    await expect(client.history(agent.agent, publication_id, signal)).resolves.toEqual(page);
    expect(requests[1]).toMatchObject({
      path: `/api/node/agents/${agent.agent}/history?after_id=9007199254740993`,
      init: {
        method: "GET", headers: { Authorization: authorization }, cache: "no-store",
        credentials: "same-origin", mode: "same-origin", redirect: "error", signal,
      },
    });
  });

  it("rejects malformed directory and timeline responses", async () => {
    const { client } = wire(
      Response.json({ agents: [{ ...agent, generation: "wrong" }] }),
      Response.json({
        entries: [{ inbox_id: 1, status: "unknown", input: "first message", reply: null }],
        next_after_id: null,
      }),
    );
    const signal = new AbortController().signal;

    await expect(client.roster(signal)).rejects.toThrow("Invalid node agent roster");
    await expect(client.timeline(agent.agent, 0, signal)).rejects.toThrow("Invalid node timeline page");
  });

  it("stops exactly one inbox and generation when the request has to be retried", async () => {
    const target = { agent: agent.agent, inbox_id_decimal: "9007199254740993", generation: 2 };
    const receipt = { ...target, status: "reconciliation_required", cancel_requested: true };
    const { client, requests } = wire(
      Response.json({ detail: "lost response" }, { status: 503 }),
      Response.json(receipt),
    );

    await expect(client.cancel(target)).rejects.toMatchObject({ status: 503 });
    await expect(client.cancel(target)).resolves.toEqual(receipt);
    const path = `/api/node/agents/${agent.agent}/turns/9007199254740993/cancel`;
    const body = JSON.stringify({ generation: 2 });
    expect(requests.map(({ path: requested, init }) => [requested, init.method, init.body])).toEqual([
      [path, "POST", body],
      [path, "POST", body],
    ]);
    for (const { init } of requests) {
      expect(init).toMatchObject({ credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store" });
    }
  });

  it("retries the same operation after a failed request and accepts the replay receipt", async () => {
    const { client, requests } = wire(
      Response.json({ detail: "unavailable" }, { status: 503 }),
      Response.json({ agent: agent.agent, operation_key: message.operation_key, inbox_id: 1, inserted: false }),
    );

    await expect(client.send(message)).rejects.toMatchObject({ status: 503 });
    await expect(client.send(message)).resolves.toBeUndefined();

    const expected = {
      path: `/api/node/agents/${agent.agent}/inbox`,
      init: {
        method: "POST",
        body: JSON.stringify({ operation_key: message.operation_key, content: message.content }),
        headers: { Authorization: authorization, "Content-Type": "application/json" },
        credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store",
      },
    };
    expect(requests).toMatchObject([expected, expected]);
  });

  it("requires a matching, well-formed receipt before confirming delivery", async () => {
    const { client } = wire(
      Response.json({ agent: agent.agent, operation_key: "another", inbox_id: 1, inserted: true }),
      Response.json({ agent: agent.agent, operation_key: message.operation_key, inbox_id: 1 }),
      Response.json({ agent: agent.agent, operation_key: message.operation_key, inbox_id: 1, inserted: true }),
    );

    await expect(client.send(message)).rejects.toThrow("Invalid node delivery receipt");
    await expect(client.send(message)).rejects.toThrow("Invalid node delivery receipt");
    await expect(client.send(message)).resolves.toBeUndefined();
  });
});
