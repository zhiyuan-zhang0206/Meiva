import { expect, it } from "vitest";

import { messageCardConfig } from "@/components/timeline/card";
import { inboundKind } from "@/components/timeline/model/runs";
import { groupTimelineSegments } from "@/components/timeline/model/segments";

import type { LiveTimelinePage, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";

import { currentLiveTurn, currentTimelineItems, latestEntrySuggestions, livePendingMessages } from "./timeline";

const agent = "0190a000-0000-7000-8000-000000000001";
const prior = [
  { id: "a".repeat(64), role: "user", content: "Earlier question", created_at: "2026-02-02T12:00:00Z" },
  { id: "b".repeat(64), role: "assistant", content: "Earlier answer", created_at: "2026-02-02T12:00:01Z" },
] as const;
const fresh: LiveTurn = {
  inbox_id: 1,
  generation: 0,
  input_source: "operator",
  input: "New question",
  reply: "New answer",
  status: "completed",
};

it("renders the prior block even when there are no live turns", () => {
  const items = currentTimelineItems([{ entries: [], next_before_id: null, prior_messages: prior }], [], "Unavailable", agent);
  expect(items.map(({ kind, source, payload, created_at, inbound_id }) => ({ kind, source, payload, created_at, inbound_id }))).toEqual([
    { kind: "inbound_chat", source: "user", payload: "Earlier question", created_at: prior[0].created_at, inbound_id: null },
    { kind: "agent_chat", source: null, payload: "Earlier answer", created_at: prior[1].created_at, inbound_id: null },
  ]);
});

it("joins the terminal block before live turns, preserving one stable item per message across re-reads", () => {
  const latest: LiveTimelinePage = {
    entries: [{ ...fresh, inbox_id: 2 }],
    next_before_id: 2,
  };
  const terminal: LiveTimelinePage = {
    entries: [fresh],
    next_before_id: null,
    prior_messages: prior,
  };
  const turns = [fresh, ...latest.entries];
  expect(currentTimelineItems([latest], latest.entries, "Unavailable", agent).map(({ payload }) => payload))
    .toEqual(["New question", "New answer"]);
  const items = currentTimelineItems([latest, terminal], turns, "Unavailable", agent);
  expect(items.map(({ payload }) => payload))
    .toEqual(["Earlier question", "Earlier answer", "New question", "New answer", "New question", "New answer"]);
  expect(new Set(items.map(({ item_id }) => item_id)).size).toBe(6);
  expect(items.every(({ runtimeQuoteEligible }) => runtimeQuoteEligible === true)).toBe(true);
  expect(items.map(({ item_id }) => item_id))
    .toEqual(currentTimelineItems([{ ...latest }, { ...terminal }], turns, "Unavailable", agent).map(({ item_id }) => item_id));
});

it("does not offer a quote from an unpublished reply or non-operator input", () => {
  const items = currentTimelineItems(undefined, [{ ...fresh, input_source: "other", reply: null, reply_unavailable: true }], "Unavailable", agent);
  expect(items.every(({ runtimeQuoteEligible }) => runtimeQuoteEligible === false)).toBe(true);
});

it("keeps real Owner work between the prompt and reply with stable, non-quotable IDs", () => {
  const workItems = [
    { item_id: "call", kind: "agent_code", payload: "Read" },
    { item_id: "result", kind: "code_output", payload: "Write", activity_pending: true },
  ] as const;
  const running = currentTimelineItems(undefined, [{ ...fresh, status: "running", reply: null, work_items: workItems }], "", agent);
  const complete = currentTimelineItems(undefined, [{
    ...fresh, work_items: [workItems[0], { ...workItems[1], activity_pending: false }],
  }], "", agent);
  expect(running.map(({ payload }) => payload)).toEqual(["New question", "Read", "Write"]);
  expect(complete.map(({ payload }) => payload)).toEqual(["New question", "Read", "Write", "New answer"]);
  expect(complete.slice(0, 3).map(({ item_id }) => item_id)).toEqual(running.map(({ item_id }) => item_id));
  expect(running[2]).toMatchObject({ partial: true, ownerWorkTurn: { active: true } });
  expect(complete[2]).toMatchObject({ ownerWorkTurn: { active: false }, runtimeQuoteEligible: false });
  expect(complete[2]).not.toHaveProperty("reading_locator");
});

it("keeps input and publication times independent of missing messages and Owner work", () => {
  const inputTime = "2026-12-14T03:10:01Z";
  const replyTime = "2026-12-14T03:11:02+00:00";
  const items = currentTimelineItems(undefined, [
    { ...fresh, input_created_at: inputTime, reply_created_at: replyTime, work_items: [{ item_id: "call", kind: "agent_code", payload: "Read" }] },
    { ...fresh, inbox_id: 2, input_created_at: null, reply: null, reply_unavailable: true },
    { ...fresh, inbox_id: 3, input_created_at: inputTime, reply_created_at: null },
  ], "Unavailable", agent);
  expect(items.map(({ kind, created_at, show_timestamp }) => [kind, created_at, show_timestamp])).toEqual([
    ["inbound_chat", inputTime, true],
    ["agent_code", null, false],
    ["agent_chat", replyTime, true],
    ["inbound_chat", null, false],
    ["system_marker", null, false],
    ["inbound_chat", inputTime, true],
    ["agent_chat", null, false],
  ]);
});

it("moves only unclaimed operator input into the pending queue and keeps its inbox identity", () => {
  const browserSendId = "web-send:d893592e-bbd0-4af6-9ea0-c95c15f05700";
  const operator = { ...fresh, status: "received", reply: null, browser_send_id: browserSendId } as const;
  const other = { ...operator, inbox_id: 2, input_source: "other" } as const;
  const claimed = { ...operator, status: "running" } as const;
  expect(livePendingMessages([operator, other], agent)).toEqual([
    expect.objectContaining({
      id: operator.inbox_id, content: operator.input, sender: "user", browser_send_id: browserSendId,
    }),
  ]);
  expect(currentTimelineItems(undefined, [operator, other], "", agent).map((item) => item.inbound_id))
    .toEqual([other.inbox_id]);
  expect(livePendingMessages([claimed, other], agent)).toEqual([]);
  expect(currentTimelineItems(undefined, [claimed, other], "", agent)).toEqual([
    expect.objectContaining({ inbound_id: operator.inbox_id, browser_send_id: browserSendId }),
    expect.objectContaining({ inbound_id: other.inbox_id }),
  ]);
});

it("shows completed progress in order and keeps private notes in the Workblock", () => {
  const workItems = [
    { item_id: "one", kind: "agent_chat", payload: "Started", user_facing: true },
    { item_id: "note", kind: "agent_chat", payload: "Private note", user_facing: false },
    { item_id: "two", kind: "agent_chat", payload: "Still working", user_facing: true },
  ] as const;
  const running = currentTimelineItems(undefined, [{
    ...fresh, status: "running", reply: null, work_items: workItems,
  }], "", agent);
  expect(running.slice(1).map(({ payload, ownerWorkTurn }) => [payload, Boolean(ownerWorkTurn)])).toEqual([
    ["Started", false], ["Private note", true], ["Still working", false],
  ]);
  const settled = currentTimelineItems(undefined, [{ ...fresh, work_items: workItems }], "", agent);
  expect(settled.map(({ payload }) => payload)).toEqual(["New question", "Private note", "New answer"]);
});

it("folds consecutive Owner wakeups and hidden replies through the last queued input", () => {
  const sender = "agent:01a27447-9673-7cd2-8e83-bc8b399fd9f1";
  const start = "2026-12-14T02:00:00Z";
  const later = "2026-12-14T02:02:00Z";
  const stopped = "2026-12-14T02:03:00Z";
  const wake: LiveTurn = {
    ...fresh, inbox_id: 2, input_source: "other", input_origin: sender,
    reply: null, started_at: start, ended_at: "2026-12-14T02:01:00Z",
    input_sender_label: "Gateway Sessions", input_sender_alias: "9934",
    work_items: [{ item_id: "hidden", kind: "agent_chat", payload: "Internal reply", user_facing: false }],
  };
  const running: LiveTurn = {
    ...wake, inbox_id: 4, status: "running", started_at: later, ended_at: undefined, work_items: [],
  };
  const entries: LiveTurn[] = [
    fresh,
    wake,
    { ...wake, inbox_id: 3, input_origin: "schedule" },
    running,
    { ...running, inbox_id: 5, status: "received", started_at: undefined, input_created_at: "2026-12-14T02:05:00Z" },
  ];
  const items = currentTimelineItems(undefined, entries, "", agent);
  const groups = groupTimelineSegments(items);
  expect(groups.map(({ kind }) => kind)).toEqual(["single", "single", "turn"]);
  expect(groups[2]).toMatchObject({
    ownerActive: true,
    summary: { startedAtMs: Date.parse(start), endedAtMs: null, agentMessages: 5 },
  });
  const merged = groups[2];
  expect(merged.kind === "turn" && merged.members.map(({ item }) => item)).toEqual(items.slice(2));
  expect(inboundKind(items[2].source)).toBe("agent");
  expect(messageCardConfig(items[2])?.title).toBe("Gateway Sessions (#9934)");

  entries[3] = { ...running, status: "reconciliation_required", ended_at: stopped };
  expect(groupTimelineSegments(currentTimelineItems(undefined, entries, "", agent))[2]).toMatchObject({
    ownerActive: false,
    summary: { startedAtMs: Date.parse(start), endedAtMs: Date.parse(stopped) },
  });
});

it("preserves pre-steer and post-steer public replies in settled steered cohorts without duplicating tail", () => {
  const root: LiveTurn = {
    inbox_id: 10,
    generation: 0,
    input_source: "operator",
    input: "Root question",
    input_created_at: "2026-12-15T00:00:00Z",
    started_at: "2026-12-15T00:00:00Z",
    ended_at: "2026-12-15T00:00:08Z",
    status: "completed",
    reply: null,
    work_items: [
      {
        item_id: "pre-reply",
        kind: "agent_chat",
        payload: "Pre-steer reply",
        user_facing: true,
        created_at: "2026-12-15T00:00:02Z",
      },
      {
        item_id: "post-reply",
        kind: "agent_chat",
        payload: "Post-steer reply",
        user_facing: true,
        created_at: "2026-12-15T00:00:07Z",
      },
    ],
  };
  const steered: LiveTurn = {
    inbox_id: 11,
    foreground_inbox_id: 10,
    generation: 0,
    input_source: "operator",
    input: "Steered follow-up",
    input_created_at: "2026-12-15T00:00:04Z",
    started_at: "2026-12-15T00:00:04Z",
    ended_at: "2026-12-15T00:00:08Z",
    status: "completed",
    reply: "Pre-steer reply\n\nPost-steer reply",
    reply_created_at: "2026-12-15T00:00:08Z",
  };
  const items = currentTimelineItems(undefined, [root, steered], "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Root question"],
    ["agent_chat", "Pre-steer reply"],
    ["inbound_chat", "Steered follow-up"],
    ["agent_chat", "Post-steer reply"],
  ]);
  expect(items[1]).toMatchObject({ user_facing: true, ownerWorkTurn: undefined });
  expect(items[3]).toMatchObject({ user_facing: true, ownerWorkTurn: undefined });
  expect(groupTimelineSegments(items).map(({ kind }) => kind)).toEqual(["single", "single", "single", "single"]);

  const legacyRoot: LiveTurn = {
    ...root,
    work_items: [{ item_id: "call-1", kind: "agent_code", payload: "Read", started_at: "2026-12-15T00:00:01Z" }],
  };
  const legacyItems = currentTimelineItems(undefined, [legacyRoot, steered], "Unavailable", agent);
  expect(legacyItems.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Root question"],
    ["agent_code", "Read"],
    ["inbound_chat", "Steered follow-up"],
    ["agent_chat", "Pre-steer reply\n\nPost-steer reply"],
  ]);
});

