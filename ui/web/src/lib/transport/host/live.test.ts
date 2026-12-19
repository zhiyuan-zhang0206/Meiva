import { nodeBrowserOrigin, nodeSessionFetch } from "./node-session-test-mock";
import { describe, expect, it, vi } from "vitest";

import type { HttpTransport } from "../transport";
import { createHostApi } from "./api";
import { isAgentStepsSnapshot } from "./live-steps-wire";
import { readLiveQuestions, readQuestionsChanged } from "./live-question-wire";
import { readLiveWorkspaceDocument } from "./live-wire";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import {
  validateAttachedSendReceipt, validateAttachmentWindow, validateCancelTurnReceipt,
  validateChatViewReceipt, validateOpenQuestionsFeed, validateQuestionsChanged,
  validateSendReceipt, validateWorkspaceDocumentResponse,
} from "./wire-validators-generated.cjs";
import { readEarlierChatTimeline, readLiveRosterResult, readLiveTimeline, type LiveChatAgent, type LiveInboxTurn, type LiveTurn } from "./live-wire";

const readLiveRoster = (value: unknown) => readLiveRosterResult(value, ignore).agents;
const ignore = () => undefined;

const live: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-00000045a121", alias: "42",
  node: "node-x", harness: "claude_code", capabilities: { submit: true, stop: true },
};
const turn: LiveInboxTurn = {
  timeline_key: "inbox:37", timeline_seq: "37", inbox_id: 37, inbox_id_decimal: "37",
  status: "running", input: "Fixture", reply: null, cancel_requested: false,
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
  it("treats a missing or denied live roster as empty while keeping the Node session", async () => {
    for (const status of [403, 404, 405]) {
      const { api, client, fetch, notify } = await connected(() => Promise.resolve(new Response(null, { status })));
      expect(await client.roster(signalled)).toEqual([]);
      expect(() => client.prepareSubmit(live)).toThrow("unavailable");
      await expect(client.stop(live, turn)).rejects.toMatchObject({ status: 403 });
      await expect(client.timeline(live.agent, null, signalled)).rejects.toMatchObject({ status: 404 });
      expect(await api.checkAuth()).toEqual({ authenticated: true });
      expect(notify).not.toHaveBeenCalled();
      expect(fetch.mock.calls.map(([path]) => path)).toEqual([rosterPath]);
    }
  });

  it("skips malformed rows without granting access and rejects duplicate UUIDs", async () => {
    const malformed = [
      { ...live, capabilities: undefined }, { ...live, agent: "42" },
      { ...live, alias: "0042" }, { ...live, alias: 42 },
      { ...live, alias: "9223372036854775808" },
    ];
    const report = vi.fn();
    expect(readLiveRosterResult({ agents: [...malformed, live] }, report).agents).toEqual([live]);
    expect(report).toHaveBeenCalledTimes(malformed.length);
    const { client } = await connected(() => Promise.resolve(Response.json({ agents: malformed })));
    await expect(client.roster(signalled)).resolves.toEqual([]);
    expect(() => client.prepareSubmit(live)).toThrow("unavailable");
    expect(() => readLiveRoster({ agents: [live, { ...live, alias: "43" }] })).toThrow("lineage");
  });

  it.each([
    "2026-99-15T08:00:00Z",
    "2026-02-29T08:00:00Z",
    "2026-12-15T25:00:00Z",
    "2026-12-15T08:00:00+24:00",
  ])("reports and skips a roster row with invalid last_seen_at %s", (last_seen_at) => {
    const external = {
      ...live, kind: "external", harness: "external_mcp", status: "online",
      agent: "0190a000-0000-7000-8000-00000045a122",
    } as const;
    const healthy = { ...external, last_seen_at: "2024-02-29T08:00:00+05:30" };
    const invalid = {
      ...external, agent: "0190a000-0000-7000-8000-00000045a123", last_seen_at,
    };
    const report = vi.fn();
    expect(readLiveRosterResult({ agents: [live, invalid, healthy] }, report).agents)
      .toEqual([live, healthy]);
    expect(report).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("/last_seen_at"));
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
    expect(readLiveRosterResult({ agents: [first, second] }, ignore)).toEqual({
      agents: [first, second],
      incompleteNodes: new Set(),
    });
  });

  it("validates current Inspector metadata and visible lineage", () => {
    const parent = { agent: "0190a000-0000-7000-8000-00000045a122", alias: "211" } as const;
    const row = {
      ...live, alias: "405", label: "Studio", parent, llm_model: "current-model",
      reasoning_effort: "high", spawned_at: "2026-09-14T10:12:22Z",
    };
    expect(readLiveRoster({ agents: [row] })).toEqual([row]);
    for (const corrupt of [
      { ...row, parent: { agent: "228" } },
      { ...row, parent: { ...parent, alias: "not-an-alias" } },
      { ...row, llm_model: [] },
      { ...row, spawned_at: "2026-09-14T10:12:22-01:00" },
    ]) {
      expect(readLiveRoster({ agents: [corrupt] })).toEqual([]);
    }
    expect(() => readLiveRoster({ agents: [{ ...row, parent: { agent: row.agent } }] })).toThrow("lineage");
    const cycle = [row, { ...live, ...parent, parent: { agent: live.agent } }];
    expect(() => readLiveRoster({ agents: cycle })).toThrow("Invalid live Chat roster");
  });

  it("prefers explicit Host model settings over imported display metadata", () => {
    const row = { ...live, llm_model: "archived-model", reasoning_effort: "high" };
    expect(readLiveRoster({ agents: [row] })).toEqual([row]);
    for (const effort of [null, "medium"]) {
      const host_model = { model: "current-model", reasoning_effort: effort };
      const [current] = readLiveRoster({ agents: [{ ...row, host_model }] });
      expect(current.agent).toBe(row.agent);
      expect(current.llm_model).toBe("current-model");
      expect(current.reasoning_effort).toBe(effort ?? undefined);
    }
    for (const host_model of [{ model: "" }, { model: "current-model" }, { model: 5, reasoning_effort: null }]) {
      const report = vi.fn();
      expect(readLiveRosterResult({ agents: [{ ...row, host_model }] }, report).agents).toEqual([]);
      expect(report).toHaveBeenCalledWith(expect.stringContaining("malformed roster row"));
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
    })[0];
    const counts = { active_shells_count: 2, active_schedules_count: 3, active_workers_count: 4 };
    expect(parse({ ...worker, ...counts }).subagents).toEqual([{ ...worker, source: "platform", ...counts }]);
    expect(parse(worker).subagents).toEqual([{
      ...worker, source: "platform", active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
    }]);
    expect(parse({ ...worker, active_workers_count: -1 })).toBeUndefined();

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
      expect(parse(bad)).toBeUndefined();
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
    expect(readLiveRoster({ agents: [row] })).toEqual([row]);
    for (const bad of [
      { ...platformShell, shell_session_id: null },
      { ...platformShell, task_id: "harness:0" },
      { ...harnessShell, inspectable: true },
      { ...harnessShell, shell_session_id: 1 },
    ]) {
      expect(readLiveRoster({ agents: [{ ...live, shells: [bad] }] })).toEqual([]);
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
    expect(readLiveRoster({ agents: [row] })).toEqual([row]);
    expect(readLiveRoster({ agents: [live] })).toEqual([live]);
    for (const invalid of [
      { ...platform, status: "unknown" },
      { ...platform, external_id: harness.external_id },
      { ...harness, id: platform.id },
      { ...harness, next_launch_at: "2026-12-13" },
    ]) {
      expect(readLiveRoster({ agents: [{ ...live, active_schedules: [invalid] }] })).toEqual([]);
    }
  });

  it("validates rich Host work and accepts more than 64 items", () => {
    const item = { item_id: "call", kind: "agent_code", source: "Read", payload: "/path" };
    const page = { entries: [turn], next_cursor: null };
    const work_items = Array.from({ length: 70 }, (_, index) => ({ ...item, item_id: `call-${index}` }));
    const workPage = { ...page, entries: [{ ...turn, work_items }] };
    expect(readLiveTimeline(page, null, ignore)).toEqual(page);
    expect(readLiveTimeline(workPage, null, ignore)).toEqual(workPage);
    const progress = { item_id: "progress", kind: "agent_chat", user_facing: true, payload: "Working" };
    const running = { ...page, entries: [{ ...turn, status: "running", reply: null, work_items: [progress] }] };
    expect(readLiveTimeline(running, null, ignore)).toEqual(running);
    for (const invalid of [
      [{ ...item, item_id: "" }], [{ ...item, kind: "system_prompt" }],
      [{ ...item, payload: 1 }], [{ ...item, sdk_calls: [{ method: "Read" }] }],
    ]) {
      const report = vi.fn();
      expect(readLiveTimeline({ ...page, entries: [{ ...turn, work_items: invalid }] }, null, report).entries).toEqual([]);
      expect(report).toHaveBeenCalledWith(expect.stringContaining("malformed inbox row 37: /work_items/0"));
    }
  });

  it("validates optional Host message timestamps as UTC instants", () => {
    for (const fields of [
      {}, { input_created_at: null, reply_created_at: null },
      { input_created_at: "2026-12-14T03:10:01.123456+00:00", reply_created_at: "2026-12-14T03:11:02Z" },
    ]) {
      const page = { entries: [{ ...turn, ...fields }], next_cursor: null };
      expect(readLiveTimeline(page, null, ignore)).toEqual(page);
    }
    for (const fields of [
      { input_created_at: "2026-12-14T03:10:01" },
      { reply_created_at: "2026-12-14T03:11:02-08:00" },
      { reply_created_at: 123 },
    ]) {
      const page = { entries: [{ ...turn, ...fields }], next_cursor: null };
      const report = vi.fn();
      expect(readLiveTimeline(page, null, report).entries).toEqual([]);
      expect(report).toHaveBeenCalledOnce();
    }
  });

  it("uses the same authenticated origin and requires the exact send and cancel receipts", async () => {
    const typed = { ...live, capabilities: { submit: true, stop: true } };
    const base = `/api/agents/${live.agent}`;
    const { client, fetch } = await connected((path) => {
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [typed] }));
      if (path === `${base}/inbox`) {
        return Promise.resolve(Response.json({
          agent: live.agent, operation_key: "node-send-v2:once", digest: "fixture", inbox_operation_id: "fixture", inbox_id: 37, inserted: true,
        }));
      }
      if (path === `${base}/turns/37/cancel`) return Promise.resolve(Response.json({ ...turn, agent: live.agent, cancel_requested: true }));
      return Promise.resolve(Response.json({ entries: [turn], next_cursor: "seq1:37" }));
    });
    const [row] = await client.roster(signalled);
    expect(await client.timeline(row.agent, null, signalled)).toEqual({ entries: [turn], next_cursor: "seq1:37" });
    await expect(client.timeline(row.agent, "seq1:37", signalled)).rejects.toThrow("timeline cursor");
    await client.prepareSubmit(row)("node-send-v2:once", "Hello");
    expect(await client.stop(row, turn)).toEqual({ status: "running", cancel_requested: true });
    expect(fetch.mock.calls.map(([path, request]) => [
      path, request.method, request.body, request.mode, new Headers(request.headers).get("X-Meiva-Browser-Origin"),
    ])).toEqual([
      [rosterPath, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/timeline?order=desc&limit=32`, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/timeline?order=desc&limit=32&before=seq1%3A37`, "GET", undefined, "same-origin", nodeBrowserOrigin()],
      [`${base}/inbox`, "POST", '{"operation_key":"node-send-v2:once","content":"Hello"}', "same-origin", nodeBrowserOrigin()],
      [`${base}/turns/37/cancel`, "POST", '{}', "same-origin", nodeBrowserOrigin()],
    ]);
  });

  it("submits a quote and an attachment with a single operation key", async () => {
    const row = { ...live, capabilities: { submit: true, stop: false, attachments: true } } as const;
    let inboxReads = 0;
    const { client, fetch } = await connected((path) => Promise.resolve(Response.json(
      path === rosterPath ? { agents: [row] } : {
        agent: row.agent,
        operation_key: inboxReads++ === 0 ? "node-send-v2:combined" : "node-send-v2:queued",
        digest: "fixture",
        inbox_operation_id: "fixture",
        inbox_id: 37,
        inserted: true,
      },
    )));
    const [agent] = await client.roster(signalled);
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
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [scoped, other] }));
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
    const [row] = await client.roster(signalled);
    const workspace = client.workspace(row);
    expect(await workspace.content(href, signalled, source)).toMatchObject({ root: { kind: "machine" }, content: "ab" });
    expect(await (await workspace.file(href, signalled, source)).text()).toBe("ab");
    await expect(workspace.content(forbidden, signalled, source)).rejects.toMatchObject({ status: 404 });
    expect(await workspace.content(href, signalled).catch((error: unknown) => String(error))).toMatch("Invalid workspace file");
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
    [403, "file_outside_scope", "This file is outside the permitted access scope."],
    [409, "file_generation_changed", "The agent's placement changed. Refresh the conversation and try again."],
    [503, "file_host_unreachable", "The agent's host is temporarily unreachable."],
    [403, "request_verification_failed", "The node could not verify the Chat request."],
  ])("reports workspace error %s %s", async (status, code, message) => {
    const agent = { ...live, capabilities: { ...live.capabilities, workspace_files: true } };
    const { client } = await connected((path) => Promise.resolve(path === rosterPath
      ? Response.json({ agents: [agent] })
      : Response.json({ code }, { status })));
    const [row] = await client.roster(signalled);
    await expect(client.workspace(row).content("report.md", signalled)).rejects.toMatchObject({ status, code, message });
  });

  it("keeps earlier completed messages on the terminal page outside the inbox cursor", async () => {
    const prior = [
      { id: "a".repeat(64), role: "user", content: "An earlier question", created_at: "2026-01-15T08:00:00Z" },
      { id: "b".repeat(64), role: "assistant", content: "An earlier answer", created_at: "2026-01-15T08:00:00.010001Z" },
    ];
    const { client } = await connected((path) => Promise.resolve(Response.json(
      path === rosterPath ? { agents: [live] } : { entries: [], next_cursor: null, prior_messages: prior },
    )));
    await client.roster(signalled);
    expect(await client.timeline(live.agent, null, signalled)).toEqual({ entries: [], next_cursor: null, prior_messages: prior });
    expect(readLiveTimeline({ entries: [turn], next_cursor: null, prior_messages: prior }, null, ignore).prior_messages).toEqual(prior);
    expect(() => readLiveTimeline({ entries: [turn], next_cursor: "seq1:37", prior_messages: prior }, null, ignore)).toThrow("Invalid prior Chat");
    for (const bad of [
      [prior[1], prior[0]],
      [prior[0], prior[0]],
      [{ ...prior[0], role: "tool" }],
      [{ ...prior[0], id: "not-a-message-id" }],
      [{ ...prior[0], created_at: "2026-01-15T08:00:00" }],
    ]) {
      expect(() => readLiveTimeline({ entries: [], next_cursor: null, prior_messages: bad }, null, ignore)).toThrow("Invalid prior Chat");
    }
  });

  it("refuses history cursor loops and prior-only responses with live entries", () => {
    const message = { id: "a".repeat(64), role: "assistant", content: "Older", created_at: "2026-01-15T08:00:00Z" };
    const page = { entries: [], next_cursor: null, prior_messages: [message], next_before_prior_id: "older:2" };
    expect(readEarlierChatTimeline(page, "older:1", ignore)).toEqual(page);
    expect(() => readEarlierChatTimeline(page, "older:2", ignore)).toThrow("Invalid earlier Chat page");
    expect(() => readEarlierChatTimeline({ ...page, entries: [turn] }, "older:1", ignore)).toThrow("Invalid earlier Chat page");
    expect(() => readLiveTimeline({ ...page, entries: [turn], next_cursor: "seq1:37" }, null, ignore)).toThrow();
    expect(() => readEarlierChatTimeline({ ...page, next_before_prior_id: "latest" }, "older:1", ignore)).toThrow("Invalid earlier Chat cursor");
  });

  it("accepts 4096 prior messages with two MiB of text without advancing the live cursor", () => {
    const prior_messages = Array.from({ length: 4096 }, (_, index) => ({
      id: index.toString(16).padStart(64, "0"),
      role: index % 2 === 0 ? "user" : "assistant",
      content: "a".repeat(512),
      created_at: "2026-01-15T08:00:00Z",
    }));
    const result = readLiveTimeline({ entries: [], next_cursor: null, prior_messages }, null, ignore);
    expect(result.prior_messages).toHaveLength(4096);
    expect(result.next_cursor).toBeNull();
  });

  it("reads only the two fixed documents and discards replies from a moved placement", async () => {
    let row = live;
    let finishRead: ((response: Response) => void) | undefined;
    const { client, fetch } = await connected((path) => {
      if (path === rosterPath) return Promise.resolve(Response.json({ agents: [row] }));
      if (path.endsWith("/to-user")) {
        return new Promise<Response>((resolve) => { finishRead = resolve; });
      }
      return Promise.resolve(Response.json({ content: null, modified_at: null }));
    });
    const [first] = await client.roster(signalled);
    const oldRead = client.workspaceDocument(first, "to-user", signalled);
    row = { ...live, node: "node-new" };
    await client.roster(signalled);
    finishRead?.(Response.json({ content: "previous host", modified_at: "2026-09-15T00:00:00Z" }));
    await expect(oldRead).rejects.toMatchObject({ status: 409 });
    await expect(client.workspaceDocument(first, "to-user", signalled)).rejects.toMatchObject({ status: 409 });
    expect(fetch.mock.calls.map(([path]) => path).filter((path) => path.includes("/workspace/"))).toEqual([
      `/api/agents/${live.agent}/workspace/to-user`,
    ]);
  });

  it("blocks stale placement and prior login after new grant snapshots", async () => {
    let active = live;
    const { api, client, fetch } = await connected(() => Promise.resolve(Response.json({ agents: [active] })));
    const [first] = await client.roster(signalled);
    const stale = client.prepareSubmit(first);
    active = { ...live, node: "node-y", capabilities: { submit: true, stop: false } };
    const [second] = await client.roster(signalled);
    await expect(stale("once", "Hello")).rejects.toMatchObject({ status: 403 });
    await expect(client.stop(second, turn)).rejects.toMatchObject({ status: 403 });
    const previousLogin = client.prepareSubmit(second);
    await api.logout();
    await api.login("fixture");
    await client.roster(signalled);
    await expect(previousLogin("once", "Hello")).rejects.toMatchObject({ status: 403 });
    expect(fetch.mock.calls.some(([, options]) => options.method === "POST")).toBe(false);
  });

  it.each([200, 403])("keeps outage-scoped grants until a definitive %i", async (status) => {
    const healthy = { ...live, agent: "0190a000-0000-7484-873b-dc20576b7fed", alias: "43", node: "healthy" };
    const roster = vi.fn<() => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ agents: [live, healthy] }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockRejectedValueOnce(new TypeError("Network connection lost"))
      .mockResolvedValueOnce(Response.json({ agents: [], incomplete_nodes: [live.node] }))
      .mockResolvedValueOnce(Response.json({ agents: [] }, { status }));
    const { client } = await connected(() => roster());
    const [row, omitted] = await client.roster(signalled);
    await expect(client.roster(signalled)).rejects.toMatchObject({ status: 503, retryable: true });
    expect(() => client.prepareSubmit(row)).not.toThrow();
    await expect(client.roster(signalled)).rejects.toThrow(TypeError);
    expect(() => client.prepareSubmit(row)).not.toThrow();
    await expect(client.roster(signalled)).resolves.toEqual([row]);
    expect(() => client.prepareSubmit(row)).not.toThrow();
    expect(() => client.prepareSubmit(omitted)).toThrow("unavailable");
    await expect(client.roster(signalled)).resolves.toEqual([]);
    expect(() => client.prepareSubmit(row)).toThrow("unavailable");
  });

  it("checks the shape of optional incomplete peer metadata", () => {
    expect(readLiveRosterResult({ agents: [] }, ignore).incompleteNodes).toEqual(new Set());
    expect(readLiveRosterResult({ agents: [], incomplete_nodes: ["main-mini"] }, ignore).incompleteNodes).toEqual(new Set(["main-mini"]));
    for (const invalid of [null, "main-mini", [""], [405]]) {
      expect(() => readLiveRoster({ agents: [], incomplete_nodes: invalid })).toThrow("/incomplete_nodes");
    }
  });

  it("rejects an unrelated receipt and unsafe cancellation instead of claiming success", async () => {
    const { client, fetch } = await connected((path) =>
      Promise.resolve(Response.json(path === rosterPath ? { agents: [live] } : {
        ...turn, agent: live.agent, operation_key: "different", inserted: false,
      })));
    const [row] = await client.roster(signalled);
    await expect(client.prepareSubmit(row)("once", "Hello")).rejects.toThrow("delivery receipt");
    await expect(client.stop(row, { ...turn, inbox_id_decimal: "38" })).rejects.toMatchObject({ status: 409 });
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

  it("leaves out and reports repeated or rounded inbox positions when paging", async () => {
    for (const [entries, kept] of [
      [[turn, turn], [turn]],
      [[{ ...turn, inbox_id: 9007199254740992, inbox_id_decimal: "9007199254740993" }], []],
    ] as const) {
      const { client } = await connected((path) => Promise.resolve(Response.json(path === rosterPath
        ? { agents: [live] } : { entries, next_cursor: null })));
      await client.roster(signalled);
      expect((await client.timeline(live.agent, null, signalled)).entries).toEqual(kept);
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

  const roster = reloaded.liveChat.roster(signalled);
  await requested.promise;
  response.resolve(Response.json({ agents: [live] }));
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
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live, uuidOnly] }));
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
  expect(await api.liveChat.roster(signalled)).toEqual([live, uuidOnly]);
  for (const row of [live, uuidOnly]) await api.liveChat.prepareSubmit(row)(key, "new input");
  expect(fetch.mock.calls.map(([path]) => path)).toEqual([
    rosterPath, ...[live, uuidOnly].map(({ agent }) => `/api/agents/${agent}/inbox`),
  ]);
});

