import { describe, expect, it } from "vitest";

import type { PendingChatMessage } from "../contracts/types";
import { withoutTimelineDuplicates } from "./use-pending-messages";

function pending(over: Partial<PendingChatMessage> & { id: number }): PendingChatMessage {
  return {
    source: "user",
    sender: "user",
    content: "hello",
    images: null,
    ...over,
  };
}

// meiva:note
// An external-harness chat stays in the pending list until the provider
// confirms it, so the strip must not show a message the timeline already renders.
describe("withoutTimelineDuplicates", () => {
  it("drops a pending inbound already rendered in the timeline", () => {
    const out = withoutTimelineDuplicates(
      [pending({ id: 206838, content: "captured by the takeover" }), pending({ id: 206900, content: "still queued" })],
      [{ inbound_id: 206838 }],
    );
    expect(out.map((p) => p.id)).toEqual([206900]);
  });

  it("keeps everything when no timeline item carries an inbound id", () => {
    const out = withoutTimelineDuplicates([pending({ id: 7 })], [{ inbound_id: null }, { inbound_id: null }]);
    expect(out.map((p) => p.id)).toEqual([7]);
  });

  it("handles empty inputs on either side", () => {
    expect(withoutTimelineDuplicates([], [{ inbound_id: 7 }])).toEqual([]);
    expect(withoutTimelineDuplicates([pending({ id: 7 })], []).map((p) => p.id)).toEqual([7]);
  });

  it("preserves the oldest-first order of the remaining queue", () => {
    const out = withoutTimelineDuplicates(
      [pending({ id: 1 }), pending({ id: 2 }), pending({ id: 3 })],
      [{ inbound_id: 2 }],
    );
    expect(out.map((p) => p.id)).toEqual([1, 3]);
  });

  it("keeps pending messages when the matching timeline item is still pending", () => {
    const out = withoutTimelineDuplicates(
      [pending({ id: 10, content: "waiting for LLM" }), pending({ id: 11, content: "already in context" })],
      [
        { inbound_id: 10, status: "pending" },
        { inbound_id: 11, status: "completed" },
      ],
    );
    expect(out.map((p) => p.id)).toEqual([10]);
  });
});
