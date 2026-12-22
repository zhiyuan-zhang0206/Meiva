import { nodeBrowserOrigin, nodeSessionFetch } from "./node-session-test-mock";
import { describe, expect, it, vi } from "vitest";

import type { HttpTransport } from "../transport";
import { createHostApi } from "./api";
import { isAgentStepsSnapshot } from "./live-steps-wire";
import { readLiveQuestions } from "./live-question-wire";

import { readLiveRosterResult, readTimelinePageV4, type LiveChatAgent, type TimelinePageV4 } from "./live-wire";

const readLiveRoster = (value: unknown) => readLiveRosterResult(value).agents;

const live: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-00000045a121", alias: "42",
  node: "node-x", harness: "claude_code", capabilities: { submit: true, stop: true },
};
const samplePage: TimelinePageV4 = {
  head_seq: "37", head_rev: "37", next_before_seq: null, next_after_seq: null,
  active_turn_id: null, run_status: "idle", server_now: "2026-12-21T00:00:00Z",
  items: [{
    seq: "37", rev: "37", item_id: "inbox:37", kind: "user_message", status: "completed",
    source: "user", inbox_id: 37, show_timestamp: true,
    payload: "Fixture", body_state: "available", created_at: "2026-12-21T00:00:00Z", meta: {},
  }],
};
const signalled = new AbortController().signal;
const rosterPath = "/api/chat/live/agents";

async function connected(respond: HttpTransport["fetch"]) {
  const fetch = vi.fn(respond);
  const transport: HttpTransport = { fetch: nodeSessionFetch(fetch) };
  const notify = vi.fn();
  const api = createHostApi(transport, notify, nodeBrowserOrigin);
  await api.login("fixture");
  return { api, client: api.liveChat, fetch, notify };
}

