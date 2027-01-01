import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import type { TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";

import { createTimelineState, orderedTimelineItems } from "./timeline";
import { itemsInContextOrder, latestSuggestions, tailSeq, toBackendTimelineItem } from "./timeline-view-model";
import {
  applyLiveFrame,
  CACHED_CONVERSATIONS_MAX,
  prependOlder,
  reconcileTail,
  retainTimeline,
  timelineQueryKey,
  type CachedTimeline,
} from "./timeline-cache";

function item(seq: number, overrides: Partial<TimelineItemV4> = {}): TimelineItemV4 {
  return {
    item_id: `i${seq}`, seq: String(seq), rev: String(seq), kind: "assistant_message",
    status: "completed", show_timestamp: true, payload: `row ${seq}`, body_state: "available", meta: {},
    ...overrides,
  };
}

function page(items: readonly TimelineItemV4[], overrides: Partial<TimelinePageV4> = {}): TimelinePageV4 {
  return {
    head_seq: items.at(-1)?.seq ?? "0",
    head_rev: items.at(-1)?.rev ?? "0",
    items: [...items],
    next_before_seq: null,
    next_after_seq: null,
    active_turn_id: null,
    run_status: "idle",
    server_now: "2026-12-21T00:00:00Z",
    ...overrides,
  };
}

function cached(items: readonly TimelineItemV4[], nextBeforeSeq: string | null = null): CachedTimeline {
  return {
    itemsById: createTimelineState(items),
    historyCursor: nextBeforeSeq === null ? null : { beforeSeq: nextBeforeSeq },
    headRev: items.at(-1)?.rev ?? "0",
    run: { activeTurnId: null, status: "idle" },
    serverClockOffsetMs: 0,
  };
}

const ids = (timeline: CachedTimeline) => orderedTimelineItems(timeline.itemsById).map(({ item: row }) => row.item_id);

describe("reconcileTail", () => {
  it("keeps older loaded pages and their cursor when the tail overlaps them", () => {
    const held = cached([item(3), item(4), item(5)], "3");
    const next = reconcileTail(held, held, page([item(5), item(6)], { next_before_seq: "5" }), 0);
    expect(ids(next)).toEqual(["i3", "i4", "i5", "i6"]);
    expect(next.historyCursor?.beforeSeq).toBe("3");
    expect(next.headRev).toBe("6");
  });

  it("replaces the rows when more than a page arrived since they were read", () => {
    const held = cached([item(3), item(4)], "3");
    const next = reconcileTail(held, held, page([item(200), item(201)], { next_before_seq: "200" }), 0);
    expect(ids(next)).toEqual(["i200", "i201"]);
    expect(next.historyCursor?.beforeSeq).toBe("200");
  });

  it("judges the gap by the rows held at the request, not by rows streamed since", () => {
    const atRequest = cached([item(3), item(4)], "3");
    const streamed = cached([item(3), item(4), item(201)], "3");
    const next = reconcileTail(streamed, atRequest, page([item(200), item(201)], { next_before_seq: "200" }), 0);
    expect(ids(next)).toEqual(["i200", "i201"]);
  });

  it("replaces the rows when the host revision went back", () => {
    const held = cached([item(8), item(9)]);
    const next = reconcileTail(held, held, page([item(1)]), 0);
    expect(ids(next)).toEqual(["i1"]);
  });

  it("keeps the streamed text of a row the page reports at the same rev", () => {
    const held = cached([item(1, { status: "streaming", payload: "Hello world" })]);
    const next = reconcileTail(held, held, page([item(1, { status: "streaming", payload: "Hello" })]), 0);
    expect(next.itemsById.get("i1")?.item.payload).toBe("Hello world");
  });
});

describe("the run state", () => {
  const running = { type: "run_state", active_turn_id: "turn-1", run_status: "running" } as const;
  const idle = { type: "run_state", active_turn_id: null, run_status: "idle" } as const;

  it("follows the frames in both directions, and no row changes it", () => {
    const started = applyLiveFrame(cached([item(1)]), running);
    expect(started.run).toEqual({ activeTurnId: "turn-1", status: "running", turnStartedAt: null });
    const ended = applyLiveFrame(started, idle);
    expect(ended.run).toEqual({ activeTurnId: null, status: "idle", turnStartedAt: null });
    const late = item(2, { status: "streaming" });
    expect(applyLiveFrame(ended, { type: "item_upsert", rev: "2", delta_seq: 0, item: late }).run).toBe(ended.run);
  });

  it("comes from a page read unless a frame arrived while the page was being read", () => {
    const atRequest = cached([item(1)]);
    const runningPage = page([item(1)], { active_turn_id: "turn-1", run_status: "running", active_turn_inbox_ids: [1] });
    const fromPage = reconcileTail(atRequest, atRequest, runningPage, 0);
    expect(fromPage.run).toMatchObject({ status: "running", activeTurnInboxIds: [1] });
    const pickup = applyLiveFrame(atRequest, { ...running, active_turn_inbox_ids: [1, 2] });
    expect(reconcileTail(pickup, atRequest, runningPage, 0).run.activeTurnInboxIds).toEqual([1, 2]);
    const ended = applyLiveFrame(atRequest, idle);
    expect(reconcileTail(ended, atRequest, runningPage, 0).run.status).toBe("idle");
    const started = applyLiveFrame(atRequest, running);
    expect(reconcileTail(started, atRequest, page([item(1)]), 0).run.activeTurnId).toBe("turn-1");
  });
});

describe("prependOlder", () => {
  it("ignores an older page from before a replacement that reused the same sequence", () => {
    const original = cached([item(3)], "3");
    const replaced = cached([item(3, { item_id: "new" })], "3");
    const cursor = original.historyCursor!;
    const earlier = page([item(1), item(2)]);
    expect(prependOlder(replaced, cursor, earlier)).toBe(replaced);
    expect(ids(prependOlder(original, cursor, earlier))).toEqual(["i1", "i2", "i3"]);
  });
});

describe("retainTimeline", () => {
  it("keeps the most recently visited conversations and drops the rest", () => {
    const queryClient = new QueryClient();
    const visit = (scope: string) => {
      queryClient.setQueryData(timelineQueryKey(scope), cached([item(1)]));
      retainTimeline(queryClient, scope);
    };
    for (let index = 0; index < CACHED_CONVERSATIONS_MAX; index += 1) visit(`a${index}`);
    retainTimeline(queryClient, "a0");
    visit("extra");
    expect(queryClient.getQueryData(timelineQueryKey("a1"))).toBeUndefined();
    expect(queryClient.getQueryData(timelineQueryKey("a0"))).toBeDefined();
    expect(queryClient.getQueryData(timelineQueryKey("extra"))).toBeDefined();
    expect(queryClient.getQueryCache().findAll({ queryKey: ["live-timeline"] })).toHaveLength(CACHED_CONVERSATIONS_MAX);
  });
});


describe("turn previews", () => {
  const running = { type: "run_state", active_turn_id: "turn-1", run_status: "running" } as const;
  const preview = item(60, { item_id: "preview:turn-1:reply", turn_id: "turn-1", status: "streaming" });

  it.each(["user_message", "system_note"] as const)("replaces interleaved %s and its work in one replay", (kind) => {
    const opener = item(1);
    const steer = item(2, { item_id: "inbox:2", inbox_id: 2, status: "pending", kind });
    const before = item(60, { item_id: "preview:turn-1:before", turn_id: "turn-1", kind: "reasoning" });
    const placement = item(61, { item_id: "preview:turn-1:inbox:2", inbox_id: 2, turn_id: "turn-1", kind: "user_message", payload: "" });
    const after = item(62, { item_id: "preview:turn-1:after", turn_id: "turn-1", kind: "tool_call" });
    const display = (state: CachedTimeline) => itemsInContextOrder(orderedTimelineItems(state.itemsById)).map(({ item: row }) => row.item_id);
    const upsert = (state: CachedTimeline, row: TimelineItemV4, replay?: true) =>
      applyLiveFrame(state, { type: "item_upsert", rev: row.rev, item: row, replay });

    let state = applyLiveFrame(cached([opener, steer]), running);
    for (const row of [before, placement, after]) state = upsert(state, row, true);
    expect(display(state)).toEqual(["i1", "inbox:2"]);
    state = applyLiveFrame(state, { ...running, replay_head_rev: "2", preview_turn_ids: ["turn-1"] });
    const live = ["i1", before.item_id, "inbox:2", after.item_id];
    expect(display(state)).toEqual(live);
    expect(tailSeq(orderedTimelineItems(state.itemsById))).toBe("2");

    state = upsert(state, { ...placement, body_state: "unavailable" });
    const done = [
      item(2, { item_id: "before", rev: "3", turn_id: "saved", kind: "reasoning" }),
      { ...steer, seq: "3", rev: "4", turn_id: "saved", status: "completed" as const },
      item(4, { item_id: "after", rev: "5", turn_id: "saved", kind: "tool_call" }),
    ];
    for (const row of done) {
      state = upsert(state, row, true);
      expect(display(state)).toEqual(live);
    }
    // A record may settle while the adapter still reports its turn as active.
    state = applyLiveFrame(state, { ...running, replay_head_rev: "5", preview_turn_ids: ["turn-1"] });
    expect(display(state)).toEqual(["i1", "before", "inbox:2", "after"]);
    expect(upsert(state, item(63, {
      item_id: "preview:turn-1:late", turn_id: "turn-1", kind: "reasoning",
    }))).toBe(state);
    state = applyLiveFrame(state, { type: "run_state", run_status: "idle", replay_head_rev: "5", preview_turn_ids: [] });
    expect(display(reconcileTail(undefined, undefined, page([opener, ...done]), 0))).toEqual(display(state));
  });

  it("clears an ended preview if it lost its closing frame while disconnected", () => {
    const held = cached([item(1), preview]);
    const caughtUp = applyLiveFrame(held, { type: "run_state", run_status: "idle", replay_head_rev: "1", preview_turn_ids: [] });
    expect(ids(caughtUp)).toEqual(["i1"]);
  });

  it("quotes public previews as snapshots while suggestions and seen positions use the record", () => {
    const held = cached([item(1, { meta: { suggestions: ["From the record"] } }), preview]);
    const ordered = orderedTimelineItems(held.itemsById);
    expect(tailSeq(ordered)).toBe("1");
    expect(latestSuggestions(ordered)).toEqual(["From the record"]);
    const agent = "0190a000-0000-7000-8000-00000045a121";
    expect(toBackendTimelineItem(ordered[0], agent).runtimeQuoteMode).toBe("anchored");
    expect(toBackendTimelineItem(ordered[1], agent).runtimeQuoteMode).toBe("snapshot");
    for (const restricted of [
      { ...preview, meta: { reply_mode: "prefix" as const } },
      { ...preview, body_state: "unavailable" as const },
      { ...preview, kind: "reasoning" as const },
    ]) {
      expect(toBackendTimelineItem({ ...ordered[1], item: restricted }, agent).runtimeQuoteMode).toBe("unavailable");
    }
  });
});
