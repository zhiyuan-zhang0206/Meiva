import { describe, expect, it } from "vitest";

import type { RuntimeTimelinePage, TimelineDraftEvent } from "../../contracts/types";
import { RuntimeTimelineStore } from "../runtime-timeline-store";

function page(overrides: Partial<RuntimeTimelinePage> = {}): RuntimeTimelinePage {
  return {
    route: "v2", head_seq: "9007199254740993", scanned_through: "9007199254740993",
    retention_floor: "0", active_context_id: "context", active_epoch: 0, active_turn_id: "turn",
    phase: "active_foreground", fence: [], fence_after_seq: null, older_before_seq: "9",
    reset_window: false, quote_eligible: [], rendered: {}, items: [], ...overrides,
  };
}

function draft(seq: string, text: string): TimelineDraftEvent {
  return {
    role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "context",
    turn_id: "turn", block_id: "block", delta_seq: seq, op: "append", text,
  };
}

describe("RuntimeTimelineStore", () => {
  it("keeps a monotonic target and rejects another context or a reset page", () => {
    const store = new RuntimeTimelineStore(42);
    store.observeHead("9007199254740994");
    store.acceptPage(page(), "tail");
    store.observeHead("9007199254740992");
    expect(store.target).toBe("9007199254740994");
    expect(store.scan).toBe("9007199254740993");
    expect(store.acceptPage(page({ active_context_id: "other" }), "after")).toBe(false);
    expect(store.acceptPage(page({ reset_window: true }), "after")).toBe(false);
    store.acceptPage(page({ active_context_id: "other", active_turn_id: null }), "tail");
    expect(store.working).toBe(false);
  });

  it("clears a skipped delta, and fences late deltas even before the body is hydrated", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page(), "tail");
    store.draft(draft("1", "first"));
    store.draft(draft("1", "duplicate"));
    expect(store.items().map((item) => item.payload)).toEqual(["first"]);
    store.draft(draft("3", "missing middle"));
    store.draft(draft("4", "not a rebuild"));
    expect(store.items()).toEqual([]);
    store.clearDrafts();
    store.acceptPage(page({ fence: ["block"] }), "after");
    store.draft(draft("1", "late"));
    expect(store.items()).toEqual([]);
  });

  it("replaces an offline row in place without moving the live scan", () => {
    const store = new RuntimeTimelineStore(42);
    const event = {
      schema_version: 2, agent_id: 42, seq: "9007199254740992", epoch: 0, context_id: "context",
      kind: "reply", source_key: "stable", turn_id: "turn", block_id: "block",
      provenance: "native", body_state: "offline",
    } as const;
    store.acceptPage(page({ items: [event] }), "tail");
    expect(store.items()[0]?.item_id).toBe("stable");
    expect(store.items()[0]?.payload).toContain("temporarily unavailable");
    store.acceptPage(page({
      scanned_through: event.seq,
      items: [{ ...event, body_state: "available" }],
      rendered: { [event.seq]: { item_id: "obsolete", kind: "agent_chat", payload: "hydrated", show_timestamp: false, user_facing: true } },
    }), "hydrate");
    expect(store.items()[0]?.item_id).toBe("stable");
    expect(store.items()[0]?.payload).toBe("hydrated");
    expect(store.scan).toBe("9007199254740993");
  });
});
