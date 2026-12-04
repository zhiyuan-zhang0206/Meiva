import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { withoutTimelineDuplicates } from "../../../agents/use-pending-messages";
import type { PendingInbound, RuntimeTimelinePage, SystemEvent, TimelineDraftEvent, TimelineDraftKind, TimelineSignal } from "../../../contracts/types";
import { apiWrapper, gatewayRig, realNetwork, startGateway } from "../../../transport/tests/api/api-provider";
import { WallClockProvider } from "../../../transport/transport-context";
import { AgentEventStreamContext, type EventStreamContextValue } from "../../../transport/useEventStream";
import { RuntimeTimelineStore } from "../../runtime-timeline-store";
import { useRuntimeTimeline } from "../../use-runtime-timeline";

const _TS = "2026-12-01T00:00:00.000Z";

it.each([true, false])("rehydrates all windows when the older source is available=%s", async (olderOnline) => {
  const base: RuntimeTimelinePage = {
    route: "v2", server_now: _TS, head_seq: "260", scanned_through: "260", retention_floor: "0",
    active_context_id: "context", active_epoch: 0, active_turn_id: null, active_turn_started_at: null,
    fence: [], fence_after_seq: null, older_before_seq: "133",
    reset_window: false, quote_eligible: [], delivery_mode: "prefix", items: [],
  };
  function item(seq: string): RuntimeTimelinePage["items"][number] {
    return {
      schema_version: 2, agent_id: 42, seq, epoch: 0, context_id: "context",
      kind: "reply", source_key: `key-${seq}`, turn_id: null, block_id: null,
      provenance: "provider", started_at: _TS, ended_at: _TS, body_state: "offline",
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
        items: [{
          ...item(seq),
          body_state: "available",
          body: { type: "reply", text: `restored-${seq}`, user_facing: true },
        }],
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
    route: "v2", server_now: _TS, head_seq: "9007199254740993", scanned_through: "9007199254740993",
    retention_floor: "0", active_context_id: "context", active_epoch: 0, active_turn_id: "turn",
    active_turn_started_at: _TS, fence: [], fence_after_seq: null, older_before_seq: "9",
    reset_window: false, quote_eligible: [], delivery_mode: "prefix", items: [], ...overrides,
  };
}

function draft(
  seq: string,
  text: string,
  overrides: Partial<
    Pick<
      TimelineDraftEvent,
      "block_id" | "kind" | "op" | "done" | "source" | "inbound_id" | "is_error" | "started_at" | "ended_at"
    >
  > = {},
): TimelineDraftEvent {
  return {
    role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "context",
    turn_id: "turn", block_id: "block", kind: "reply" satisfies TimelineDraftKind,
    delta_seq: seq, op: "append", text,
    started_at: _TS,
    ended_at: overrides.done === true ? _TS : null,
    ...overrides,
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
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "offline",
    } as const;
    store.acceptPage(page({ items: [event] }), "tail");
    expect(store.items()[0]?.item_id).toBe("stable");
    expect(store.items()[0]?.payload).toContain("temporarily unavailable");
    store.acceptPage(page({
      scanned_through: event.seq,
      items: [{
        ...event,
        body_state: "available",
        body: { type: "reply", text: "hydrated", user_facing: true },
      }],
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

  it("tracks liveCompact lifecycle, preserves pre-compact rows in compactBuffer, and prunes them when older pages arrive", () => {
    const store = new RuntimeTimelineStore(42);
    const promptEvent = {
      schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "ctx-1",
      kind: "prompt", source_key: "key-prompt", turn_id: null, block_id: null,
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
      body: { type: "text", text: "System prompt", show_timestamp: false },
    } as const;
    const replyEvent = {
      schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "ctx-1",
      kind: "reply", source_key: "key-reply-1", turn_id: "turn", block_id: "block",
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
      body: { type: "reply", text: "Before compact", user_facing: true },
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
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
      body: { type: "compact", text: "Summary text", compact_id: "cmp-1", compact_kind: "summary" },
    } as const;
    store.acceptPage(page({
      head_seq: "3", scanned_through: "3", active_context_id: "ctx-2", older_before_seq: "3",
      items: [promptEvent, summaryEvent],
    }), "tail");

    expect(store.liveCompact).toBeNull();
    expect(store.compactBuffer?.rows.map((row) => [row.rank, row.item.item_id, row.item.payload])).toEqual([
      [1, "key-reply-1", "Before compact"],
    ]);
    expect(store.items().map((it) => it.item_id)).toEqual(["key-prompt", "key-compact"]);

    expect(store.acceptPage(page({
      head_seq: "3", scanned_through: "2", active_context_id: "ctx-2", older_before_seq: null,
      items: [replyEvent],
    }), "older")).toBe(true);
    expect(store.compactBuffer).toBeNull();
    expect(store.items().map((it) => it.item_id)).toEqual(["key-prompt", "key-reply-1", "key-compact"]);
  });

  it("projects all five typed V2 body metadata groups losslessly without rendered overlays", () => {
    const store = new RuntimeTimelineStore(42);
    const quote = {
      source_agent_id: 42, source_item_id: "key-reply", author: "Agent",
      created_at: "2026-12-01T00:00:00Z", text: "quoted snippet", source_seq: "2",
    };
    const upload = {
      name: "report.pdf", size: 2048, content_type: "application/pdf", url: "/api/agents/42/uploads/b/0",
    };
    store.acceptPage(page({
      head_seq: "9", scanned_through: "9", quote_eligible: ["1", "2"],
      items: [
        {
          schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "context",
          kind: "input", source_key: "key-input", turn_id: "turn", block_id: null,
          provenance: "inbound", started_at: _TS, ended_at: _TS, body_state: "available",
          body: {
            type: "input", text: "Look at these", created_at: "2026-12-01T00:00:00Z",
            source: "user", inbound_id: 77, quote,
            images: ["/img/a.png"], image_dimensions: [{ width: 320, height: 240 }], files: [upload],
          },
        },
        {
          schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "context",
          kind: "reply", source_key: "key-reply", turn_id: "turn", block_id: "b1",
          provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
          body: {
            type: "reply", text: "Internal narration", created_at: "2026-12-01T00:00:01Z",
            user_facing: false, publication_key: "assistant:m1:0.0", model_call_ms: 410, activity_pending: true,
          },
        },
        {
          schema_version: 2, agent_id: 42, seq: "3", epoch: 0, context_id: "context",
          kind: "reasoning", source_key: "key-reason", turn_id: "turn", block_id: "b2",
          provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
          body: {
            type: "reasoning", text: "Deep thought", reasoning_ms: 820, reasoning_tokens: 256, model_call_ms: 410,
          },
        },
        {
          schema_version: 2, agent_id: 42, seq: "4", epoch: 0, context_id: "context",
          kind: "tool_call", source_key: "key-tool", turn_id: "turn", block_id: "b3",
          provenance: "provider", started_at: _TS, ended_at: _TS, body_state: "available",
          body: {
            type: "tool_call", text: "ls -la", source: "Bash", code_elapsed_ms: 90,
            model_call_ms: 410, activity_pending: true, sdk_calls: [{ method: "Bash", count: 1 }],
          },
        },
        {
          schema_version: 2, agent_id: 42, seq: "5", epoch: 0, context_id: "context",
          kind: "tool_result", source_key: "key-res", turn_id: "turn", block_id: "b4",
          provenance: "provider", started_at: _TS, ended_at: _TS, body_state: "available",
          body: { type: "tool_result", text: "README.md\n", exec_ms: 55 },
        },
        {
          schema_version: 2, agent_id: 42, seq: "6", epoch: 0, context_id: "context",
          kind: "attachment", source_key: "key-att", turn_id: "turn", block_id: "b5",
          provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
          body: {
            type: "attachment", text: "Two screenshots",
            images: ["data:image/png;base64,a", "data:image/png;base64,b"],
            image_dimensions: [{ width: 640, height: 480 }, null],
            image_captions: ["[1] first.png", "[2] second.png"],
          },
        },
        {
          schema_version: 2, agent_id: 42, seq: "7", epoch: 0, context_id: "context",
          kind: "compact", source_key: "key-cmp", turn_id: null, block_id: null,
          provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
          body: { type: "compact", text: "Compact req", compact_id: "cmp-9", compact_kind: "request" },
        },
        {
          schema_version: 2, agent_id: 42, seq: "8", epoch: 0, context_id: "context",
          kind: "standing_note", source_key: "key-note", turn_id: null, block_id: null,
          provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
          body: { type: "text", text: "Agent #42", source: "agent_id", show_timestamp: false },
        },
        {
          schema_version: 2, agent_id: 42, seq: "9", epoch: 0, context_id: "context",
          kind: "history_gap", source_key: "key-gap", turn_id: null, block_id: null,
          provenance: "host", started_at: _TS, ended_at: _TS, body_state: "available",
          body: { type: "history_gap", reason: "expired" },
        },
      ],
    }), "tail");

    expect(store.items()).toMatchObject([
      {
        item_id: "key-input", kind: "inbound_chat", payload: "Look at these",
        source: "user", inbound_id: 77, quote, images: ["/img/a.png"],
        image_dimensions: [{ width: 320, height: 240 }], files: [upload], runtimeQuoteEligible: true,
      },
      {
        item_id: "key-reply", kind: "agent_chat", payload: "Internal narration",
        user_facing: false, publication_key: "assistant:m1:0.0", model_call_ms: 410, activity_pending: true,
      },
      {
        item_id: "key-reason", kind: "agent_reasoning", payload: "Deep thought",
        reasoning_ms: 820, reasoning_tokens: 256, model_call_ms: 410,
      },
      {
        item_id: "key-tool", kind: "agent_code", payload: "ls -la", source: "Bash",
        code_elapsed_ms: 90, model_call_ms: 410, activity_pending: true, sdk_calls: [{ method: "Bash", count: 1 }],
      },
      { item_id: "key-res", kind: "code_output", payload: "README.md\n", exec_ms: 55 },
      {
        item_id: "key-att", kind: "attach", payload: "Two screenshots",
        images: ["data:image/png;base64,a", "data:image/png;base64,b"],
        image_dimensions: [{ width: 640, height: 480 }, null],
        image_captions: ["[1] first.png", "[2] second.png"],
      },
      { item_id: "key-cmp", kind: "inbound_compact_request", payload: "Compact req", compact_id: "cmp-9" },
      { item_id: "key-note", kind: "system_marker", payload: "Agent #42", source: "agent_id", show_timestamp: false },
      { item_id: "key-gap", kind: "system_marker", payload: "status:Content is no longer available." },
    ]);
  });

  it("renders input drafts with inbound_id dedup, 40-step interleaved tool execution, and clean post-turn retirement", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page(), "tail", 1_000);

    store.draft(
      draft("1", "Run the full audit", {
        block_id: "live_input_501",
        kind: "input",
        op: "replace",
        done: true,
        source: "user",
        inbound_id: 501,
      }),
      1_050,
    );
    const pending: PendingInbound[] = [
      { id: 501, source: "user", sender: "user", content: "Run the full audit", images: null, created_at: "2026-12-03T00:00:00Z" },
      { id: 502, source: "user", sender: "user", content: "Still queued", images: null, created_at: "2026-12-03T00:00:01Z" },
    ];
    expect(withoutTimelineDuplicates(pending, store.items()).map((p) => p.id)).toEqual([502]);

    for (let step = 1; step <= 40; step += 1) {
      const t0 = 2_000 + step * 100;
      store.draft(draft("1", `Thought ${step}`, { block_id: `live_${step}`, kind: "reasoning" }), t0);
      store.draft(draft("2", "", { block_id: `live_${step}`, kind: "reasoning", done: true }), t0 + 10);
      store.draft(
        draft("1", `cmd-${step}`, {
          block_id: `tool-${step}`,
          kind: "tool_call",
          op: "replace",
          done: true,
          source: "run_command",
        }),
        t0 + 20,
      );
      store.draft(
        draft("1", "", { block_id: `tool-${step}`, kind: "tool_result", op: "append", done: false }),
        t0 + 25,
      );
      expect(store.items().at(-1)).toMatchObject({ kind: "code_output", execPending: true });
      store.draft(
        draft("2", `out-${step}`, {
          block_id: `tool-${step}`,
          kind: "tool_result",
          op: "replace",
          done: true,
          is_error: false,
        }),
        t0 + 60,
      );
      const completedOut = store.items().at(-1);
      expect(completedOut?.kind).toBe("code_output");
      expect(completedOut?.execPending).toBeUndefined();
      expect(completedOut?.execElapsedMs).toBe(35);
    }

    store.draft(draft("1", "All 40 steps done", { block_id: "live_reply", kind: "reply", done: true }), 9_000);
    expect(store.items()).toHaveLength(122);
    expect(store.items()[0]).toMatchObject({ kind: "inbound_chat", inbound_id: 501, source: "user" });
    expect(store.items()[2]).toMatchObject({
      kind: "agent_code",
      payload: "cmd-1",
      source: "run_command",
      sdk_calls: [{ method: "run_command", count: 1 }],
    });
    expect(store.items().at(-1)).toMatchObject({ kind: "agent_chat", payload: "All 40 steps done" });

    store.applyCompactEvent({
      role: "compact_started",
      agent_id: 42,
      compact_id: "external:turn:1",
      started_at: "2026-12-03T00:01:00Z",
      mode: "auto",
    });
    expect(store.liveCompact?.compactId).toBe("external:turn:1");

    store.acceptPage(
      page({
        head_seq: "9007199254740994",
        scanned_through: "9007199254740994",
        active_turn_id: null,
        active_turn_started_at: null,
        items: [
          {
            schema_version: 2, agent_id: 42, seq: "9007199254740994", epoch: 0, context_id: "context",
            kind: "reply", source_key: "confirmed-final", turn_id: "turn", block_id: "b-final",
            provenance: "provider", started_at: _TS, ended_at: _TS, body_state: "available",
            body: { type: "reply", text: "All 40 steps done", user_facing: true },
          },
        ],
      }),
      "after",
      10_000,
    );
    expect(store.working).toBe(false);
    expect(store.liveCompact).toBeNull();
    expect(store.items().map((it) => [it.item_id, it.payload])).toEqual([
      ["confirmed-final", "All 40 steps done"],
    ]);
  });

  it("hydrates active_drafts on mid-turn reload and continues delta_seq streaming seamlessly", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(
      page({
        active_drafts: [
          {
            turn_id: "turn",
            block_id: "live_input_77",
            kind: "input",
            delta_seq: "1",
            text: "Reload test prompt",
            started_at: _TS,
            ended_at: _TS,
            done: true,
            source: "user",
            inbound_id: 77,
          },
          {
            turn_id: "turn",
            block_id: "live_1",
            kind: "reasoning",
            delta_seq: "2",
            text: "Halfway ",
            started_at: _TS,
            ended_at: null,
            done: false,
          },
        ],
      }),
      "tail",
      5_000,
    );
    expect(store.items().map((it) => [it.kind, it.payload, it.inbound_id])).toEqual([
      ["inbound_chat", "Reload test prompt", 77],
      ["agent_reasoning", "Halfway ", null],
    ]);

    store.draft(draft("3", "through", { block_id: "live_1", kind: "reasoning" }), 5_500);
    expect(store.items()[1]?.payload).toBe("Halfway through");
  });

  it("buffers partial visibility prefix chunks and promotes MEIVA_DISPLAY_TO_USER reply drafts to user_facing", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page({ delivery_mode: "prefix" }), "tail", 1_000);

    store.draft(draft("1", "MEIVA_DIS", { block_id: "live_reply", kind: "reply" }), 1_100);
    expect(store.items()).toEqual([]);

    store.draft(draft("2", "PLAY_TO_USER\n", { block_id: "live_reply", kind: "reply" }), 1_200);
    expect(store.items()).toEqual([]);

    store.draft(draft("3", "Hello", { block_id: "live_reply", kind: "reply" }), 1_300);
    expect(store.items()).toEqual([
      expect.objectContaining({
        kind: "agent_chat",
        payload: "Hello",
        user_facing: true,
        partial: true,
      }),
    ]);

    store.draft(draft("4", " world!", { block_id: "live_reply", kind: "reply", done: true }), 1_400);
    expect(store.items()).toEqual([
      expect.objectContaining({
        kind: "agent_chat",
        payload: "Hello world!",
        user_facing: true,
        partial: false,
      }),
    ]);

    store.acceptPage(
      page({
        head_seq: "9007199254740994",
        scanned_through: "9007199254740994",
        active_turn_id: null,
        active_turn_started_at: null,
        delivery_mode: "prefix",
        items: [
          {
            schema_version: 2, agent_id: 42, seq: "9007199254740994", epoch: 0, context_id: "context",
            kind: "reply", source_key: "confirmed-reply", turn_id: "turn", block_id: "b-final",
            provenance: "provider", started_at: _TS, ended_at: _TS, body_state: "available",
            body: { type: "reply", text: "Hello world!", user_facing: true },
          },
        ],
      }),
      "after",
      2_000,
    );
    expect(store.items()).toEqual([
      expect.objectContaining({
        item_id: "confirmed-reply",
        kind: "agent_chat",
        payload: "Hello world!",
        user_facing: true,
      }),
    ]);
  });

  it("strips MEIVA_HIDE_FROM_USER prefix on reply drafts while keeping user_facing=false", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page({ delivery_mode: "prefix" }), "tail", 1_000);

    store.draft(draft("1", "MEIVA_HIDE", { block_id: "live_hidden", kind: "reply" }), 1_100);
    expect(store.items()).toEqual([]);

    store.draft(draft("2", "_FROM_USER\nInternal note", { block_id: "live_hidden", kind: "reply" }), 1_200);
    expect(store.items()).toEqual([
      expect.objectContaining({
        kind: "agent_chat",
        payload: "Internal note",
        user_facing: false,
        partial: true,
      }),
    ]);
  });

  it("hydrates mid-turn active_drafts with MEIVA_DISPLAY_TO_USER stripped and user_facing=true", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(
      page({
        delivery_mode: "prefix",
        active_drafts: [
          {
            turn_id: "turn",
            block_id: "live_reply",
            kind: "reply",
            delta_seq: "2",
            text: "MEIVA_DISPLAY_TO_USER\nReloaded reply",
            started_at: _TS,
            ended_at: null,
            done: false,
          },
        ],
      }),
      "tail",
      5_000,
    );
    expect(store.items()).toEqual([
      expect.objectContaining({
        kind: "agent_chat",
        payload: "Reloaded reply",
        user_facing: true,
        partial: true,
      }),
    ]);
  });

  it.each([
    ["naive", true],
    ["sdk", false],
  ] as const)("respects %s delivery_mode for live reply drafts without stripping markers", (deliveryMode, expectedUserFacing) => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page({ delivery_mode: deliveryMode }), "tail", 1_000);

    store.draft(
      draft("1", "MEIVA_DISPLAY_TO_USER\nLiteral body", { block_id: "live_reply", kind: "reply" }),
      1_100,
    );
    expect(store.items()).toEqual([
      expect.objectContaining({
        kind: "agent_chat",
        payload: "MEIVA_DISPLAY_TO_USER\nLiteral body",
        user_facing: expectedUserFacing,
      }),
    ]);
  });

  it("evicts oldest completed tool/reasoning drafts past 512 blocks so steered inputs, replies, and PendingStrip dedup survive long turns", () => {
    const store = new RuntimeTimelineStore(42);
    store.acceptPage(page({ delivery_mode: "prefix" }), "tail", 1_000);

    store.draft(
      draft("1", "Start long eval", {
        block_id: "live_input_501",
        kind: "input",
        op: "replace",
        done: true,
        source: "user",
        inbound_id: 501,
      }),
      1_050,
    );

    for (let step = 1; step <= 200; step += 1) {
      const t0 = 2_000 + step * 100;
      store.draft(draft("1", `Thought ${step}`, { block_id: `live_${step}`, kind: "reasoning", done: true }), t0);
      store.draft(
        draft("1", `cmd-${step}`, {
          block_id: `tool-${step}`,
          kind: "tool_call",
          op: "replace",
          done: true,
          source: "run_command",
        }),
        t0 + 10,
      );
      store.draft(
        draft("1", `out-${step}`, {
          block_id: `tool-${step}`,
          kind: "tool_result",
          op: "replace",
          done: true,
        }),
        t0 + 20,
      );
    }

    store.draft(
      draft("1", "Status check?", {
        block_id: "live_input_531325",
        kind: "input",
        op: "replace",
        done: true,
        source: "user",
        inbound_id: 531325,
      }),
      30_000,
    );
    store.draft(
      draft("1", "MEIVA_DISPLAY_TO_USER\nProgress looks good.", {
        block_id: "live_reply_531325",
        kind: "reply",
        done: true,
      }),
      30_500,
    );

    const items = store.items();
    expect(items.length).toBeLessThanOrEqual(512);
    expect(items.filter((it) => it.kind === "inbound_chat").map((it) => it.inbound_id)).toEqual([
      501,
      531325,
    ]);
    expect(items.at(-1)).toMatchObject({
      kind: "agent_chat",
      payload: "Progress looks good.",
      user_facing: true,
      partial: false,
    });

    const pending: PendingInbound[] = [
      { id: 501, source: "user", sender: "user", content: "Start long eval", images: null, created_at: "2026-12-03T00:00:00Z" },
      { id: 531325, source: "user", sender: "user", content: "Status check?", images: null, created_at: "2026-12-03T01:00:00Z" },
      { id: 531326, source: "user", sender: "user", content: "Still queued", images: null, created_at: "2026-12-03T01:01:00Z" },
    ];
    expect(withoutTimelineDuplicates(pending, items).map((p) => p.id)).toEqual([531326]);

    store.clearDrafts();
    store.acceptPage(
      page({
        delivery_mode: "prefix",
        active_drafts: [
          {
            turn_id: "turn",
            block_id: "live_input_501",
            kind: "input",
            delta_seq: "1",
            text: "Start long eval",
            started_at: _TS,
            ended_at: _TS,
            done: true,
            source: "user",
            inbound_id: 501,
          },
          {
            turn_id: "turn",
            block_id: "live_input_531325",
            kind: "input",
            delta_seq: "1",
            text: "Status check?",
            started_at: _TS,
            ended_at: _TS,
            done: true,
            source: "user",
            inbound_id: 531325,
          },
          {
            turn_id: "turn",
            block_id: "live_reply_531325",
            kind: "reply",
            delta_seq: "1",
            text: "MEIVA_DISPLAY_TO_USER\nProgress looks good.",
            started_at: _TS,
            ended_at: _TS,
            done: true,
          },
        ],
      }),
      "after",
      31_000,
    );
    expect(withoutTimelineDuplicates(pending, store.items()).map((p) => p.id)).toEqual([531326]);
    expect(store.items().at(-1)).toMatchObject({
      kind: "agent_chat",
      payload: "Progress looks good.",
      user_facing: true,
    });
  });
});

