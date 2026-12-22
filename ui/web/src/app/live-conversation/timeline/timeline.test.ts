import { describe, expect, it } from "vitest";

import type { TimelineItemV4Wire } from "@/lib/contracts/types";

import {
  applyItemDelta,
  applyItemUpsert,
  createTimelineState,
  mergeTimelinePage,
  orderedTimelineItems,
  type TimelineStateMap,
} from "./timeline";
import {
  hasWaitingInput,
  latestSuggestions,
  pendingUserMessages,
  tailSeq,
  toBackendTimelineItem,
} from "./timeline-view-model";

const AGENT = "0190a000-0000-7000-8000-00000045a121";

function item(overrides: Partial<TimelineItemV4Wire> & Pick<TimelineItemV4Wire, "item_id" | "seq" | "rev">): TimelineItemV4Wire {
  return {
    kind: "assistant_message",
    status: "completed",
    show_timestamp: true,
    payload: "",
    body_state: "available",
    meta: {},
    ...overrides,
  };
}

describe("Timeline v4 reducer", () => {
  it("orders items strictly by BigInt(seq) even past MAX_SAFE_INTEGER", () => {
    const state = createTimelineState([
      item({ item_id: "b", seq: "9007199254740993", rev: "2" }),
      item({ item_id: "a", seq: "9007199254740992", rev: "1" }),
      item({ item_id: "c", seq: "9007199254740994", rev: "3" }),
    ]);
    expect(orderedTimelineItems(state).map((e) => e.item.item_id)).toEqual(["a", "b", "c"]);
  });

  it("applies item_upsert monotonically by BigInt(rev) and syncs delta_seq", () => {
    let state: TimelineStateMap = createTimelineState([
      item({ item_id: "r1", seq: "1", rev: "5", status: "streaming", payload: "hi" }),
    ]);
    // Stale rev is ignored
    state = applyItemUpsert(state, {
      type: "item_upsert",
      rev: "4",
      item: item({ item_id: "r1", seq: "1", rev: "4", status: "completed", payload: "stale" }),
    });
    expect(state.get("r1")?.item.status).toBe("streaming");
    expect(state.get("r1")?.item.payload).toBe("hi");

    // Equal rev streaming snapshot updates payload and deltaSeq
    state = applyItemUpsert(state, {
      type: "item_upsert",
      rev: "5",
      item: item({ item_id: "r1", seq: "1", rev: "5", status: "streaming", payload: "hello" }),
      delta_seq: 3,
    });
    expect(state.get("r1")?.item.payload).toBe("hello");
    expect(state.get("r1")?.deltaSeq).toBe(3);

    // Newer rev completes item and clears deltaSeq
    state = applyItemUpsert(state, {
      type: "item_upsert",
      rev: "6",
      item: item({ item_id: "r1", seq: "1", rev: "6", status: "completed", payload: "hello world" }),
    });
    expect(state.get("r1")?.item.status).toBe("completed");
    expect(state.get("r1")?.deltaSeq).toBeNull();
  });

  it("appends item_delta strictly on delta_seq === local + 1, ignores <=, and marks deltaGap on > +1", () => {
    let state: TimelineStateMap = createTimelineState([
      item({ item_id: "s1", seq: "1", rev: "10", status: "streaming", payload: "ab" }),
    ]);
    // Valid +1 append
    state = applyItemDelta(state, {
      type: "item_delta", item_id: "s1", base_rev: "10", delta_seq: 1, delta: "cd",
    });
    expect(state.get("s1")?.item.payload).toBe("abcd");
    expect(state.get("s1")?.deltaSeq).toBe(1);
    expect(state.get("s1")?.deltaGap).toBe(false);

    // Duplicate <= is idempotent no-op
    const same = applyItemDelta(state, {
      type: "item_delta", item_id: "s1", base_rev: "10", delta_seq: 1, delta: "XX",
    });
    expect(same).toBe(state);

    // Wrong base_rev is ignored
    const wrongBase = applyItemDelta(state, {
      type: "item_delta", item_id: "s1", base_rev: "9", delta_seq: 2, delta: "XX",
    });
    expect(wrongBase).toBe(state);

    // Gap (> local + 1) marks deltaGap without corrupting payload
    state = applyItemDelta(state, {
      type: "item_delta", item_id: "s1", base_rev: "10", delta_seq: 4, delta: "gh",
    });
    expect(state.get("s1")?.item.payload).toBe("abcd");
    expect(state.get("s1")?.deltaGap).toBe(true);
    expect(state.get("s1")?.deltaSeq).toBe(1);

    // Authoritative item_upsert heals deltaGap
    state = applyItemUpsert(state, {
      type: "item_upsert",
      rev: "11",
      item: item({ item_id: "s1", seq: "1", rev: "11", status: "completed", payload: "abcdefgh" }),
    });
    expect(state.get("s1")?.deltaGap).toBe(false);
    expect(state.get("s1")?.item.payload).toBe("abcdefgh");
  });

  it("moves an existing inbox item to its promoted seq on item_upsert without duplicating", () => {
    let state: TimelineStateMap = createTimelineState([
      item({ item_id: "inbox:1", seq: "10", rev: "10", kind: "user_message", status: "completed", inbox_id: 1, payload: "u1" }),
      item({ item_id: "inbox:2", seq: "11", rev: "11", kind: "user_message", status: "pending", inbox_id: 2, payload: "u2" }),
      item({ item_id: "w1", seq: "12", rev: "12", kind: "reasoning", status: "completed", payload: "worked 1" }),
      item({ item_id: "a1", seq: "13", rev: "13", kind: "assistant_message", status: "completed", payload: "reply 1" }),
    ]);

    state = applyItemUpsert(state, {
      type: "item_upsert",
      rev: "14",
      item: item({ item_id: "inbox:2", seq: "14", rev: "14", kind: "user_message", status: "completed", inbox_id: 2, payload: "u2" }),
    });

    const ordered = orderedTimelineItems(state);
    expect(ordered.map(({ item: entry }) => [entry.item_id, entry.seq, entry.status])).toEqual([
      ["inbox:1", "10", "completed"],
      ["w1", "12", "completed"],
      ["a1", "13", "completed"],
      ["inbox:2", "14", "completed"],
    ]);
  });

  it("merges overlapping pages without regressing rev", () => {
    const base = createTimelineState([
      item({ item_id: "i1", seq: "1", rev: "8", status: "completed", payload: "new" }),
    ]);
    const merged = mergeTimelinePage(base, {
      head_seq: "2", head_rev: "9", next_before_seq: null, next_after_seq: null,
      active_turn_id: null, run_status: "idle", server_now: "2026-12-21T00:00:00Z",
      items: [
        item({ item_id: "i1", seq: "1", rev: "2", status: "pending", payload: "old" }),
        item({ item_id: "i2", seq: "2", rev: "9", status: "completed", payload: "added" }),
      ],
    });
    expect(merged.get("i1")?.item.payload).toBe("new");
    expect(merged.get("i2")?.item.payload).toBe("added");
  });
});

