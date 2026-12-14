import { expect, it } from "vitest";

import type { LiveTimelinePage, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";

import { currentTimelineItems, livePendingMessages } from "./timeline";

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
