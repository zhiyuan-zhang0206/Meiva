import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { describe, expect, it } from "vitest";

import type { RuntimeTimelinePage, SystemEvent, TimelineDraftEvent, TimelineDraftKind, TimelineSignal } from "../../contracts/types";
import { apiWrapper, gatewayRig, realNetwork, startGateway } from "../../transport/tests/api/api-provider";
import { WallClockProvider } from "../../transport/transport-context";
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
      return createElement(WallClockProvider, {
        wallNow: () => 1_000,
        children: createElement(Api, null, createElement(AgentEventStreamContext.Provider, { value: stream }, children)),
      });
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

function draft(
  seq: string,
  text: string,
  overrides: Partial<Pick<TimelineDraftEvent, "block_id" | "kind" | "op">> = {},
): TimelineDraftEvent {
  return {
    role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "context",
    turn_id: "turn", block_id: "block", kind: "reply" satisfies TimelineDraftKind,
    delta_seq: seq, op: "append", text, ...overrides,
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

  it("renders reasoning, code (with streamingCode), and exec output drafts and fences them cleanly", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page(), "tail");

    store.draft(draft("1", "", { block_id: "b-reason", kind: "reasoning" }), 1_000);
    expect(store.items()).toEqual([]);
    store.draft(draft("2", "Thinking step", { block_id: "b-reason", kind: "reasoning" }), 1_500);
    expect(store.items()).toHaveLength(1);
    expect(store.items()[0]).toMatchObject({
      kind: "agent_reasoning",
      payload: "Thinking step",
      partial: true,
      reasoningStartedAt: 1_000,
    });
    expect(store.streamingCode).toBe(false);

    store.draft(draft("1", "", { block_id: "b-code", kind: "tool_call" }), 2_000);
    store.draft(draft("2", "print(1)", { block_id: "b-code", kind: "tool_call" }), 2_200);
    expect(store.streamingCode).toBe(true);
    expect(store.items().at(-1)).toMatchObject({
      kind: "agent_code",
      payload: "print(1)",
      partial: true,
      codeStartedAt: 2_000,
    });

    store.draft(draft("1", "", { block_id: "b-exec", kind: "tool_result" }), 3_000);
    expect(store.streamingCode).toBe(false);
    expect(store.items().at(-1)).toMatchObject({
      kind: "code_output",
      payload: "",
      partial: true,
      execPending: true,
      execStartedAt: 3_000,
    });
    store.draft(draft("2", "1\n", { block_id: "b-exec", kind: "tool_result" }), 3_500);
    expect(store.items().at(-1)?.payload).toBe("1\n");

    store.applyFence(page({ fence: ["b-reason", "b-code", "b-exec"] }));
    expect(store.items()).toEqual([]);
    expect(store.streamingCode).toBe(false);
  });

  it("keeps null-block reasoning and reply drafts independent and clears both on fence", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page(), "tail");
    store.draft(draft("1", "Thought", { block_id: null, kind: "reasoning" }), 100);
    store.draft(draft("1", "Answer", { block_id: null, kind: "reply" }), 200);
    expect(store.items().map((it) => [it.kind, it.payload])).toEqual([
      ["agent_reasoning", "Thought"],
      ["agent_chat", "Answer"],
    ]);
    store.applyFence(page({ fence: ["confirmed-block"] }));
    expect(store.items()).toEqual([]);
  });

  it("tracks liveCompact lifecycle and preserves pre-compact rows in compactBuffer across same-epoch compaction", () => {
    const store = new RuntimeTimelineStore(42);
    const promptEvent = {
      schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "ctx-1",
      kind: "prompt", source_key: "key-prompt", turn_id: null, block_id: null,
      provenance: "native", body_state: "available", body: { type: "text", text: "System prompt" },
    } as const;
    const replyEvent = {
      schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "ctx-1",
      kind: "reply", source_key: "key-reply-1", turn_id: "turn", block_id: "block",
      provenance: "native", body_state: "available", body: { type: "text", text: "Before compact" },
    } as const;
    store.acceptPage(page({
      head_seq: "2", scanned_through: "2", active_context_id: "ctx-1",
      items: [promptEvent, replyEvent],
    }), "tail");
    expect(store.items().map((it) => [it.kind, it.payload])).toEqual([
      ["system_prompt", "System prompt"],
      ["agent_chat", "Before compact"],
    ]);

    store.applyCompactEvent({
      role: "compact_started", agent_id: 42, compact_id: "cmp-1",
      started_at: "2026-12-01T00:00:00Z", mode: "request",
    });
    expect(store.liveCompact).toEqual({
      compactId: "cmp-1", startedAt: "2026-12-01T00:00:00Z", mode: "request",
      status: null, finishedAt: null,
    });
    store.applyCompactEvent({
      role: "compact_finished", agent_id: 42, compact_id: "cmp-1",
      status: "success", finished_at: "2026-12-01T00:00:05Z",
    });
    expect(store.liveCompact?.status).toBe("success");

    const summaryEvent = {
      schema_version: 2, agent_id: 42, seq: "3", epoch: 0, context_id: "ctx-2",
      kind: "compact", source_key: "key-compact", turn_id: null, block_id: null,
      provenance: "native", body_state: "available", body: { type: "text", text: "Summary text" },
    } as const;
    store.acceptPage(page({
      head_seq: "3", scanned_through: "3", active_context_id: "ctx-2",
      items: [promptEvent, summaryEvent],
      rendered: {
        "3": {
          item_id: "key-compact", kind: "inbound_compact_summary", payload: "Summary text",
          compact_id: "cmp-1", show_timestamp: true, user_facing: true,
        },
      },
    }), "tail");

    expect(store.liveCompact).toBeNull();
    expect(store.compactBuffer?.rows.map((row) => [row.rank, row.item.item_id, row.item.payload])).toEqual([
      [1, "key-reply-1", "Before compact"],
    ]);
    expect(store.items().map((it) => it.item_id)).toEqual(["key-prompt", "key-compact"]);
  });

  it("renders text, attachment, and history_gap events natively from RuntimeEventV2 without rendered overlays", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page({
      head_seq: "3", scanned_through: "3",
      items: [
        {
          schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "context",
          kind: "reply", source_key: "key-text", turn_id: "turn", block_id: "b1",
          provenance: "native", body_state: "available",
          body: { type: "text", text: "Direct V2 reply", created_at: "2026-12-01T00:00:00Z" },
        },
        {
          schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "context",
          kind: "attachment", source_key: "key-att", turn_id: "turn", block_id: "b2",
          provenance: "native", body_state: "available",
          body: { type: "attachment", url: "/img.png", mime: "image/png", caption: "Screen", width: 640, height: 480 },
        },
        {
          schema_version: 2, agent_id: 42, seq: "3", epoch: 0, context_id: "context",
          kind: "history_gap", source_key: "key-gap", turn_id: null, block_id: null,
          provenance: "host", body_state: "available",
          body: { type: "history_gap", reason: "expired" },
        },
      ],
    }), "tail");

    expect(store.items()).toMatchObject([
      { item_id: "key-text", kind: "agent_chat", payload: "Direct V2 reply", user_facing: true, created_at: "2026-12-01T00:00:00Z" },
      { item_id: "key-att", kind: "attach", payload: "Screen", images: ["/img.png"], image_dimensions: [{ width: 640, height: 480 }] },
      { item_id: "key-gap", kind: "system_marker", payload: "status:Content is no longer available." },
    ]);
  });
});