describe("live Chat transport", () => {
  it("reports a denied live roster and clears grants while keeping the session", async () => {
    for (const status of [403, 404, 405]) {
      const { api, client, fetch, notify } = await connected(() => Promise.resolve(new Response(null, { status })));
      await expect(client.roster(signalled)).rejects.toMatchObject({ status });
      expect(() => client.prepareSubmit(live)).toThrow("unavailable");
      await expect(client.stop(live, "live-turn")).rejects.toMatchObject({ status: 403 });
      await expect(client.timeline(live, { limit: 128 }, signalled)).rejects.toThrow("scope changed");
      expect(await api.checkAuth()).toEqual({ authenticated: true });
      expect(notify).not.toHaveBeenCalled();
      expect(fetch.mock.calls.map(([path]) => path)).toEqual([rosterPath]);
    }
  });

  it("rejects a whole roster with a malformed row or duplicate UUID", async () => {
    const malformed = [
      { ...live, capabilities: undefined }, { ...live, agent: "42" },
      { ...live, alias: "0042" }, { ...live, alias: 42 },
      { ...live, alias: "9223372036854775808" },
    ];
    for (const bad of malformed) {
      expect(() => readLiveRoster({ agents: [live, bad], unavailable_hosts: [] }))
        .toThrow("Invalid live Chat");
    }
    const { client } = await connected(() => Promise.resolve(Response.json({ agents: [live, ...malformed], unavailable_hosts: [] })));
    await expect(client.roster(signalled)).rejects.toThrow("Invalid live Chat");
    expect(() => client.prepareSubmit(live)).toThrow("unavailable");
    expect(() => readLiveRoster({ agents: [live, { ...live, alias: "43" }], unavailable_hosts: [] })).toThrow("Invalid live Chat");
  });

  it.each([
    "2026-99-15T08:00:00Z",
    "2026-02-29T08:00:00Z",
    "2026-12-15T25:00:00Z",
    "2026-12-15T08:00:00+24:00",
  ])("rejects a roster row with invalid last_seen_at %s", (last_seen_at) => {
    const external = {
      ...live, kind: "external", harness: "external_mcp", status: "idling",
      agent: "0190a000-0000-7000-8000-00000045a122",
    } as const;
    const healthy = { ...external, last_seen_at: "2024-02-29T08:00:00+05:30" };
    const invalid = {
      ...external, agent: "0190a000-0000-7000-8000-00000045a123", last_seen_at,
    };
    expect(() => readLiveRoster({ agents: [live, invalid, healthy], unavailable_hosts: [] }))
      .toThrow("Invalid live Chat agent.");
  });

  it("accepts distinct agent UUIDs sharing an alias and disambiguated by label", () => {
    const first: LiveChatAgent = {
      ...live,
      agent: "0190a000-0000-7000-8000-00000045a121",
      alias: "1",
      label: "Local lead",
    };
    const second: LiveChatAgent = {
      ...live,
      agent: "0190a000-0000-7000-8000-00000045a122",
      alias: "1",
      label: "External peer",
      kind: "external",
      harness: "claude_duet",
    };
    expect(readLiveRosterResult({ agents: [first, second], unavailable_hosts: [] })).toEqual({
      agents: [first, second],
      unavailableHosts: [],
    });
  });

  it("validates current Inspector metadata and visible lineage", () => {
    const parent = { agent: "0190a000-0000-7000-8000-00000045a122", alias: "211" } as const;
    const row = {
      ...live, alias: "405", label: "Studio", parent, llm_model: "current-model",
      reasoning_effort: "high", spawned_at: "2026-09-14T10:12:22Z",
    };
    expect(readLiveRoster({ agents: [row], unavailable_hosts: [] })).toEqual([row]);
    for (const corrupt of [
      { ...row, parent: { agent: "228" } },
      { ...row, parent: { ...parent, alias: "not-an-alias" } },
      { ...row, llm_model: [] },
      { ...row, spawned_at: "2026-09-14T10:12:22-01:00" },
    ]) {
      expect(() => readLiveRoster({ agents: [corrupt], unavailable_hosts: [] })).toThrow("Invalid live Chat");
    }
    expect(() => readLiveRoster({ agents: [{ ...row, parent: { agent: row.agent } }], unavailable_hosts: [] })).toThrow("Invalid live Chat roster.");
    const cycle = [row, { ...live, ...parent, parent: { agent: live.agent } }];
    expect(() => readLiveRoster({ agents: cycle })).toThrow("Invalid live Chat");
  });

  it("prefers explicit Host model settings over imported display metadata", () => {
    const row = { ...live, llm_model: "archived-model", reasoning_effort: "high" };
    expect(readLiveRoster({ agents: [row], unavailable_hosts: [] })).toEqual([row]);
    for (const effort of [null, "medium"]) {
      const host_model = { model: "current-model", reasoning_effort: effort };
      const [current] = readLiveRoster({ agents: [{ ...row, host_model }], unavailable_hosts: [] });
      expect(current.agent).toBe(row.agent);
      expect(current.llm_model).toBe("current-model");
      expect(current.reasoning_effort).toBe(effort ?? undefined);
    }
    for (const host_model of [{ model: "" }, { model: "current-model" }, { model: 5, reasoning_effort: null }]) {
      expect(() => readLiveRoster({ agents: [{ ...row, host_model }], unavailable_hosts: [] }))
        .toThrow("Invalid live Chat");
    }
  });

  it("maps hidden worker activity counts and accepts older worker rows", () => {
    const worker = {
      agent: "0190a000-0000-7000-8000-00000045a122", alias: null, label: null,
      status: "idling", harness: "codex", node: "node-y", model: null,
      last_active_at: null, display_to_user: false,
    };
    const parse = (subagent: object) => readLiveRoster({
      agents: [{ ...live, active_workers_count: 1, subagents: [subagent] }],
      unavailable_hosts: [],
    })[0];
    const counts = { active_shells_count: 2, active_schedules_count: 3, active_workers_count: 4 };
    expect(parse({ ...worker, ...counts }).subagents).toEqual([{ ...worker, source: "platform", ...counts }]);
    expect(parse(worker).subagents).toEqual([{
      ...worker, source: "platform", active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
    }]);
    expect(() => parse({ ...worker, active_workers_count: -1 })).toThrow("Invalid live Chat");

    const harnessSubagent = {
      source: "harness", agent: null, external_id: "conv-abc", alias: null,
      label: "Codebase Researcher", status: "running", harness: "antigravity", node: "node-y",
      model: null, started_at: "2026-12-13T09:00:00Z", last_active_at: "2026-12-13T09:00:00Z",
      display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 2,
    };
    expect(parse(harnessSubagent).subagents).toEqual([harnessSubagent]);
    for (const bad of [
      { ...harnessSubagent, external_id: "" },
      { ...harnessSubagent, display_to_user: true },
      { ...harnessSubagent, agent: worker.agent },
    ]) {
      expect(() => parse(bad)).toThrow("Invalid live Chat");
    }
  });

  it("validates structured active shells on live Chat agents", () => {
    const platformShell = {
      task_id: "shell:0", kind: "shell", source: "platform", harness: null,
      status: "running", label: "dev-box", started_at: "2026-12-13T09:00:00Z",
      inspectable: false, uptime_seconds: null, shell_session_id: 0, expires_at: "2026-12-13T10:00:00Z",
    };
    const harnessShell = {
      task_id: "harness:cmd-1", kind: "shell", source: "harness", harness: "claude_code",
      status: "running", label: "pnpm test --watch", started_at: "2026-12-13T09:00:00Z",
      inspectable: false, uptime_seconds: null, shell_session_id: null, expires_at: null,
    };
    const row = { ...live, active_shells_count: 2, shells: [platformShell, harnessShell] };
    expect(readLiveRoster({ agents: [row], unavailable_hosts: [] })).toEqual([row]);
    for (const bad of [
      { ...platformShell, shell_session_id: null },
      { ...platformShell, task_id: "harness:0" },
      { ...harnessShell, inspectable: true },
      { ...harnessShell, shell_session_id: 1 },
    ]) {
      expect(() => readLiveRoster({ agents: [{ ...live, shells: [bad] }], unavailable_hosts: [] })).toThrow("Invalid live Chat");
    }
  });

  it("accepts the Host's active platform and harness schedules on their Agent row", () => {
    const platform = {
      id: 7, external_id: null, source: "platform", name: "Check status",
      status: "scheduled", trigger_kind: "every", interval_seconds: 600,
      cron_expr: null, run_at: null, timezone: null, next_launch_at: "2026-12-13T09:00:00Z",
    };
    const harness = {
      id: null, external_id: "1".repeat(64), source: "harness", name: "Check queue",
      status: "running", trigger_kind: "cron", interval_seconds: null,
      cron_expr: null, run_at: null, timezone: null, next_launch_at: null,
    };
    const row = { ...live, active_schedules: [platform, harness] };
    expect(readLiveRoster({ agents: [row], unavailable_hosts: [] })).toEqual([row]);
    expect(readLiveRoster({ agents: [live], unavailable_hosts: [] })).toEqual([live]);
    for (const invalid of [
      { ...platform, status: "unknown" },
      { ...platform, external_id: harness.external_id },
      { ...harness, id: platform.id },
      { ...harness, next_launch_at: "2026-12-13" },
    ]) {
      expect(() => readLiveRoster({ agents: [{ ...live, active_schedules: [invalid] }], unavailable_hosts: [] })).toThrow("Invalid live Chat");
    }
  });

  it("validates flat Timeline v4 items with locked 6 kinds and rejects legacy kinds", () => {
    const items = Array.from({ length: 70 }, (_, idx) => ({
      seq: String(idx + 1), rev: String(idx + 1), item_id: `call-${idx}`,
      kind: "tool_call" as const, status: "completed" as const, source: "Read",
      show_timestamp: true, payload: "/path", body_state: "available" as const, meta: {},
    }));
    const page = { ...samplePage, head_seq: "70", head_rev: "70", items };
    expect(readTimelinePageV4(page)).toEqual(page);
    for (const bad of [
      { ...items[0], item_id: "" },
      { ...items[0], kind: "system_prompt" },
      { ...items[0], kind: "agent_code" },
      { ...items[0], payload: 1 },
    ]) {
      expect(() => readTimelinePageV4({ ...samplePage, items: [bad] })).toThrow("Invalid Timeline v4 item");
    }
  });

  it("validates optional Timeline v4 timestamps as UTC instants", () => {
    for (const created_at of [null, "2026-12-14T03:10:01.123456+00:00", "2026-12-14T03:11:02Z"]) {
      const page = { ...samplePage, items: [{ ...samplePage.items[0], created_at }] };
      expect(readTimelinePageV4(page)).toEqual(page);
    }
    for (const created_at of ["2026-12-14T03:10:01", "2026-12-14T03:11:02-08:00", 123]) {
      const page = { ...samplePage, items: [{ ...samplePage.items[0], created_at }] };
      expect(() => readTimelinePageV4(page)).toThrow("Invalid Timeline v4 item");
    }
  });

  it("uses the same authenticated origin and requires the exact send and cancel receipts", async () => {
    const typed = { ...live, capabilities: { submit: true, stop: true } };
    const base = `/api/agents/${live.agent}`;
    const { client, fetch } = await connected((path) => {
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [typed], unavailable_hosts: [] }));
      if (path === `${base}/inbox`) {
        return Promise.resolve(Response.json({
          agent: live.agent, operation_key: "node-send-v2:once", digest: "fixture", inbox_operation_id: "fixture", inbox_id: 37, inserted: true,
        }));
      }
      if (path === `${base}/turns/live-turn/cancel`) return Promise.resolve(Response.json({ turn_id: "live-turn", agent: live.agent, cancel_requested: true }));
      return Promise.resolve(Response.json({ ...samplePage, next_before_seq: "37" }));
    });
    const [row] = (await client.roster(signalled)).agents;
    expect(await client.timeline(row, { limit: 32 }, signalled)).toEqual({ ...samplePage, next_before_seq: "37" });
    await client.timeline(row, { beforeSeq: "37", limit: 32 }, signalled);
    await client.prepareSubmit(row)("node-send-v2:once", "Hello");
    expect(await client.stop(row, "live-turn")).toEqual({ cancel_requested: true });
    expect(fetch.mock.calls.map(([path, request]) => [
      path, request.method, request.body, request.mode, new Headers(request.headers).get("X-Meiva-Browser-Origin"),
    ])).toEqual([
      [rosterPath, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/timeline?limit=32`, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/timeline?limit=32&before_seq=37`, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/inbox`, "POST", '{"operation_key":"node-send-v2:once","content":"Hello"}', "same-origin", nodeBrowserOrigin()],
      [`${base}/turns/live-turn/cancel`, "POST", '{}', "same-origin", nodeBrowserOrigin()],
    ]);
  });

  it("submits a quote and an attachment with a single operation key", async () => {
    const row = { ...live, capabilities: { submit: true, stop: false, attachments: true } } as const;
    let inboxReads = 0;
    const { client, fetch } = await connected((path) => Promise.resolve(Response.json(
      path === rosterPath ? { agents: [row], unavailable_hosts: [] } : {
        agent: row.agent,
        operation_key: inboxReads++ === 0 ? "node-send-v2:combined" : "node-send-v2:queued",
        digest: "fixture",
        inbox_operation_id: "fixture",
        inbox_id: 37,
        inserted: true,
      },
    )));
    const [agent] = (await client.roster(signalled)).agents;
    const quote = { source_item_id: `host-live:${agent.agent}:3:21:1`, role: "assistant", text: "Earlier report" } as const;
    const files = ["0190a000-0000-4000-9000-00000000f007"];
    await client.prepareSubmit(agent)("node-send-v2:combined", "Read this file", quote, files);
    expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({
      operation_key: "node-send-v2:combined", content: "Read this file", quote, attachment_ids: files,
    }));
    await client.prepareSubmit(agent)("node-send-v2:queued", "Wait", undefined, [], "queue");
    expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({
      operation_key: "node-send-v2:queued", content: "Wait", delivery: "queue",
    }));
  });

  it("carries the reply and original href on every file window for only the current Agent", async () => {
    const scoped = { ...live, capabilities: { ...live.capabilities, workspace_files: true } };
    const other = { ...scoped, agent: "0190a000-0000-7000-8000-00000045a122", alias: "43", node: "node-y" };
    const source = `host-prior:${live.agent}:${"b".repeat(64)}`;
    const href = "file:///tmp/%E6%8A%A5%E5%91%8A%20draft.md#L2";
    const forbidden = "/Users/other/.meiva/workspaces/43/report.md";
    const version = "a".repeat(64);
    const { client, fetch } = await connected((path) => {
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [scoped, other], unavailable_hosts: [] }));
      const url = new URL(path, "http://gateway");
      if (url.searchParams.get("path") === forbidden) {
        return Promise.resolve(new Response(null, { status: 404 }));
      }
      if (url.pathname.endsWith("/content")) {
        return Promise.resolve(Response.json({
          root: { kind: "machine", path: "/", agent_id: null }, name: "draft.md", path: "/tmp/draft.md",
          extension: ".md", content: "ab", binary: false, size: 2, modified_at: "2026-12-13T10:00:00Z",
        }));
      }
      const first = url.searchParams.get("offset") === "0";
      return Promise.resolve(Response.json({
        name: "draft.md", content_base64: first ? "YQ==" : "Yg==", size: 2, content_type: "text/plain",
        next_offset: first ? 1 : null, version,
      }));
    });
    const [row] = (await client.roster(signalled)).agents;
    const workspace = client.workspace(row);
    expect(await workspace.content(href, signalled, source)).toMatchObject({ root: { kind: "machine" }, content: "ab" });
    expect(await (await workspace.file(href, signalled, source)).text()).toBe("ab");
    await expect(workspace.content(forbidden, signalled, source)).rejects.toMatchObject({ status: 404 });
    expect(await workspace.content(href, signalled)).toMatchObject({ root: { kind: "machine" }, content: "ab" });
    expect(fetch.mock.calls.slice(1).map(([path]) => {
      const url = new URL(path, "http://gateway");
      expect(url.pathname).toContain(`/api/agents/${live.agent}/files/`);
      return ["path", "source_item_id", "offset", "version"].map((name) => url.searchParams.get(name));
    })).toEqual([
      [href, source, null, null], [href, source, "0", null], [href, source, "1", version],
      [forbidden, source, null, null], [href, null, null, null],
    ]);
  });

  it.each([
    [404, "file_not_found", "File not found."],
    [403, "file_unreadable", "This file is not readable."],
    [400, "file_invalid_request", "This file path or request is invalid."],
    [409, "file_generation_changed", "The agent's placement changed. Refresh the conversation and try again."],
    [503, "file_host_unreachable", "The agent's host is temporarily unreachable."],
    [403, "request_verification_failed", "The node could not verify the Chat request."],
  ])("reports workspace error %s %s", async (status, code, message) => {
    const agent = { ...live, capabilities: { ...live.capabilities, workspace_files: true } };
    const { client } = await connected((path) => Promise.resolve(path === rosterPath
      ? Response.json({ agents: [agent], unavailable_hosts: [] })
      : Response.json({ code }, { status })));
    const [row] = (await client.roster(signalled)).agents;
    await expect(client.workspace(row).content("report.md", signalled)).rejects.toMatchObject({ status, code, message });
  });

  it("rejects mutually exclusive beforeSeq and afterSeq pagination cursors", () => {
    expect(() => readTimelinePageV4({
      ...samplePage, next_before_seq: "10", next_after_seq: "20",
    })).toThrow("Invalid Timeline v4 page");
  });

  it("keeps the last rows and grants through failed polls and an unanswered Host", async () => {
    const healthy: LiveChatAgent = { ...live, agent: "0190a000-0000-7000-8000-00000045a122", alias: "43", node: "healthy" };
    const roster = vi.fn<() => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ agents: [live, healthy], unavailable_hosts: [] }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockRejectedValueOnce(new TypeError("Network connection lost"))
      .mockResolvedValueOnce(Response.json({ agents: [], unavailable_hosts: [live.node] }))
      .mockResolvedValueOnce(Response.json({ agents: [], unavailable_hosts: [] }));
    const { client } = await connected(() => roster());
    await client.roster(signalled);
    await expect(client.roster(signalled)).rejects.toMatchObject({ status: 503 });
    expect(() => client.prepareSubmit(live)).not.toThrow();
    await expect(client.roster(signalled)).rejects.toThrow(TypeError);
    expect(() => client.prepareSubmit(live)).not.toThrow();

    // `healthy` answered without its row; `live` did not answer at all.
    await expect(client.roster(signalled)).resolves.toEqual({ agents: [live], unavailableHosts: [live.node] });
    expect(() => client.prepareSubmit(live)).not.toThrow();
    expect(() => client.prepareSubmit(healthy)).toThrow("unavailable");

    await expect(client.roster(signalled)).resolves.toEqual({ agents: [], unavailableHosts: [] });
    expect(() => client.prepareSubmit(live)).toThrow("unavailable");
  });

  it("drops held grants when the roster read is refused", async () => {
    const roster = vi.fn<() => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ agents: [live], unavailable_hosts: [] }))
      .mockResolvedValueOnce(new Response(null, { status: 403 }));
    const { client } = await connected(() => roster());
    await client.roster(signalled);
    await expect(client.roster(signalled)).rejects.toMatchObject({ status: 403 });
    expect(() => client.prepareSubmit(live)).toThrow("unavailable");
  });

  it("checks the shape of required unavailable Host metadata", () => {
    expect(readLiveRosterResult({ agents: [], unavailable_hosts: [] }).unavailableHosts).toEqual([]);
    expect(readLiveRosterResult({ agents: [], unavailable_hosts: ["main-mini"] }).unavailableHosts).toEqual(["main-mini"]);
    expect(() => readLiveRoster({ agents: [] })).toThrow("Invalid live Chat");
    for (const invalid of [null, "main-mini", [""], [405], ["air", "air"], ["mini", "air"]]) {
      expect(() => readLiveRoster({ agents: [], unavailable_hosts: invalid })).toThrow("Invalid live Chat");
    }
  });

  it("rejects an unrelated send or cancellation receipt", async () => {
    const { client, fetch } = await connected((path) =>
      Promise.resolve(Response.json(path === rosterPath ? { agents: [live], unavailable_hosts: [] } : {
        ...samplePage, agent: live.agent, operation_key: "different", inserted: false,
      })));
    const [row] = (await client.roster(signalled)).agents;
    await expect(client.prepareSubmit(row)("once", "Hello")).rejects.toThrow("delivery receipt");
    await expect(client.stop(row, "live-turn")).rejects.toThrow("cancellation receipt");
    expect(fetch.mock.calls.filter(([, request]) => request.method === "POST")).toHaveLength(2);
  });

  it("distinguishes a marked ingress rejection from unsupported or unconfirmed responses", async () => {
    for (const [status, disposition, code] of [
      [422, "rejected-before-admission", "rejected-before-admission"],
      [422, null, undefined],
      [503, "rejected-before-admission", undefined],
    ] as const) {
      const { client } = await connected((path) => {
        if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live], unavailable_hosts: [] }));
        const headers = disposition === null ? undefined : { "X-Meiva-Inbox-Disposition": disposition };
        return Promise.resolve(new Response("ignored", { status, headers }));
      });
      const [row] = (await client.roster(signalled)).agents;
      const rejected: unknown = await client.prepareSubmit(row)("once", "Example").catch((error: unknown) => error);
      expect(rejected).toMatchObject({ status });
      if (code === undefined) expect(rejected).not.toHaveProperty("code");
      else expect(rejected).toHaveProperty("code", code);
    }
  });


});


it("signs in and restores a browser session while the live roster is held", async () => {
  const requested = Promise.withResolvers<"roster requested">();
  const response = Promise.withResolvers<Response>();
  const fetch = vi.fn<HttpTransport["fetch"]>((path) => {
    expect(path).toBe(rosterPath);
    requested.resolve("roster requested");
    return response.promise;
  });
  const transport: HttpTransport = { fetch: nodeSessionFetch(fetch) };
  const open = () => createHostApi(transport, vi.fn(), nodeBrowserOrigin);
  const first = open();
  await expect(Promise.race([first.login("fixture"), requested.promise])).resolves.toBeUndefined();

  const reloaded = open();
  await expect(Promise.race([reloaded.checkAuth(), requested.promise])).resolves.toEqual({ authenticated: true });
  expect(fetch).not.toHaveBeenCalled();
  expect(() => reloaded.liveChat.prepareSubmit(live)).toThrow("unavailable");

  const roster = reloaded.liveChat.roster(signalled).then((snapshot) => snapshot.agents);
  await requested.promise;
  response.resolve(Response.json({ agents: [live], unavailable_hosts: [] }));
  await expect(roster).resolves.toEqual([live]);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("expires the browser session when the live roster rejects it", async () => {
  const { api, client, notify } = await connected(() => Promise.resolve(new Response(null, { status: 401 })));
  await expect(client.roster(signalled)).rejects.toMatchObject({ status: 401 });
  expect(notify).toHaveBeenCalledTimes(1);
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: false });
});

it("signs in and sends to agents with and without numeric aliases", async () => {
  const uuidOnly: LiveChatAgent = {
    ...live, agent: "0190a000-0000-7000-8000-00000045a122", alias: null, node: "node-y",
  };
  const key = "node-send-v2:11111111-1111-4111-8111-111111111111";
  const fetch = vi.fn<HttpTransport["fetch"]>((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live, uuidOnly], unavailable_hosts: [] }));
    const found = [live, uuidOnly].find((row) => path === `/api/agents/${row.agent}/inbox`);
    if (!found) throw new Error("Unexpected route in live-only Chat.");
    return Promise.resolve(Response.json({
      agent: found.agent, operation_key: key, digest: "fixture", inbox_operation_id: "fixture", inbox_id: 7, inserted: true,
    }));
  });
  const transport: HttpTransport = { fetch: nodeSessionFetch(fetch) };
  const api = createHostApi(transport, vi.fn(), nodeBrowserOrigin);
  await expect(api.login("wrong")).rejects.toMatchObject({ status: 401 });
  await expect(api.login("fixture")).resolves.toBeUndefined();
  expect(await api.checkAuth()).toEqual({ authenticated: true });
  expect((await api.liveChat.roster(signalled)).agents).toEqual([live, uuidOnly]);
  for (const row of [live, uuidOnly]) await api.liveChat.prepareSubmit(row)(key, "new input");
  expect(fetch.mock.calls.map(([path]) => path)).toEqual([
    rosterPath, ...[live, uuidOnly].map(({ agent }) => `/api/agents/${agent}/inbox`),
  ]);
});

it("authenticates when the live roster is empty", async () => {
  const transport: HttpTransport = {
    fetch: nodeSessionFetch((path) => Promise.resolve(path === rosterPath
      ? Response.json({ agents: [], unavailable_hosts: [] }) : new Response(null, { status: 404 }))),
  };
  const api = createHostApi(transport, vi.fn(), nodeBrowserOrigin);
  await expect(api.login("fixture")).resolves.toBeUndefined();
  expect((await api.liveChat.roster(signalled)).agents).toEqual([]);
});

it("parses external MCP roster metadata, display_to_user timeline entries, and unified chat_view updates", async () => {
  const external: LiveChatAgent = {
    agent: "0190a000-0000-7000-8000-000000009001",
    alias: "9001",
    label: "Architect",
    kind: "external",
    node: "mac-mini",
    harness: "external_mcp",
    status: "idling",
    last_seen_at: "2026-12-15T08:00:00Z",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: null, has_open_question: false },
    capabilities: {
      submit: true,
      stop: false,
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
    },
  };
  const base = `/api/agents/${external.agent}`;
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [external], unavailable_hosts: [] }));
    if (path.startsWith(`${base}/timeline`)) return Promise.resolve(Response.json(samplePage));
    if (path === `${base}/view`) {
      return Promise.resolve(Response.json({
        agent: external.agent,
        chat_view: { hidden: false, unread: false, seen_seq: "12", manual_unread_revision: null, has_open_question: false },
      }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = (await client.roster(signalled)).agents;
  expect(row).toEqual(external);
  const page = await client.timeline(row, { limit: 128 }, signalled);
  expect(page.items).toEqual(samplePage.items);
  const updatedView = await client.changeChatView(row, { action: "advance_chat_seen", up_to_seq: "12" });
  expect(updatedView).toEqual({
    hidden: false,
    unread: false,
    seen_seq: "12",
    manual_unread_revision: null, has_open_question: false,
  });
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/view`);
  expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({
    action: "advance_chat_seen",
    up_to_seq: "12",
  }));

  expect(() => readLiveRoster({ agents: [{ ...external, kind: "unknown" }], unavailable_hosts: [] })).toThrow("Invalid live Chat");
  expect(() => readLiveRoster({ agents: [{ ...external, status: "online" }], unavailable_hosts: [] })).toThrow("Invalid live Chat");
});

