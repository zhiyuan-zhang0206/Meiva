import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { describe, expect, it } from "vitest";

import type { RuntimeTimelinePage, TimelineDraftEvent } from "../../contracts/types";
import { apiWrapper, gatewayRig, realNetwork, startGateway } from "../../transport/tests/api/api-provider";
import { AgentEventStreamContext, type EventStreamContextValue } from "../../transport/useEventStream";
import { RuntimeTimelineStore } from "../runtime-timeline-store";
import { useRuntimeTimeline } from "../use-runtime-timeline";

it.each([true, false])("rehydrates all windows when the older source is available=%s", async (olderOnline) => {
  const base: RuntimeTimelinePage = {
    route: "v2", head_seq: "260", scanned_through: "260", retention_floor: "0",
    active_context_id: "context", active_epoch: 0, active_turn_id: null,
    phase: "idle", fence: [], fence_after_seq: null, older_before_seq: "133",
    reset_window: false, quote_eligible: [], rendered: {}, items: [],
  };
  function item(seq: string): RuntimeTimelinePage["items"][number] {
    return {
      schema_version: 2, agent_id: 42, seq, epoch: 0, context_id: "context",
      kind: "reply", source_key: `key-${seq}`, turn_id: null, block_id: null,
      provenance: "provider", body_state: "offline",
    };
  }
  const gateway = await startGateway(realNetwork.createServer, ({ path }) => {
    const params = new URL(path, "http://localhost").searchParams;
    const json = (body: RuntimeTimelinePage) => ({ kind: "json" as const, body });
    if (!params.size) return json({ ...base, items: [item("260")] });
    if (params.get("before_seq") === "133") {
      return json({ ...base, older_before_seq: "5", items: [item("6")] });
    }
    if (params.has("through_seq")) {
      const older = params.get("after_seq") === "5";
      const seq = older ? "6" : "260";
      const scanned_through = older ? "133" : "260";
      if (older && !olderOnline) return json({ ...base, scanned_through, items: [item(seq)] });
      return json({
        ...base, scanned_through,
        items: [{ ...item(seq), body_state: "available" }],
        rendered: { [seq]: { item_id: "rendered", kind: "agent_chat", payload: `restored-${seq}`,
          show_timestamp: false, user_facing: true } },
      });
    }
    return json(base);
  });
  try {
    let reopen: () => void = () => { throw new Error("Timeline stream was not subscribed"); };
    const stream: EventStreamContextValue = {
      subscribe: (_business, connection, _batch, timeline) => {
        if (timeline) reopen = () => connection({ type: "open" });
        return () => undefined;
      },
    };
    const Api = apiWrapper(gatewayRig(gateway).api);
    function wrapper({ children }: { children: ReactNode }) {
      return createElement(Api, null, createElement(AgentEventStreamContext.Provider, { value: stream }, children));
    }
    const { result, unmount } = renderHook(() => useRuntimeTimeline(42), { wrapper });
    try {
      await waitFor(() => expect(result.current.items).toHaveLength(1));
      act(() => result.current.loadOlder("reader"));
      await waitFor(() => expect(result.current.items).toHaveLength(2));
      act(reopen);
      await waitFor(() => expect(result.current.items[1]?.payload).toBe("restored-260"));
      expect(result.current.items.map(item => [item.item_id, item.payload])).toEqual([
        ["key-6", olderOnline ? "restored-6" : "status:Content is temporarily unavailable."],
        ["key-260", "restored-260"],
      ]);
      const path = "/api/agents/42/timeline/v2";
      expect(gateway.requests.map(request => request.path)).toEqual([
        path, `${path}?before_seq=133`, `${path}?after_seq=260`,
        `${path}?after_seq=5&through_seq=260`, `${path}?after_seq=259&through_seq=260`,
      ]);
    } finally {
      unmount();
    }
  } finally {
    await gateway.close();
  }
});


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
