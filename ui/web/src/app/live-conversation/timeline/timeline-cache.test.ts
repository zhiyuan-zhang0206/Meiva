import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import type { TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";

import { createTimelineState, orderedTimelineItems } from "./timeline";
import {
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
    nextBeforeSeq,
    headRev: items.at(-1)?.rev ?? "0",
    activeTurnId: null,
    working: false,
    serverClockOffsetMs: 0,
  };
}

const ids = (timeline: CachedTimeline) => orderedTimelineItems(timeline.itemsById).map(({ item: row }) => row.item_id);

describe("reconcileTail", () => {
  it("keeps older loaded pages and their cursor when the tail overlaps them", () => {
    const held = cached([item(3), item(4), item(5)], "3");
    const next = reconcileTail(held, held, page([item(5), item(6)], { next_before_seq: "5" }), 0);
    expect(ids(next)).toEqual(["i3", "i4", "i5", "i6"]);
    expect(next.nextBeforeSeq).toBe("3");
    expect(next.headRev).toBe("6");
  });

  it("replaces the rows when more than a page arrived since they were read", () => {
    const held = cached([item(3), item(4)], "3");
    const next = reconcileTail(held, held, page([item(200), item(201)], { next_before_seq: "200" }), 0);
    expect(ids(next)).toEqual(["i200", "i201"]);
    expect(next.nextBeforeSeq).toBe("200");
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

describe("prependOlder", () => {
  it("ignores a page whose cursor no longer adjoins the rows", () => {
    const replaced = cached([item(200)], "200");
    expect(prependOlder(replaced, "3", page([item(1), item(2)]))).toBe(replaced);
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
