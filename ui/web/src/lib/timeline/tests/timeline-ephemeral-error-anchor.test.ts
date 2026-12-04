import { act } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { groupIntoTurns } from "@/components/timeline/model/runs";

import type { BackendTimelineItem, SystemEvent } from "../../contracts/types";
import { sortPreservingEphemeralMarkers } from "../../fold";
import { mergeSnapshotWithStreaming } from "../timeline";
import { useTimelineStore } from "../timeline-store";

const AGENT = 6942;

function row(itemId: string, overrides: Partial<BackendTimelineItem> = {}): BackendTimelineItem {
  return {
    item_id: itemId,
    kind: "agent_chat",
    source: null,
    payload: "",
    created_at: "2026-11-29T08:05:00.000Z",
    inbound_id: null,
    show_timestamp: true,
    ...overrides,
  };
}

function userMsg(itemId: string, createdAt: string, payload: string): BackendTimelineItem {
  return row(itemId, {
    kind: "inbound_chat",
    source: "user",
    payload,
    created_at: createdAt,
  });
}

function reasoning(itemId: string, createdAt: string, reasoningMs: number): BackendTimelineItem {
  return row(itemId, {
    kind: "agent_reasoning",
    payload: "thinking",
    created_at: createdAt,
    started_at: new Date(Date.parse(createdAt) - reasoningMs).toISOString(),
    ended_at: createdAt,
  });
}

function toolCall(itemId: string, createdAt: string): BackendTimelineItem {
  return row(itemId, {
    kind: "agent_code",
    source: "Bash",
    payload: "ls",
    created_at: createdAt,
    started_at: createdAt,
    ended_at: createdAt,
  });
}

function snapshot(items: BackendTimelineItem[], msgCount = 0): SystemEvent {
  return {
    role: "timeline_snapshot",
    agent_id: AGENT,
    items,
    msg_count: msgCount,
  };
}

const store = () => useTimelineStore.getState();
const ids = () => store().items.map((it) => it.item_id);
const send = (nowMs: number, ...events: SystemEvent[]) =>
  act(() => {
    for (const ev of events) store().processSseEvent(ev, nowMs);
  });

beforeEach(() => {
  useTimelineStore.setState({
    activeThreadId: AGENT,
    items: [],
    compactBuffer: null,
    compactEpoch: 0,
    streamingIds: new Set(),
    streamingCode: false,
    turnActive: false,
    turnRunning: false,
    arrivedInboundIds: [],
    connectionState: "open",
    hasMoreOlder: false,
    loadingOlder: false,
    olderFetchCount: 0,
    liveCompact: null,
    compactReplaceSeq: 0,
    compactReplaceAgent: null,
    resetPending: false,
  });
});