it("authenticates when the live roster is empty", async () => {
  const transport: HttpTransport = {
    fetch: nodeSessionFetch((path) => Promise.resolve(path === rosterPath
      ? Response.json({ agents: [] }) : new Response(null, { status: 404 }))),
  };
  const api = createHostApi(transport, vi.fn(), nodeBrowserOrigin);
  await expect(api.login("fixture")).resolves.toBeUndefined();
  expect(await api.liveChat.roster(signalled)).toEqual([]);
});

it("parses external MCP roster metadata, display_to_user timeline entries, and unified chat_view updates", async () => {
  const external: LiveChatAgent = {
    agent: "0190a000-0000-7000-8000-000000009001",
    alias: "9001",
    label: "Architect",
    kind: "external",
    node: "mac-mini",
    harness: "external_mcp",
    status: "online",
    last_seen_at: "2026-12-15T08:00:00Z",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: null },
    capabilities: {
      submit: true,
      stop: false,
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
    },
  };
  const displayEntry: LiveTurn = {
    timeline_key: "inbox:50",
    timeline_seq: "50",
    inbox_id: 50,
    inbox_id_decimal: "50",
    status: "completed",
    input: "",
    input_source: "other",
    reply: "Rollout is ready.",
    reply_created_at: "2026-12-15T08:01:00Z",
    publication_id_decimal: "12",
    publication_seq: "12",
    entry_kind: "display_to_user",
    display_id: 12,
    suggestions: ["Approve rollout", "Hold"],
  };
  const base = `/api/agents/${external.agent}`;
  const { client, fetch } = await connected((path) => {
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [external] }));
    if (path.startsWith(`${base}/timeline`)) return Promise.resolve(Response.json({ entries: [displayEntry], next_cursor: null }));
    if (path === `${base}/view`) {
      return Promise.resolve(Response.json({
        agent: external.agent,
        operation_key: "view-op-1",
        chat_view: { hidden: false, unread: false, seen_seq: "12", manual_unread_revision: null },
      }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = await client.roster(signalled);
  expect(row).toEqual(external);
  const page = await client.timeline(row.agent, null, signalled);
  expect(page.entries).toEqual([displayEntry]);
  const updatedView = await client.changeChatView(row, { action: "advance_chat_seen", up_to_seq: "12" }, "view-op-1");
  expect(updatedView).toEqual({
    hidden: false,
    unread: false,
    seen_seq: "12",
    manual_unread_revision: null,
  });
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/view`);
  expect(fetch.mock.calls.at(-1)?.[1].body).toBe(JSON.stringify({
    action: "advance_chat_seen",
    up_to_seq: "12",
    operation_key: "view-op-1",
  }));

  expect(readLiveRoster({ agents: [{ ...external, kind: "unknown" }] })).toEqual([]);
});

it("parses live agent steps snapshots and degrades gracefully on 404 and 405", async () => {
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
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live] }));
    if (path === `${base}/steps`) {
      if (mode === 404 || mode === 405 || mode === 500) return Promise.resolve(new Response(null, { status: mode }));
      if (mode === "bad") return Promise.resolve(Response.json({ goal: "x", steps: [{ title: "x", status: "bogus", status_changed_at: "2026-12-15T08:00:00Z" }], updated_at: null, max_visible_items: 6 }));
      return Promise.resolve(Response.json(snapshot));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = await client.roster(signalled);
  expect(await client.steps(row, signalled)).toEqual(snapshot);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/steps`);

  mode = 404;
  expect(await client.steps(row, signalled)).toBeUndefined();

  mode = 405;
  expect(await client.steps(row, signalled)).toBeUndefined();

  mode = 500;
  await expect(client.steps(row, signalled)).rejects.toMatchObject({ status: 500 });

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
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [live] }));
    if (path === "/api/commands") return Promise.resolve(Response.json(catalog));
    if (path === `${base}/commands`) return Promise.resolve(Response.json(catalog));
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [row] = await client.roster(signalled);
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
    if (path === rosterPath) return Promise.resolve(Response.json({ agents: [withoutActivity, withActivity] }));
    if (path === `/api/agents/${withActivity.agent}/activity?hours=24`) {
      return Promise.resolve(Response.json(stats));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  const [extRow, clusterRow] = await client.roster(signalled);
  await expect(client.activity(extRow, 24, signalled)).rejects.toMatchObject({ status: 403 });
  expect(fetch.mock.calls.filter(([path]) => path.includes("/activity"))).toHaveLength(0);

  await expect(client.activity(clusterRow, 24, signalled)).resolves.toEqual(stats);
  expect(fetch.mock.calls.filter(([path]) => path.includes("/activity"))).toHaveLength(1);
});