it("keeps earlier-timestamped reasoning before a steering boundary after a later-timestamped agent_chat", () => {
  const root: LiveTurn = {
    inbox_id: 20,
    generation: 0,
    input_source: "operator",
    input: "Start task",
    input_created_at: "2026-12-15T00:00:00Z",
    started_at: "2026-12-15T00:00:00Z",
    ended_at: "2026-12-15T00:00:15Z",
    status: "completed",
    reply: null,
    work_items: [
      {
        item_id: "late-chat",
        kind: "agent_chat",
        payload: "Post-steer reply",
        user_facing: true,
        created_at: "2026-12-15T00:00:12Z",
      },
      {
        item_id: "early-reasoning",
        kind: "agent_reasoning",
        payload: "Pre-steer thinking",
        started_at: "2026-12-15T00:00:05Z",
      },
      {
        item_id: "untimed-tool",
        kind: "agent_code",
        payload: "Pre-steer tool",
      },
    ],
  };
  const steered: LiveTurn = {
    inbox_id: 21,
    foreground_inbox_id: 20,
    generation: 0,
    input_source: "operator",
    input: "Steer mid-turn",
    input_created_at: "2026-12-15T00:00:10Z",
    started_at: "2026-12-15T00:00:10Z",
    ended_at: "2026-12-15T00:00:15Z",
    status: "completed",
    reply: "Post-steer reply",
    reply_created_at: "2026-12-15T00:00:15Z",
  };
  const items = currentTimelineItems(undefined, [root, steered], "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Start task"],
    ["agent_reasoning", "Pre-steer thinking"],
    ["agent_code", "Pre-steer tool"],
    ["inbound_chat", "Steer mid-turn"],
    ["agent_chat", "Post-steer reply"],
  ]);
});