it("exposes streamingCode, liveCompact, and compactBuffer reactively from useRuntimeTimeline", async () => {
  const ctx1: RuntimeTimelinePage = {
    route: "v2", head_seq: "1", scanned_through: "1", retention_floor: "0",
    active_context_id: "ctx-1", active_epoch: 0, active_turn_id: "turn-1",
    phase: "active_foreground", fence: [], fence_after_seq: null, older_before_seq: null,
    reset_window: false, quote_eligible: [], rendered: {},
    items: [{
      schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "ctx-1",
      kind: "reply", source_key: "key-1", turn_id: "turn-0", block_id: null,
      provenance: "native", body_state: "available", body: { type: "text", text: "Prior reply" },
    }],
  };
  const ctx2: RuntimeTimelinePage = {
    ...ctx1, head_seq: "2", scanned_through: "2", active_context_id: "ctx-2", active_turn_id: null,
    phase: "idle",
    items: [{
      schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "ctx-2",
      kind: "compact", source_key: "key-2", turn_id: null, block_id: null,
      provenance: "native", body_state: "available", body: { type: "text", text: "Compacted" },
    }],
    rendered: {
      "2": {
        item_id: "key-2", kind: "inbound_compact_summary", payload: "Compacted",
        compact_id: "cmp-hook", show_timestamp: true, user_facing: true,
      },
    },
  };
  let current = ctx1;
  const gateway = await startGateway(realNetwork.createServer, () => ({ kind: "json" as const, body: current }));
  try {
    let emitTimeline: (signal: TimelineSignal) => void = () => undefined;
    let emitBusiness: (event: SystemEvent) => void = () => undefined;
    const stream: EventStreamContextValue = {
      subscribe: (business, _connection, _batch, timeline) => {
        if (timeline) emitTimeline = timeline;
        else emitBusiness = business;
        return () => undefined;
      },
    };
    const Api = apiWrapper(gatewayRig(gateway).api);
    function wrapper({ children }: { children: ReactNode }) {
      return createElement(WallClockProvider, {
        wallNow: () => 5_000,
        children: createElement(Api, null, createElement(AgentEventStreamContext.Provider, { value: stream }, children)),
      });
    }
    const { result, unmount } = renderHook(() => useRuntimeTimeline(42), { wrapper });
    try {
      await waitFor(() => expect(result.current.sourceReady).toBe(true));
      act(() => {
        emitTimeline({
          role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "ctx-1",
          turn_id: "turn-1", block_id: "b-code", kind: "tool_call",
          delta_seq: "1", op: "append", text: "print(42)",
        });
      });
      expect(result.current.streamingCode).toBe(true);
      expect(result.current.items.at(-1)).toMatchObject({ kind: "agent_code", payload: "print(42)", codeStartedAt: 5_000 });

      act(() => {
        emitBusiness({
          role: "compact_started", agent_id: 42, compact_id: "cmp-hook",
          started_at: "2026-12-01T00:00:00Z", mode: "auto",
        });
      });
      expect(result.current.liveCompact?.compactId).toBe("cmp-hook");

      current = ctx2;
      act(() => {
        emitBusiness({ role: "compact_done", agent_id: 42 });
      });
      await waitFor(() => expect(result.current.compactBuffer?.rows).toHaveLength(1));
      expect(result.current.liveCompact).toBeNull();
      expect(result.current.streamingCode).toBe(false);
      expect(result.current.compactBuffer?.rows[0]?.item.payload).toBe("Prior reply");
    } finally {
      unmount();
    }
  } finally {
    await gateway.close();
  }
});