it("preserves canonical liveness and descendant fields on roster agents and subagents", () => {
  const worker = {
    source: "harness", agent: null, external_id: "conv-1", alias: null,
    label: "Background worker", status: "idling", harness: "antigravity", node: "node-y",
    model: null, started_at: "2026-12-13T09:00:00Z", last_active_at: "2026-12-13T09:00:00Z",
    display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 2,
    working: false, active: true, liveness: "active",
    has_live_schedule: true, has_live_background: true,
    active_descendants_count: 2, active_hidden_descendants_count: 2,
  } as const;
  const row = {
    ...live,
    status: "idling",
    working: false,
    active: true,
    liveness: "active",
    active_workers_count: 1,
    active_descendants_count: 4,
    active_hidden_descendants_count: 1,
    subagents: [worker],
  } as const;
  const [parsed] = readLiveRoster({ agents: [row], unavailable_hosts: [] });
  expect(parsed.working).toBe(false);
  expect(parsed.active).toBe(true);
  expect(parsed.liveness).toBe("active");
  expect(parsed.active_descendants_count).toBe(4);
  expect(parsed.active_hidden_descendants_count).toBe(1);
  expect(parsed.subagents).toEqual([worker]);
});

it("parses live agent steps snapshots and rejects error snapshots", async () => {
  const snapshot = {
    goal: "Inspect the change and wait for the CI check",
    steps: [
      { title: "Inspect", status: "done", status_changed_at: "2026-12-15T08:00:00Z" },
      { title: "Waiting for the CI check", status: "in_progress", status_changed_at: "2026-12-15T08:01:00+00:00" },
    ],
    updated_at: "2026-12-15T08:01:00Z",
    max_visible_items: 6,
  };
  const base = `/api/agents/${live.agent}`;
  let mode: "ok" | 404 | 405 | 500 | "bad" = "ok";
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live], unavailable_hosts: [] }));
    if (path === `${base}/steps`) {
      if (mode === 404 || mode === 405 || mode === 500) return Promise.resolve(new Response(null, { status: mode }));
      if (mode === "bad") return Promise.resolve(Response.json({ goal: "x", steps: [{ title: "x", status: "bogus", status_changed_at: "2026-12-15T08:00:00Z" }], updated_at: null, max_visible_items: 6 }));
      return Promise.resolve(Response.json(snapshot));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = (await client.roster(signalled)).agents;
  expect(await client.steps(row, signalled)).toEqual(snapshot);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/steps`);

  for (const status of [404, 405, 500] as const) {
    mode = status;
    await expect(client.steps(row, signalled)).rejects.toMatchObject({ status });
  }

  mode = "bad";
  await expect(client.steps(row, signalled)).rejects.toThrow("Invalid agent steps snapshot");

  expect(isAgentStepsSnapshot({ goal: null, steps: [], updated_at: null, max_visible_items: 6 })).toBe(true);
  expect(isAgentStepsSnapshot({ goal: null, steps: [], updated_at: null, max_visible_items: 0 })).toBe(false);
  expect(isAgentStepsSnapshot({ goal: "Step", steps: [{ title: "Step", status: "pending", status_changed_at: "not-a-date" }], updated_at: null, max_visible_items: 6 })).toBe(false);
  expect(isAgentStepsSnapshot({ goal: null, steps: snapshot.steps, updated_at: null, max_visible_items: 6 })).toBe(false);
  expect(isAgentStepsSnapshot({ goal: "Goal", steps: [], updated_at: null, max_visible_items: 6 })).toBe(false);
  expect(isAgentStepsSnapshot({
    ...snapshot,
    steps: [{ title: "Step", status: "blocked", status_changed_at: "2026-12-15T08:00:00Z" }],
  })).toBe(false);
});

it("fetches unscoped host commands and scoped per-agent commands", async () => {
  const catalog = [
    { name: "recap", description: "Recap", instruction_hint: "focus" },
    { name: "meiva-guide", description: "Guide", instruction_hint: "" },
  ];
  const base = `/api/agents/${live.agent}`;
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live], unavailable_hosts: [] }));
    if (path === "/api/commands") return Promise.resolve(Response.json({ commands: catalog }));
    if (path === `${base}/commands`) return Promise.resolve(Response.json({ commands: catalog }));
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = (await client.roster(signalled)).agents;
  expect(await client.commands(signalled)).toEqual(catalog);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe("/api/commands");

  expect(await client.agentCommands(row, signalled)).toEqual(catalog);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/commands`);
});

