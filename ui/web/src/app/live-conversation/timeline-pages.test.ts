import { describe, expect, it } from "vitest";

import { readTimelinePageV4, type TimelinePageV4 } from "@/lib/transport/host/live-wire";

import { createTimelineState, mergeTimelinePage, orderedTimelineItems } from "./timeline";

function page(items: TimelinePageV4["items"], overrides: Partial<TimelinePageV4> = {}): TimelinePageV4 {
  return readTimelinePageV4({
    head_seq: "4",
    head_rev: "5",
    items,
    next_before_seq: null,
    next_after_seq: null,
    active_turn_id: null,
    run_status: "idle",
    server_now: "2026-12-21T00:00:00Z",
    ...overrides,
  });
}

describe("Timeline v4 pages", () => {
  it("merges older pages and orders items strictly by BigInt seq", () => {
    const newest = page([
      {
        seq: "10", rev: "11", item_id: "m10", kind: "assistant_message", status: "completed",
        user_facing: true, show_timestamp: true, payload: "answer", body_state: "available", meta: {},
      },
    ], { head_seq: "10", head_rev: "11", next_before_seq: "10" });
    const older = page([
      {
        seq: "2", rev: "2", item_id: "m2", kind: "user_message", status: "completed",
        user_facing: true, show_timestamp: true, payload: "question", body_state: "available", meta: {},
      },
      {
        seq: "9", rev: "9", item_id: "m9", kind: "system_note", status: "completed",
        note_type: "peer_message", source: "agent:peer", user_facing: false, show_timestamp: true,
        payload: "peer update", body_state: "available", meta: { input_sender_label: "Peer" },
      },
    ], { head_seq: "10", head_rev: "11", next_before_seq: null });

    const state = mergeTimelinePage(createTimelineState(newest.items), older);
    expect(orderedTimelineItems(state).map(({ item }) => item.item_id)).toEqual(["m2", "m9", "m10"]);
  });

  it("keeps the newer rev when merging overlapping pages", () => {
    const initial = createTimelineState([
      {
        seq: "1", rev: "5", item_id: "m1", kind: "user_message", status: "completed",
        user_facing: true, show_timestamp: true, payload: "settled", body_state: "available", meta: {},
      },
    ]);
    const stale = page([
      {
        seq: "1", rev: "1", item_id: "m1", kind: "user_message", status: "pending",
        user_facing: true, show_timestamp: true, payload: "stale", body_state: "available", meta: {},
      },
    ]);
    const merged = mergeTimelinePage(initial, stale);
    expect(merged.get("m1")?.item.status).toBe("completed");
    expect(merged.get("m1")?.item.rev).toBe("5");
  });

  it("rejects duplicate item_id or invalid kind in a Timeline v4 page", () => {
    const dup = {
      seq: "1", rev: "1", item_id: "dup", kind: "user_message", status: "completed",
      user_facing: true, show_timestamp: true, payload: "a", body_state: "available", meta: {},
    };
    expect(() => readTimelinePageV4({
      head_seq: "2", head_rev: "2", items: [dup, { ...dup, seq: "2", rev: "2" }],
      next_before_seq: null, next_after_seq: null, active_turn_id: null, run_status: "idle",
      server_now: "2026-12-21T00:00:00Z",
    })).toThrow("duplicate item_id");
    expect(() => readTimelinePageV4({
      head_seq: "1", head_rev: "1", items: [{ ...dup, kind: "agent_code" }],
      next_before_seq: null, next_after_seq: null, active_turn_id: null, run_status: "idle",
      server_now: "2026-12-21T00:00:00Z",
    })).toThrow("Invalid Timeline v4 item");
  });
});
