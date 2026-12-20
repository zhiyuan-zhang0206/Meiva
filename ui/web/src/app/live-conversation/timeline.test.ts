import { expect, it } from "vitest";

import { messageCardConfig } from "@/components/timeline/card";
import { inboundKind } from "@/components/timeline/model/runs";
import { groupTimelineSegments } from "@/components/timeline/model/segments";

import type { LiveCliTurn, LiveTimelinePage, LiveTurn } from "@/lib/transport/host/live-wire";

import { currentTimelineItems, latestEntrySuggestions, liveEntries, livePendingMessages } from "./timeline";

const agent = "0190a000-0000-7000-8000-000000000001";

function inboxFields(id: number): { timeline_key: string; timeline_seq: string; inbox_id: number; inbox_id_decimal: string } {
  return { timeline_key: `inbox:${id}`, timeline_seq: String(id), inbox_id: id, inbox_id_decimal: String(id) };
}
const prior = [
  { id: "a".repeat(64), role: "user", content: "Earlier question", created_at: "2026-02-02T12:00:00Z" },
  { id: "b".repeat(64), role: "assistant", content: "Earlier answer", created_at: "2026-02-02T12:00:01Z" },
] as const;
const fresh: LiveTurn = {
  ...inboxFields(1),
  input_source: "user",
  input: "New question",
  reply: "New answer",
  status: "completed",
};

it("renders the prior block even when there are no live turns", () => {
  const items = currentTimelineItems([{ entries: [], next_cursor: null, prior_messages: prior }], [], "Unavailable", agent);
  expect(items.map(({ kind, source, payload, created_at, inbound_id }) => ({ kind, source, payload, created_at, inbound_id }))).toEqual([
    { kind: "inbound_chat", source: "user", payload: "Earlier question", created_at: prior[0].created_at, inbound_id: null },
    { kind: "agent_chat", source: null, payload: "Earlier answer", created_at: prior[1].created_at, inbound_id: null },
  ]);
});

it("marks a waiting queued user input in the timeline instead of the pending strip", () => {
  const waiting: LiveTurn = {
    ...fresh,
    ...inboxFields(4),
    status: "received",
    reply: null,
    delivery: "queue",
    input_created_at: "2026-12-14T03:10:00+00:00",
  };
  const items = currentTimelineItems(undefined, [waiting], "Unavailable", agent);
  expect(items.find((item) => item.payload === "New question")).toMatchObject({ queued: true });
  expect(livePendingMessages([waiting], agent)).toEqual([]);
  const picked = currentTimelineItems(undefined, [{ ...waiting, status: "running" }], "Unavailable", agent);
  expect(picked.find((item) => item.payload === "New question")).not.toHaveProperty("queued");
});