it("gates live activity reads on capabilities.activity", async () => {
  const withoutActivity: LiveChatAgent = {
    ...live,
    kind: "external",
    harness: "external_mcp",
    capabilities: { submit: true, stop: false },
  };
  const withActivity: LiveChatAgent = {
    ...live,
    agent: "0190a000-0000-7484-873b-dc20576b7fed",
    alias: "43",
    capabilities: { submit: true, stop: false, activity: true },
  };
  const stats = {
    agent_id: 43,
    window_hours: 24,
    applied_window_hours: 24,
    cost: {
      cost_usd: 0.25,
      cost_usd_api: 0.25,
      cost_usd_subscription: 0,
      unpriced_calls: 0,
      unpriced_calls_api: 0,
      unpriced_calls_subscription: 0,
      llm_calls: 3,
      incomplete_usage_reports: 0,
      tokens_in: 1200,
      tokens_out: 300,
      tokens_cached: 600,
      tokens_reasoning: 0,
      cache_hit_pct: 50,
    },
  };
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [withoutActivity, withActivity], unavailable_hosts: [] }));
    if (path === `/api/agents/${withActivity.agent}/activity?hours=24`) {
      return Promise.resolve(Response.json(stats));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [extRow, clusterRow] = (await client.roster(signalled)).agents;
  await expect(client.activity(extRow, 24, signalled)).rejects.toMatchObject({ status: 403 });
  expect(fetch.mock.calls.filter(([path]) => path.includes("/activity"))).toHaveLength(0);

  await expect(client.activity(clusterRow, 24, signalled)).resolves.toEqual(stats);
  expect(fetch.mock.calls.filter(([path]) => path.includes("/activity"))).toHaveLength(1);
});