it("validates timeline cursors with the generated owner pattern", () => {
  expect(readLiveTimeline({ entries: [turn], next_cursor: "seq1:37" }, null, ignore).next_cursor).toBe("seq1:37");
  expect(() => readLiveTimeline({ entries: [turn], next_cursor: "attached:bad" }, null, ignore)).toThrow("Invalid live Chat timeline");
  expect(() => readLiveTimeline({ entries: [turn], next_cursor: "attached:a:s:0:0:1" }, null, ignore)).toThrow("Invalid live Chat timeline");
  expect(() => readLiveTimeline({ entries: [turn], next_cursor: "seq1:9223372036854775808" }, null, ignore)).toThrow("Invalid live Chat timeline");
});

it("rejects the retired allow_other question flag through the feed validator", () => {
  expect(() => readLiveQuestions({ open: [{
    id: 1, title: "Ship?", content: null, created_at: "2026-12-16T00:00:00Z",
    question: { type: "single_select", options: [{ id: "yes", label: "Yes" }], allow_other: true },
  }] })).toThrow("Invalid live questions.");
});


it("consumes the shared wire fixture through the generated validators and owners", () => {
  const cases = JSON.parse(readFileSync(resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/web_wire_cases.json"), "utf8")) as {
    open_questions_feed: unknown; questions_changed: unknown; send_receipt: unknown;
    attached_send_receipt: unknown; cancel_turn_receipt: unknown; chat_view_receipt: unknown;
    workspace_document: unknown; attachment_window: unknown;
  };
  expect(validateOpenQuestionsFeed(cases.open_questions_feed)).toBe(true);
  expect(validateQuestionsChanged(cases.questions_changed)).toBe(true);
  expect(validateSendReceipt(cases.send_receipt)).toBe(true);
  expect(validateAttachedSendReceipt(cases.attached_send_receipt)).toBe(true);
  expect(validateCancelTurnReceipt(cases.cancel_turn_receipt)).toBe(true);
  expect(validateChatViewReceipt(cases.chat_view_receipt)).toBe(true);
  expect(validateWorkspaceDocumentResponse(cases.workspace_document)).toBe(true);
  expect(validateAttachmentWindow(cases.attachment_window)).toBe(true);
  expect(readLiveQuestions(cases.open_questions_feed)).toHaveLength(1);
  expect(readQuestionsChanged(cases.questions_changed)).toHaveLength(1);
  expect(readLiveWorkspaceDocument(cases.workspace_document)).toEqual({ content: null, modified_at: null });
});