it("joins the terminal block before live turns, preserving one stable item per message across re-reads", () => {
  const latest: LiveTimelinePage = {
    entries: [{ ...fresh, ...inboxFields(2) }],
    next_cursor: "seq1:2",
  };
  const terminal: LiveTimelinePage = {
    entries: [fresh],
    next_cursor: null,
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

it("allows quoting committed non-user inputs while keeping unavailable reply markers non-quotable", () => {
  const items = currentTimelineItems(undefined, [{ ...fresh, input_source: "other", reply: null, reply_unavailable: true }], "Unavailable", agent);
  expect(items[0]).toMatchObject({ kind: "inbound_chat", runtimeQuoteEligible: true });
  expect(items[1]).toMatchObject({ kind: "system_marker", runtimeQuoteEligible: false });
});

it("keeps real Host work between the prompt and reply with stable IDs and quotes settled work only", () => {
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
  expect(running[1]).toMatchObject({ partial: false, runtimeQuoteEligible: true });
  expect(running[2]).toMatchObject({ partial: true, runtimeQuoteEligible: false, hostWorkTurn: { active: true } });
  expect(complete[2]).toMatchObject({ hostWorkTurn: { active: false }, runtimeQuoteEligible: true });
  expect(complete[2]).not.toHaveProperty("reading_locator");
});

it("marks public MEIVA_DISPLAY_TO_USER work replies as quote-eligible in settled steered cohorts", () => {
  const first: LiveTurn = {
    ...fresh,
    ...inboxFields(10),
    reply: null,
    work_items: [
      { item_id: "pub-1", kind: "agent_chat", payload: "First public reply", user_facing: true },
      { item_id: "reason-1", kind: "agent_reasoning", payload: "Thinking step" },
    ],
  };
  const second: LiveTurn = {
    ...fresh,
    ...inboxFields(11),
    foreground_inbox_id: 10,
    input: "Steer follow-up",
    reply: "Second public reply",
    work_items: [
      { item_id: "pub-2", kind: "agent_chat", payload: "Second public reply", user_facing: true },
    ],
  };
  const items = currentTimelineItems(undefined, [first, second], "Unavailable", agent);
  const pub1 = items.find((item) => item.payload === "First public reply");
  const pub2 = items.find((item) => item.payload === "Second public reply");
  const reason = items.find((item) => item.payload === "Thinking step");
  expect(pub1).toMatchObject({ item_id: `host-live:${agent}:0:10:work:pub-1`, runtimeQuoteEligible: true, user_facing: true });
  expect(pub2).toMatchObject({ item_id: `host-live:${agent}:0:11:work:pub-2`, runtimeQuoteEligible: true, user_facing: true });
  expect(reason).toMatchObject({ item_id: `host-live:${agent}:0:10:work:reason-1`, runtimeQuoteEligible: true });
});

it("keeps input and publication times independent of missing messages and Host work", () => {
  const inputTime = "2026-12-14T03:10:01Z";
  const replyTime = "2026-12-14T03:11:02+00:00";
  const items = currentTimelineItems(undefined, [
    { ...fresh, input_created_at: inputTime, reply_created_at: replyTime, work_items: [{ item_id: "call", kind: "agent_code", payload: "Read" }] },
    { ...fresh, ...inboxFields(2), input_created_at: null, reply: null, reply_unavailable: true },
    { ...fresh, ...inboxFields(3), input_created_at: inputTime, reply_created_at: null },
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

it("moves only unclaimed user input into the pending queue and keeps its inbox identity", () => {
  const browserSendId = "web-send:0190a000-0000-47b9-81d8-9c2dc7b05bf6";
  const user = { ...fresh, status: "received", reply: null, browser_send_id: browserSendId } as const;
  const other = { ...user, ...inboxFields(2), input_source: "other" } as const;
  const claimed = { ...user, status: "running" } as const;
  expect(livePendingMessages([user, other], agent)).toEqual([
    expect.objectContaining({
      id: user.inbox_id, content: user.input, sender: "user", browser_send_id: browserSendId,
    }),
  ]);
  expect(currentTimelineItems(undefined, [user, other], "", agent).map((item) => item.inbound_id))
    .toEqual([other.inbox_id]);
  expect(livePendingMessages([claimed, other], agent)).toEqual([]);
  expect(currentTimelineItems(undefined, [claimed, other], "", agent)).toEqual([
    expect.objectContaining({ inbound_id: user.inbox_id, browser_send_id: browserSendId }),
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
  expect(running.slice(1).map(({ payload, hostWorkTurn }) => [payload, Boolean(hostWorkTurn)])).toEqual([
    ["Started", false], ["Private note", true], ["Still working", false],
  ]);
  const settled = currentTimelineItems(undefined, [{ ...fresh, work_items: workItems }], "", agent);
  expect(settled.map(({ payload }) => payload)).toEqual(["New question", "Private note", "New answer"]);
});

it("folds consecutive Host wakeups and hidden replies through the last queued input", () => {
  const sender = "agent:0190a000-0000-7000-8000-00000000f00f";
  const start = "2026-12-14T02:00:00Z";
  const later = "2026-12-14T02:02:00Z";
  const stopped = "2026-12-14T02:03:00Z";
  const wake: LiveTurn = {
    ...fresh, ...inboxFields(2), input_source: "other", input_origin: sender,
    reply: null, started_at: start, ended_at: "2026-12-14T02:01:00Z",
    input_sender_label: "Gateway Sessions", input_sender_alias: "9934",
    work_items: [{ item_id: "hidden", kind: "agent_chat", payload: "Internal reply", user_facing: false }],
  };
  const running: LiveTurn = {
    ...wake, ...inboxFields(4), status: "running", started_at: later, ended_at: undefined, work_items: [],
  };
  const entries: LiveTurn[] = [
    fresh,
    wake,
    { ...wake, ...inboxFields(3), input_origin: "schedule" },
    running,
    { ...running, ...inboxFields(5), status: "received", started_at: undefined, input_created_at: "2026-12-14T02:05:00Z" },
  ];
  const items = currentTimelineItems(undefined, entries, "", agent);
  const groups = groupTimelineSegments(items);
  expect(groups.map(({ kind }) => kind)).toEqual(["single", "single", "turn"]);
  expect(groups[2]).toMatchObject({
    hostActive: true,
    summary: { startedAtMs: Date.parse(start), endedAtMs: null, agentMessages: 5 },
  });
  const merged = groups[2];
  expect(merged.kind === "turn" && merged.members.map(({ item }) => item)).toEqual(items.slice(2));
  expect(inboundKind(items[2].source)).toBe("agent");
  expect(messageCardConfig(items[2])?.title).toBe("Message from Gateway Sessions");

  entries[3] = { ...running, status: "reconciliation_required", ended_at: stopped };
  expect(groupTimelineSegments(currentTimelineItems(undefined, entries, "", agent))[2]).toMatchObject({
    hostActive: false,
    summary: { startedAtMs: Date.parse(start), endedAtMs: Date.parse(stopped) },
  });
});

it("preserves pre-steer and post-steer public replies in settled steered cohorts without duplicating tail", () => {
  const root: LiveTurn = {
    ...inboxFields(10),
    input_source: "user",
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
    ...inboxFields(11),
    foreground_inbox_id: 10,
    input_source: "user",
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
  expect(items[1]).toMatchObject({ user_facing: true, hostWorkTurn: undefined });
  expect(items[3]).toMatchObject({ user_facing: true, hostWorkTurn: undefined });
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
    ...inboxFields(20),
    input_source: "user",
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
    ...inboxFields(21),
    foreground_inbox_id: 20,
    input_source: "user",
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
    ...inboxFields(30),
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
  expect(latestEntrySuggestions([display, { ...fresh, ...inboxFields(31), status: "running", reply: null }])).toBeUndefined();
});

it("renders a top-level CLI turn by its own key without borrowing an inbox row", () => {
  const cli: LiveCliTurn = {
    timeline_key: "cli:1:9",
    timeline_seq: "9",
    entry_kind: "cli_turn",
    publication_id: 9,
    publication_id_decimal: "9",
    result: {},
    reply: "Background task done.",
    reply_created_at: "2026-12-18T08:05:00Z",
  };
  const entries = liveEntries([
    { entries: [cli], next_cursor: null },
    { entries: [{ ...cli, reply: "Stale." }, fresh], next_cursor: null },
  ]);
  expect(entries).toEqual([fresh, cli]);
  const items = currentTimelineItems(undefined, entries, "Unavailable", agent);
  expect(items.map(({ item_id, kind, payload }) => [item_id, kind, payload])).toEqual([
    [`host-live:${agent}:0:1:0`, "inbound_chat", "New question"],
    [`host-live:${agent}:0:1:1`, "agent_chat", "New answer"],
    [`host-live:${agent}:0:cli:1:9:1`, "agent_chat", "Background task done."],
  ]);
  expect(items[2].runtimeQuoteEligible).toBe(false);
});


it("keeps a new user message below the previous reply when the previous turn has no end time", () => {
  const first: LiveTurn = {
    ...inboxFields(10),
    input_source: "user",
    input: "First question",
    input_created_at: "2026-12-16T16:20:00Z",
    started_at: "2026-12-16T16:20:00Z",
    status: "completed",
    reply: "First answer",
    reply_created_at: "2026-12-16T16:22:15Z",
  };
  const next: LiveTurn = {
    ...inboxFields(11),
    input_source: "user",
    input: "Second question",
    input_created_at: "2026-12-16T16:53:32Z",
    started_at: "2026-12-16T16:53:32Z",
    status: "running",
    reply: null,
    work_items: [],
  };
  const shown = (entries: readonly LiveTurn[]) =>
    currentTimelineItems(undefined, entries, "Unavailable", agent).map(({ payload }) => payload);
  expect(shown([first, next])).toEqual(["First question", "First answer", "Second question"]);
  const published: LiveTurn = { ...first, ...inboxFields(12), entry_kind: "display_to_user", input: "", input_created_at: first.reply_created_at };
  expect(shown([first, published, next]).at(-1)).toBe("Second question");
});

it("keeps mixed attached sources in page order and native replies in Working", () => {
  const input: LiveTurn = {
    inbox_id: 4, timeline_key: "inbox:4", input: "Ordinary prompt", reply: null,
    status: "completed", input_source: "user",
  };
  const work: LiveTurn = {
    inbox_id: 912, timeline_key: "native:binding:opening", input: "", reply: null,
    entry_kind: "display_to_user", status: "completed",
    native_items: [
      { item_id: "call", kind: "agent_code", payload: "Inspect fixture", show_timestamp: false, user_facing: false },
      { item_id: "note", kind: "agent_chat", payload: "Private result", show_timestamp: false, user_facing: false },
    ],
  };
  const publication: LiveTurn = {
    inbox_id: 4, timeline_key: "publication:4", input: "", reply: "Moved publication",
    status: "completed", entry_kind: "display_to_user",
  };
  const pages = [
    { entries: [publication, work], next_cursor: "attached:..." },
    { entries: [input], next_cursor: null },
  ];
  const ordered = liveEntries(pages);
  expect(ordered).toEqual([input, work, publication]);
  const items = currentTimelineItems(pages, ordered, "Unavailable", agent);
  expect(items.map(({ payload }) => payload)).toEqual(
    ["Ordinary prompt", "Inspect fixture", "Private result", "Moved publication"],
  );
  expect(items[2]).toMatchObject({ user_facing: false, runtimeQuoteEligible: false });
  expect(items[3]).toMatchObject({ inbound_id: null, user_facing: true, runtimeQuoteEligible: true });
});

it("keeps all inputs, one copy of root work_items, and the final reply across split desc pages", () => {
  const root: LiveTurn = {
    ...inboxFields(22),
    input_source: "user",
    input: "Batch root",
    input_created_at: "2026-12-15T01:00:00Z",
    started_at: "2026-12-15T01:00:00Z",
    ended_at: "2026-12-15T01:02:00Z",
    status: "completed",
    reply: "Final batch reply",
    reply_created_at: "2026-12-15T01:02:00Z",
    work_items: [
      { item_id: "w-1", kind: "agent_code", payload: "First step", started_at: "2026-12-15T01:00:10Z" },
      { item_id: "w-2", kind: "code_output", payload: "Second step", started_at: "2026-12-15T01:01:10Z" },
    ],
  };
  const steerOne: LiveTurn = {
    ...inboxFields(23),
    foreground_inbox_id: 22,
    input_source: "user",
    input: "Batch steer one",
    input_created_at: "2026-12-15T01:00:30Z",
    started_at: "2026-12-15T01:00:30Z",
    ended_at: "2026-12-15T01:02:00Z",
    status: "completed",
    reply: "Final batch reply",
    reply_created_at: "2026-12-15T01:02:00Z",
  };
  const steerTwo: LiveTurn = {
    ...inboxFields(24),
    foreground_inbox_id: 22,
    input_source: "other",
    input: "Batch steer two",
    input_created_at: "2026-12-15T01:01:30Z",
    started_at: "2026-12-15T01:01:30Z",
    ended_at: "2026-12-15T01:02:00Z",
    status: "completed",
    reply: "Final batch reply",
    reply_created_at: "2026-12-15T01:02:00Z",
  };
  const pages: LiveTimelinePage[] = [
    { entries: [steerTwo, steerOne], next_cursor: "seq1:23" },
    { entries: [root], next_cursor: null },
  ];
  const items = currentTimelineItems(pages, liveEntries(pages), "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Batch root"],
    ["agent_code", "First step"],
    ["inbound_chat", "Batch steer one"],
    ["code_output", "Second step"],
    ["inbound_chat", "Batch steer two"],
    ["agent_chat", "Final batch reply"],
  ]);
  expect(items.filter(({ kind }) => kind === "agent_code" || kind === "code_output").map(({ item_id }) => item_id))
    .toEqual([`host-live:${agent}:0:22:work:w-1`, `host-live:${agent}:0:22:work:w-2`]);
});

it("renders a live batched turn with work_items only on the primary entry", () => {
  const root: LiveTurn = {
    ...inboxFields(320),
    input_source: "user",
    input: "Live batch root",
    input_created_at: "2026-12-15T02:00:00Z",
    started_at: "2026-12-15T02:00:00Z",
    status: "running",
    reply: null,
    work_items: [
      { item_id: "live-1", kind: "agent_code", payload: "Active step", started_at: "2026-12-15T02:00:05Z" },
    ],
  };
  const steerOne: LiveTurn = {
    ...inboxFields(321),
    foreground_inbox_id: 320,
    input_source: "user",
    input: "Live steer 1",
    input_created_at: "2026-12-15T02:00:10Z",
    started_at: "2026-12-15T02:00:10Z",
    status: "running",
    reply: null,
  };
  const steerTwo: LiveTurn = {
    ...inboxFields(322),
    foreground_inbox_id: 320,
    input_source: "user",
    input: "Live steer 2",
    input_created_at: "2026-12-15T02:00:20Z",
    started_at: "2026-12-15T02:00:20Z",
    status: "running",
    reply: null,
  };
  const items = currentTimelineItems(undefined, [root, steerOne, steerTwo], "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Live batch root"],
    ["agent_code", "Active step"],
    ["inbound_chat", "Live steer 1"],
    ["inbound_chat", "Live steer 2"],
  ]);
});

it("orders steered user messages by input_created_at when running_timing copies the root started_at", () => {
  const rootStart = "2026-12-20T16:38:26Z";
  const root: LiveTurn = {
    ...inboxFields(323),
    input_source: "user",
    input: "Root request",
    input_created_at: "2026-12-20T16:38:17Z",
    started_at: rootStart,
    status: "running",
    reply: null,
    work_items: [
      { item_id: "w-before", kind: "agent_code", payload: "Work at 16:42", started_at: "2026-12-20T16:42:00Z", ended_at: "2026-12-20T16:42:04Z" },
      { item_id: "pub-before", kind: "agent_chat", payload: "Output at 16:42", user_facing: true, created_at: "2026-12-20T16:42:05Z" },
      { item_id: "w-after", kind: "agent_code", payload: "Work at 16:50", started_at: "2026-12-20T16:50:10Z" },
    ],
  };
  const steerOne: LiveTurn = {
    ...inboxFields(325),
    foreground_inbox_id: 323,
    input_source: "user",
    input: "Steer 325",
    input_created_at: "2026-12-20T16:49:01Z",
    started_at: rootStart,
    status: "running",
    reply: null,
  };
  const steerTwo: LiveTurn = {
    ...inboxFields(326),
    foreground_inbox_id: 323,
    input_source: "user",
    input: "Steer 326",
    input_created_at: "2026-12-20T16:49:49Z",
    started_at: rootStart,
    status: "running",
    reply: null,
  };
  const items = currentTimelineItems(undefined, [root, steerOne, steerTwo], "Unavailable", agent);
  expect(items.map(({ kind, payload }) => [kind, payload])).toEqual([
    ["inbound_chat", "Root request"],
    ["agent_code", "Work at 16:42"],
    ["agent_chat", "Output at 16:42"],
    ["inbound_chat", "Steer 325"],
    ["inbound_chat", "Steer 326"],
    ["agent_code", "Work at 16:50"],
  ]);
  const groups = groupTimelineSegments(items);
  expect(groups.map(({ kind }) => kind)).toEqual(["single", "turn", "single", "single", "single", "turn"]);
  expect(groups[1]).toMatchObject({ kind: "turn", hostActive: false });
  expect(groups[5]).toMatchObject({ kind: "turn", hostActive: true });
});
