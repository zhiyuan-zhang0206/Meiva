import { describe, expect, it } from "vitest";

import { readTimelinePageV4 } from "@/lib/transport/host/live-wire";

describe("Timeline v4 pages", () => {

  it("rejects duplicate item_id or invalid kind in a Timeline v4 page", () => {
    const dup = {
      seq: "1", rev: "1", item_id: "dup", kind: "user_message", status: "completed",
      show_timestamp: true, payload: "a", body_state: "available", meta: {},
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