describe("Timeline v4 view model helpers", () => {
  it("reads the tail position from the newest item of any kind", () => {
    const ordered = orderedTimelineItems(createTimelineState([
      item({
        item_id: "reply:1", seq: "1", rev: "1", kind: "assistant_message", status: "completed",
        payload: "MEIVA_DISPLAY_TO_USER\nvisible", meta: { reply_mode: "prefix" },
      }),
      item({
        item_id: "hidden:2", seq: "2", rev: "2", kind: "assistant_message", status: "completed",
        payload: "MEIVA_HIDE_FROM_USER\nwork", meta: { reply_mode: "prefix" },
      }),
      item({
        item_id: "gap:3", seq: "3", rev: "3", kind: "system_note", status: "failed",
        note_type: "platform_notice", source: "projection_gap", payload: "gap",
      }),
    ]));
    expect(tailSeq(ordered)).toBe("3");
    expect(tailSeq([])).toBeNull();
  });

  it("projects metadata, note_type, note_harness, pending messages, suggestions, and active status", () => {
    const state = createTimelineState([
      item({
        item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", status: "pending",
        inbox_id: 1, source: "user", payload: "hello", meta: { browser_send_id: "b-1" },
      }),
      item({
        item_id: "note:1", seq: "2", rev: "2", kind: "system_note", status: "completed",
        note_type: "peer_message", note_harness: "claude_code", source: "agent:peer",
        payload: "ping",
        meta: { input_sender_label: "Worker", input_sender_alias: "7" },
      }),
      item({
        item_id: "reply:1", seq: "3", rev: "3", kind: "assistant_message", status: "completed",
        payload: "done", meta: { reply_mode: "naive", suggestions: ["Ship it"] },
      }),
    ]);
    const ordered = orderedTimelineItems(state);
    expect(pendingUserMessages(ordered, AGENT)).toMatchObject([{ id: 1, content: "hello", browser_send_id: "b-1" }]);
    expect(latestSuggestions(ordered)).toEqual(["Ship it"]);
    expect(tailSeq(ordered)).toBe("3");
    expect(hasWaitingInput(ordered)).toBe(true);
    expect(hasWaitingInput(ordered.filter(({ item: row }) => row.status !== "pending"))).toBe(false);
    expect(toBackendTimelineItem(ordered[1], AGENT)).toMatchObject({
      kind: "system_note",
      note_type: "peer_message",
      note_harness: "claude_code",
      input_sender_label: "Worker",
      input_sender_alias: "7",
    });
  });
});