it("validates Timeline v4 seq/rev cursors with the generated schema", () => {
  expect(readTimelinePageV4({ ...samplePage, next_before_seq: "37" }).next_before_seq).toBe("37");
  expect(() => readTimelinePageV4({ ...samplePage, next_before_seq: "0" })).toThrow("Invalid Timeline v4 page");
  expect(() => readTimelinePageV4({ ...samplePage, head_rev: "bad" })).toThrow("Invalid Timeline v4 page");
  expect(() => readTimelinePageV4({ ...samplePage, head_seq: "9223372036854775808" })).toThrow("Invalid Timeline v4 page");
});

it("rejects the retired allow_other question flag through the feed validator", () => {
  expect(() => readLiveQuestions({ open: [{
    id: 1, title: "Ship?", content: null, created_at: "2026-12-16T00:00:00Z",
    question: { type: "single_select", options: [{ id: "yes", label: "Yes" }], allow_other: true },
  }] })).toThrow("Invalid live questions.");
});

it("sets and validates agent labels via POST /api/agents/{agent}/label", async () => {
  const base = `/api/agents/${live.agent}`;
  let mode: "ok" | "clear" | "wrong-agent" | "missing-label" = "ok";
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live], unavailable_hosts: [] }));
    if (path === `${base}/label`) {
      if (mode === "ok") return Promise.resolve(Response.json({ agent: live.agent, label: "Reviewer" }));
      if (mode === "clear") return Promise.resolve(Response.json({ agent: live.agent, label: null }));
      if (mode === "wrong-agent") {
        return Promise.resolve(Response.json({ agent: "0190a000-0000-7000-8000-00000045a122", label: "Reviewer" }));
      }
      return Promise.resolve(Response.json({ agent: live.agent }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await expect(client.setLabel(live, "Reviewer")).rejects.toThrow("scope changed");
  const [row] = (await client.roster(signalled)).agents;
  expect(await client.setLabel(row, "Reviewer")).toBe("Reviewer");
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/label`);
  expect(fetch.mock.calls.at(-1)?.[1].method).toBe("POST");
  expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({ label: "Reviewer" }));

  mode = "clear";
  expect(await client.setLabel(row, "")).toBeNull();
  expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({ label: "" }));

  await expect(client.setLabel(row, "a".repeat(257))).rejects.toMatchObject({ status: 422 });

  mode = "wrong-agent";
  await expect(client.setLabel(row, "Reviewer")).rejects.toMatchObject({ status: 502 });

  mode = "missing-label";
  await expect(client.setLabel(row, "Reviewer")).rejects.toMatchObject({ status: 502 });
});