it("renders proactive external display_to_user entries without an empty user bubble and exposes latest suggestions", () => {
  const display: LiveTurn = {
    inbox_id: 30,
    generation: 0,
    status: "completed",
    input: "",
    input_source: "other",
    reply: "Deployment check passed.",
    reply_created_at: "2026-12-15T08:05:00Z",
    entry_kind: "display_to_user",
    display_id: 7,
    suggestions: ["Ship to prod", "Wait"],
  };
  const items = currentTimelineItems(undefined, [display], "Unavailable", agent);
  expect(items).toHaveLength(1);
  expect(items[0]).toMatchObject({
    kind: "agent_chat",
    payload: "Deployment check passed.",
    user_facing: true,
    created_at: "2026-12-15T08:05:00Z",
  });
  expect(latestEntrySuggestions([display])).toEqual(["Ship to prod", "Wait"]);
  expect(latestEntrySuggestions([display, { ...fresh, inbox_id: 31, status: "running", reply: null }])).toBeUndefined();
});

it("infers steered cohorts when a legacy backend omits foreground_inbox_id on running turns", () => {
  const root: LiveTurn = {
    inbox_id: 51,
    generation: 0,
    input_source: "operator",
    input: "Start legacy run",
    input_created_at: "2026-12-15T07:15:58Z",
    started_at: "2026-12-15T07:15:58Z",
    ended_at: null,
    status: "running",
    reply: null,
    work_items: [
      {
        item_id: "w1",
        kind: "agent_reasoning",
        payload: "First step",
        started_at: "2026-12-15T07:20:00Z",
      },
      {
        item_id: "r1",
        kind: "agent_chat",
        payload: "Reply after steer 52",
        user_facing: true,
        created_at: "2026-12-15T08:13:27Z",
      },
      {
        item_id: "r2",
        kind: "agent_chat",
        payload: "Reply after steer 53",
        user_facing: true,
        created_at: "2026-12-15T09:21:12Z",
      },
    ],
  };
  const steer52: LiveTurn = {
    inbox_id: 52,
    generation: 0,
    input_source: "operator",
    input: "Follow up 52",
    input_created_at: "2026-12-15T07:43:30Z",
    started_at: "2026-12-15T07:43:30Z",
    ended_at: null,
    status: "running",
    reply: null,
    work_items: [],
  };
  const steer53: LiveTurn = {
    inbox_id: 53,
    generation: 0,
    input_source: "operator",
    input: "Follow up 53",
    input_created_at: "2026-12-15T09:01:32Z",
    started_at: "2026-12-15T09:01:32Z",
    ended_at: null,
    status: "running",
    reply: null,
    work_items: [],
  };

  const entries = [root, steer52, steer53];
  const items = currentTimelineItems(undefined, entries, "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Start legacy run"],
    ["agent_reasoning", "First step"],
    ["inbound_chat", "Follow up 52"],
    ["agent_chat", "Reply after steer 52"],
    ["inbound_chat", "Follow up 53"],
    ["agent_chat", "Reply after steer 53"],
  ]);
  const activeWorkIds = new Set(
    items.filter((item) => item.ownerWorkTurn?.active === true).map((item) => item.ownerWorkTurn?.id),
  );
  expect(activeWorkIds.size).toBe(1);
  expect(currentLiveTurn(entries, { generation: 0 })?.inbox_id).toBe(51);
});