it("exposes streamingCode, liveCompact, and compactBuffer reactively from useRuntimeTimeline", async () => {
  const ctx1: RuntimeTimelinePage = {
    route: "v2", server_now: _TS, head_seq: "1", scanned_through: "1", retention_floor: "0",
    active_context_id: "ctx-1", active_epoch: 0, active_turn_id: "turn-1",
    active_turn_started_at: _TS, fence: [], fence_after_seq: null, older_before_seq: null,
    reset_window: false, quote_eligible: [], delivery_mode: "prefix",
    items: [{
      schema_version: 2, agent_id: 42, seq: "1", epoch: 0, context_id: "ctx-1",
      kind: "reply", source_key: "key-1", turn_id: "turn-0", block_id: null,
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
      body: { type: "reply", text: "Prior reply", user_facing: true },
    }],
  };
  const ctx2: RuntimeTimelinePage = {
    ...ctx1, head_seq: "2", scanned_through: "2", active_context_id: "ctx-2", active_turn_id: null,
    active_turn_started_at: null,
    items: [{
      schema_version: 2, agent_id: 42, seq: "2", epoch: 0, context_id: "ctx-2",
      kind: "compact", source_key: "key-2", turn_id: null, block_id: null,
      provenance: "native", started_at: _TS, ended_at: _TS, body_state: "available",
      body: { type: "compact", text: "Compacted", compact_id: "cmp-hook", compact_kind: "summary" },
    }],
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
          started_at: _TS, ended_at: null,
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