describe("ephemeral _marker.* error anchoring across snapshots and subsequent turns (#6942)", () => {
  it("keeps historical SSE errors anchored in their original turns and prevents the new turn clock from jumping to 108m", () => {
    const err1Ms = Date.parse("2026-11-29T08:07:59.000Z");
    const err2Ms = Date.parse("2026-11-29T09:25:27.000Z");
    const turn3WorkStartMs = Date.parse("2026-11-29T09:55:00.000Z");
    const reportedAtMs = Date.parse("2026-11-29T09:55:58.000Z");
    const err1Id = `_marker.${new Date(err1Ms).toISOString()}`;
    const err2Id = `_marker.${new Date(err2Ms).toISOString()}`;

    send(
      Date.parse("2026-11-29T08:07:30.000Z"),
      snapshot([
        userMsg("h14281000.0", "2026-11-29T08:05:00.000Z", "first task"),
        reasoning("h14281700.0", "2026-11-29T08:06:00.000Z", 4_000),
        toolCall("h14281762.0", "2026-11-29T08:07:30.000Z"),
      ]),
    );
    send(err1Ms, { role: "error", agent_id: AGENT, content: "HarnessTurnHaltedError (16:07)" });

    send(
      err1Ms + 1_000,
      snapshot([toolCall("h14281762.0", "2026-11-29T08:07:30.000Z")]),
    );
    expect(ids()).toEqual(["h14281000.0", "h14281700.0", "h14281762.0", err1Id]);

    const turn2Items = [
      userMsg("h14290000.0", "2026-11-29T08:45:00.000Z", "second task"),
      reasoning("h14292000.0", "2026-11-29T08:45:05.000Z", 3_000),
      row("h14295000.0", {
        kind: "agent_chat",
        payload: "turn 2 reply",
        user_facing: true,
        created_at: "2026-11-29T08:45:10.000Z",
      }),
    ];
    send(Date.parse("2026-11-29T08:45:10.000Z"), snapshot(turn2Items));
    act(() => {
      store().reloadSnapshot(
        [
          userMsg("h14281000.0", "2026-11-29T08:05:00.000Z", "first task"),
          reasoning("h14281700.0", "2026-11-29T08:06:00.000Z", 4_000),
          toolCall("h14281762.0", "2026-11-29T08:07:30.000Z"),
          ...turn2Items,
        ],
        0,
        true,
      );
    });
    expect(ids()).toEqual([
      "h14281000.0",
      "h14281700.0",
      "h14281762.0",
      err1Id,
      "h14290000.0",
      "h14292000.0",
      "h14295000.0",
    ]);

    send(
      Date.parse("2026-11-29T09:25:00.000Z"),
      snapshot([
        userMsg("h14300000.0", "2026-11-29T09:20:00.000Z", "third task"),
        toolCall("h14305000.0", "2026-11-29T09:25:00.000Z"),
      ]),
    );
    send(err2Ms, { role: "error", agent_id: AGENT, content: "HarnessTurnHaltedError (17:25)" });

    send(
      Date.parse("2026-11-29T09:55:06.000Z"),
      snapshot([
        userMsg("h14310000.0", "2026-11-29T09:54:58.000Z", "fresh prompt"),
        reasoning("h14312000.0", "2026-11-29T09:55:02.000Z", 2_000),
        toolCall("h14313000.0", "2026-11-29T09:55:06.000Z"),
      ]),
      { role: "reasoning_start", agent_id: AGENT, item_id: "live.t4.msg:0" },
    );

    expect(ids()).toEqual([
      "h14281000.0",
      "h14281700.0",
      "h14281762.0",
      err1Id,
      "h14290000.0",
      "h14292000.0",
      "h14295000.0",
      "h14300000.0",
      "h14305000.0",
      err2Id,
      "h14310000.0",
      "h14312000.0",
      "h14313000.0",
      "live.t4.msg:0",
    ]);

    const groups = groupIntoTurns(store().items, { collapseTurns: true, liveIndex: null });
    const turnBlocks = groups.filter((g) => g.kind === "turn");
    expect(turnBlocks).toHaveLength(4);
    expect(turnBlocks[0].items.map((it) => it.item_id)).toContain(err1Id);
    expect(turnBlocks[2].items.map((it) => it.item_id)).toContain(err2Id);

    const activeTurn = turnBlocks[3];
    expect(activeTurn.items.map((it) => it.item_id)).toEqual([
      "h14312000.0",
      "h14313000.0",
      "live.t4.msg:0",
    ]);
    expect(activeTurn.summary.startedAtMs).toBe(turn3WorkStartMs);
    const liveClockMs = reportedAtMs - (activeTurn.summary.startedAtMs ?? 0);
    expect(liveClockMs).toBe(58_000);

    act(() => {
      store().prependOlder(
        [userMsg("h14200000.0", "2026-11-29T07:00:00.000Z", "older history")],
        false,
      );
    });
    expect(ids()).toEqual([
      "h14200000.0",
      "h14281000.0",
      "h14281700.0",
      "h14281762.0",
      err1Id,
      "h14290000.0",
      "h14292000.0",
      "h14295000.0",
      "h14300000.0",
      "h14305000.0",
      err2Id,
      "h14310000.0",
      "h14312000.0",
      "h14313000.0",
      "live.t4.msg:0",
    ]);
  });

  it("anchors an ephemeral error at its dropped partial's coordinate when a later snapshot cleans up the stale partial", () => {
    const prev: BackendTimelineItem[] = [
      userMsg("1.0", "2026-11-29T08:05:00.000Z", "ask"),
      row("2.0", { kind: "agent_reasoning", payload: "cut off", partial: true }),
      row("_marker.err1", {
        kind: "system_marker",
        payload: "error:stream failed",
        created_at: "2026-11-29T08:07:59.000Z",
      }),
    ];
    const snap: BackendTimelineItem[] = [
      userMsg("1.0", "2026-11-29T08:05:00.000Z", "ask"),
      userMsg("3.0", "2026-11-29T09:54:58.000Z", "retry"),
    ];
    const merged = mergeSnapshotWithStreaming(prev, snap, 4);
    expect(merged.map((it) => it.item_id)).toEqual(["1.0", "_marker.err1", "3.0"]);
  });

  it("keeps a leading ephemeral error anchored before its following item across prependOlder", () => {
    useTimelineStore.setState({
      items: [
        row("_marker.early", { kind: "system_marker", payload: "error:early" }),
        userMsg("5.0", "2026-11-29T09:00:00.000Z", "later"),
      ],
      hasMoreOlder: true,
    });
    act(() => {
      store().prependOlder(
        [
          userMsg("1.0", "2026-11-29T08:00:00.000Z", "older 1"),
          row("2.0", { payload: "older 2", created_at: "2026-11-29T08:01:00.000Z" }),
        ],
        false,
      );
    });
    expect(ids()).toEqual(["1.0", "2.0", "_marker.early", "5.0"]);
  });

  it("drops pre-gap ephemeral markers on a disjoint snapshot gap so they cannot teleport into the new tail window", () => {
    useTimelineStore.setState({
      items: [
        row("h0.0", { kind: "system_prompt", payload: "PROMPT", created_at: null }),
        userMsg("h100.0", "2026-11-29T08:05:00.000Z", "old msg"),
        row("_marker.old", {
          kind: "system_marker",
          payload: "error:pre-gap failure",
          created_at: "2026-11-29T08:07:59.000Z",
        }),
        toolCall("h200.0", "2026-11-29T08:10:00.000Z"),
      ],
    });
    act(() => {
      store().reloadSnapshot(
        [
          row("h0.0", { kind: "system_prompt", payload: "PROMPT", created_at: null }),
          userMsg("h9000.0", "2026-11-29T09:54:58.000Z", "post-gap msg"),
          reasoning("h9100.0", "2026-11-29T09:55:02.000Z", 2_000),
        ],
        9200,
        true,
      );
    });
    expect(ids()).toEqual(["h0.0", "h9000.0", "h9100.0"]);
  });

  it("preserves back-to-back _marker.* order behind their anchor while keeping live.* overlays at the tail", () => {
    const err1 = row("_marker.err1", { kind: "system_marker", payload: "error:1" });
    const err2 = row("_marker.err2", { kind: "system_marker", payload: "error:2" });
    const live = row("live.t2.msg:0", { kind: "agent_reasoning", payload: "live" });
    const prev = [row("h10.0"), err1, err2, row("h20.0"), live];
    const next = [...prev, row("h30.0"), row("h5.0")];
    expect(sortPreservingEphemeralMarkers(next, prev).map((it) => it.item_id)).toEqual([
      "h5.0",
      "h10.0",
      "_marker.err1",
      "_marker.err2",
      "h20.0",
      "h30.0",
      "live.t2.msg:0",
    ]);
  });
});
