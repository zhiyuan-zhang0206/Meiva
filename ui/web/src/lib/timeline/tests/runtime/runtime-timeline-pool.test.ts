import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import type {
  ConnectionEvent,
  RuntimeTimelinePage,
  RuntimeTimelineResponse,
  SystemEvent,
  TimelineDraftEvent,
  TimelineSignal,
} from "../../../contracts/types";
import { ApiError, type Api } from "../../../transport/api";
import { ApiProvider, WallClockProvider } from "../../../transport/transport-context";
import { AgentEventStreamContext, type EventStreamContextValue } from "../../../transport/useEventStream";
import { RuntimeTimelinePool } from "../../runtime-timeline-pool";
import {
  RuntimeTimelinePoolProvider,
  runtimeTimelineRouteKey,
  useRuntimeTimeline,
  useRuntimeTimelineCapability,
  useRuntimeTimelinePoolStream,
  useRuntimeTimelinePrewarm,
} from "../../use-runtime-timeline";

const POOL_T0 = "2026-12-04T05:00:00.000Z";
const POOL_T0_MS = Date.parse(POOL_T0);

function makeV2Page(
  agentId: number,
  seq: string,
  text: string,
  overrides: Partial<RuntimeTimelinePage> = {},
): RuntimeTimelinePage {
  return {
    route: "v2",
    server_now: "2026-12-02T00:00:05.000Z",
    head_seq: seq,
    scanned_through: seq,
    retention_floor: "0",
    active_context_id: `ctx-${agentId}`,
    active_epoch: 0,
    active_turn_id: null,
    active_turn_started_at: null,
    fence: [],
    fence_after_seq: null,
    older_before_seq: null,
    reset_window: false,
    quote_eligible: [],
    delivery_mode: "prefix",
    items: [
      {
        schema_version: 2,
        agent_id: agentId,
        seq,
        epoch: 0,
        context_id: `ctx-${agentId}`,
        kind: "reply",
        source_key: `key-${agentId}-${seq}`,
        turn_id: null,
        block_id: null,
        provenance: "native",
        started_at: POOL_T0,
        ended_at: POOL_T0,
        body_state: "available",
        body: { type: "reply", text, user_facing: true },
      },
    ],
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

type SelectorArg = Parameters<Api["getRuntimeTimeline"]>[1];

function afterSeqOf(selector: SelectorArg): string | undefined {
  return selector && "after_seq" in selector ? selector.after_seq : undefined;
}

describe("RuntimeTimelinePool", () => {
  it("reuses pooled stores for 0ms zero-HTTP switches between hot visible agents", async () => {
    const requests: { agentId: number; selector: unknown }[] = [];
    const api = {
      getRuntimeTimeline: vi.fn(
        (agentId: number, selector?: unknown): Promise<RuntimeTimelineResponse> => {
          requests.push({ agentId, selector });
          return Promise.resolve(makeV2Page(agentId, "10", `Reply from ${agentId}`));
        },
      ),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const unselect1 = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));
    unselect1();

    const unselect2 = pool.select(2, { isVisible: true });
    await waitFor(() => expect(pool.getView(2).ready).toBe(true));
    unselect2();

    const beforeSwitchCount = requests.length;

    const back1 = pool.select(1, { isVisible: true });
    expect(pool.getView(1).ready).toBe(true);
    expect(pool.getView(1).items[0]?.payload).toBe("Reply from 1");
    back1();

    const back2 = pool.select(2, { isVisible: true });
    expect(pool.getView(2).ready).toBe(true);
    expect(pool.getView(2).items[0]?.payload).toBe("Reply from 2");
    back2();

    await Promise.resolve();
    expect(requests.length).toBe(beforeSwitchCount);
    pool.dispose();
  });

  it("updates background visible agents in real time via TimelineDraft and incremental after_seq TimelineHead", async () => {
    const requests: { agentId: number; selector: unknown }[] = [];
    const api = {
      getRuntimeTimeline: vi.fn(
        (agentId: number, selector?: SelectorArg): Promise<RuntimeTimelineResponse> => {
          requests.push({ agentId, selector });
          if (agentId === 2 && afterSeqOf(selector) === "10") {
            return Promise.resolve(
              makeV2Page(2, "11", "Background fresh reply", { active_turn_id: null }),
            );
          }
          return Promise.resolve(
            makeV2Page(agentId, "10", `Initial ${agentId}`, {
              active_turn_id: agentId === 2 ? "turn-bg" : null,
            }),
          );
        },
      ),
    };

    const pool = new RuntimeTimelinePool(api, () => 2_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const unselect2 = pool.select(2, { isVisible: true });
    await waitFor(() => expect(pool.getView(2).ready).toBe(true));
    unselect2();

    const unselect1 = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));

    const draft: TimelineDraftEvent = {
      role: "timeline_draft",
      agent_id: 2,
      epoch: 0,
      context_id: "ctx-2",
      turn_id: "turn-bg",
      block_id: "blk-1",
      kind: "reply",
      delta_seq: "1",
      op: "append",
      text: "Streaming in background...",
      started_at: POOL_T0,
      ended_at: null,
    };
    pool.handleTimelineSignal(draft);
    expect(pool.getView(2).items.map((item) => item.payload)).toEqual([
      "Initial 2",
      "Streaming in background...",
    ]);

    requests.length = 0;
    pool.handleTimelineSignal({
      role: "timeline_head",
      agent_id: 2,
      head_seq: "11",
      freshness: "fresh",
    });

    await waitFor(() =>
      expect(pool.getView(2).items.map((item) => item.payload)).toEqual([
        "Initial 2",
        "Background fresh reply",
      ]),
    );
    expect(requests).toEqual([{ agentId: 2, selector: { after_seq: "10" } }]);

    requests.length = 0;
    unselect1();
    const back2 = pool.select(2, { isVisible: true });
    expect(pool.getView(2).ready).toBe(true);
    expect(pool.getView(2).items.map((item) => item.payload)).toEqual([
      "Initial 2",
      "Background fresh reply",
    ]);
    await Promise.resolve();
    expect(requests).toEqual([]);
    back2();
    pool.dispose();
  });

  it("gives foreground agent priority over background incremental sync", async () => {
    const fgGate = deferred<RuntimeTimelineResponse>();
    const started: string[] = [];
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        const afterSeq = afterSeqOf(selector);
        started.push(`${agentId}:${afterSeq ?? "tail"}`);
        if (agentId === 1 && selector === undefined) return fgGate.promise;
        return Promise.resolve(makeV2Page(agentId, afterSeq === "10" ? "11" : "10", `Text ${agentId}`));
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const un2 = pool.select(2, { isVisible: true });
    await waitFor(() => expect(pool.getView(2).ready).toBe(true));
    un2();
    started.length = 0;

    const un1 = pool.select(1, { isVisible: true });
    expect(started).toEqual(["1:tail"]);

    pool.handleTimelineSignal({ role: "timeline_head", agent_id: 2, head_seq: "11", freshness: "fresh" });
    await Promise.resolve();
    expect(started).toEqual(["1:tail"]);

    fgGate.resolve(makeV2Page(1, "10", "FG ready"));
    await waitFor(() => expect(started).toEqual(["1:tail", "2:10"]));
    un1();
    pool.dispose();
  });

  it("rehydrates active and visible pooled entries on SSE reconnect and reconciles hidden agents on visit", async () => {
    const requests: { agentId: number; selector: unknown }[] = [];
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        requests.push({ agentId, selector });
        return Promise.resolve(makeV2Page(agentId, "10", `Reply ${agentId}`));
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const un2 = pool.select(2, { isVisible: true });
    await waitFor(() => expect(pool.getView(2).ready).toBe(true));
    un2();
    const un99 = pool.select(99, { isVisible: false });
    await waitFor(() => expect(pool.getView(99).ready).toBe(true));
    un99();
    const un1 = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));

    requests.length = 0;
    pool.handleConnectionEvent({ type: "reconnecting" });
    pool.handleConnectionEvent({ type: "open" });

    await waitFor(() =>
      expect(requests).toEqual([
        { agentId: 1, selector: { after_seq: "10" } },
        { agentId: 2, selector: { after_seq: "10" } },
      ]),
    );
    expect(requests.some((r) => r.agentId === 99)).toBe(false);

    requests.length = 0;
    un1();
    const revisit99 = pool.select(99, { isVisible: false });
    await waitFor(() => expect(requests).toEqual([{ agentId: 99, selector: { after_seq: "10" } }]));
    revisit99();
    pool.dispose();
  });

  it("enforces bounded LRU eviction, evicting hidden entries before visible ones and never evicting activeId", () => {
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number) =>
        Promise.resolve(makeV2Page(agentId, "1", `Body ${agentId}`)),
      ),
    };
    const pool = new RuntimeTimelinePool(api, () => 1_000, { maxRetainedStores: 3 });
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:03Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 3, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);

    pool.select(1, { isVisible: true })();
    pool.select(99, { isVisible: false })();
    pool.select(2, { isVisible: true })();
    expect(pool.size).toBe(3);

    const active3 = pool.select(3, { isVisible: true });
    expect(pool.size).toBe(3);
    expect(pool.peekStore(99)).toBeNull();
    expect(pool.peekStore(1)).not.toBeNull();
    expect(pool.peekStore(2)).not.toBeNull();
    expect(pool.peekStore(3)).not.toBeNull();

    active3();
    const active1 = pool.select(1, { isVisible: true });
    active1();
    const active4 = pool.select(4, { isVisible: true });
    expect(pool.size).toBe(3);
    expect(pool.peekStore(2)).toBeNull();
    expect(pool.peekStore(4)).not.toBeNull();
    active4();
    pool.dispose();
  });

  it("idle prewarms visible agents by last_active_at DESC with concurrency 2, caches legacy/404 without retry, and pauses when hidden", async () => {
    let inFlight = 0;
    let maxInFlight = 0;
    const requestedOrder: number[] = [];
    const gates = new Map<number, ReturnType<typeof deferred<RuntimeTimelineResponse>>>();

    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, _selector?: unknown, signal?: AbortSignal) => {
        requestedOrder.push(agentId);
        inFlight += 1;
        maxInFlight = Math.max(maxInFlight, inFlight);
        const gate = deferred<RuntimeTimelineResponse>();
        gates.set(agentId, gate);
        signal?.addEventListener("abort", () => gate.reject(new DOMException("Aborted", "AbortError")));
        return gate.promise.finally(() => {
          inFlight -= 1;
        });
      }),
    };

    const discovered = new Map<number, "v2" | "legacy">();
    const pool = new RuntimeTimelinePool(api, () => 1_000, {
      maxPrewarmVisible: 4,
      prewarmConcurrency: 2,
    });
    pool.handleConnectionEvent({ type: "open" });
    pool.setVisibleRoster([
      { agent_id: 10, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
      { agent_id: 30, display_to_user: true, last_active_at: "2026-12-02T00:00:05Z" },
      { agent_id: 20, display_to_user: true, last_active_at: "2026-12-02T00:00:03Z" },
      { agent_id: 40, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 50, display_to_user: true, last_active_at: "2026-12-02T00:00:00Z" },
      { agent_id: 99, display_to_user: false, last_active_at: "2026-12-02T00:00:09Z" },
    ]);
    pool.setPrewarmEnabled(true, {
      onRouteDiscovered: (id, route) => discovered.set(id, route),
      getCachedRoute: (id) => discovered.get(id),
    });

    expect(requestedOrder).toEqual([30, 20]);
    expect(maxInFlight).toBe(2);

    gates.get(30)!.resolve(makeV2Page(30, "5", "Warm 30"));
    gates.get(20)!.resolve({ route: "legacy", legacy_route: "/api/agents/20/timeline" });

    await waitFor(() => expect(requestedOrder).toEqual([30, 20, 40, 10]));
    expect(maxInFlight).toBe(2);
    expect(discovered.get(30)).toBe("v2");
    expect(discovered.get(20)).toBe("legacy");
    expect(pool.hasWarmEntry(30)).toBe(true);
    expect(pool.hasWarmEntry(20)).toBe(false);

    gates.get(40)!.reject(new ApiError(404, "not found"));
    await waitFor(() => expect(discovered.get(40)).toBe("legacy"));
    pool.setDocumentVisible(false);
    expect(pool.hasWarmEntry(10)).toBe(false);

    requestedOrder.length = 0;
    pool.setDocumentVisible(true);
    await waitFor(() => expect(requestedOrder).toEqual([10]));
    gates.get(10)!.resolve(makeV2Page(10, "3", "Warm 10"));
    await waitFor(() => expect(pool.hasWarmEntry(10)).toBe(true));
    expect(discovered.get(10)).toBe("v2");
    expect(requestedOrder).toEqual([10]);
    pool.dispose();
  });

  it("reports loadOlder failures via onError without clearing items or setting fatal view.error", async () => {
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        if (selector && "before_seq" in selector) {
          return Promise.reject(new ApiError(500, "temporary loadOlder failure"));
        }
        return Promise.resolve(
          makeV2Page(agentId, "10", "Tail item", {
            older_before_seq: "10",
          }),
        );
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    const unselect = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));
    expect(pool.getView(1).hasMoreOlder).toBe(true);

    const errors: unknown[] = [];
    pool.loadOlder(1, (err) => errors.push(err));

    await waitFor(() => expect(errors).toHaveLength(1));
    expect(errors[0]).toBeInstanceOf(ApiError);
    expect((errors[0] as ApiError).message).toBe("temporary loadOlder failure");
    expect(pool.getView(1).error).toBeNull();
    expect(pool.getView(1).loadingOlder).toBe(false);
    expect(pool.getView(1).items.map((item) => item.payload)).toEqual(["Tail item"]);

    unselect();
    pool.dispose();
  });

  it("renders SSE error events as anchored _marker.* system_marker items across subsequent turns", async () => {
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        if (afterSeqOf(selector) === "10") {
          return Promise.resolve(makeV2Page(agentId, "11", "Recovered reply"));
        }
        return Promise.resolve(makeV2Page(agentId, "10", "First turn prompt"));
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_700_000_000_000);
    pool.handleConnectionEvent({ type: "open" });
    const unselect = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));

    pool.handleActivityEvent({
      role: "error",
      agent_id: 1,
      content: "provider rejected",
      blocked: true,
      error_class: "permanent",
      reason: "payment required",
      recovery: "Resolve the cause, then send a new message.",
    });

    const afterError = pool.getView(1).items;
    expect(afterError).toHaveLength(2);
    expect(afterError[1]?.item_id).toMatch(/^_marker\./);
    expect(afterError[1]?.kind).toBe("system_marker");
    expect(afterError[1]?.payload).toContain("The agent is blocked");
    expect(afterError[1]?.payload).toContain("provider rejected");

    pool.handleTimelineSignal({
      role: "timeline_head",
      agent_id: 1,
      head_seq: "11",
      freshness: "fresh",
    });
    await waitFor(() => expect(pool.getView(1).items).toHaveLength(3));
    expect(pool.getView(1).items.map((item) => item.kind)).toEqual([
      "agent_chat",
      "system_marker",
      "agent_chat",
    ]);
    expect(pool.getView(1).items[2]?.payload).toBe("Recovered reply");

    unselect();
    pool.dispose();
  });

  it("refetches the agent page immediately on a delta_seq gap without blanking draft text (spec section 7)", async () => {
    const requests: { agentId: number; selector: unknown }[] = [];
    const refetchGate = deferred<RuntimeTimelineResponse>();
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        requests.push({ agentId, selector });
        if (afterSeqOf(selector) === "10") return refetchGate.promise;
        return Promise.resolve(
          makeV2Page(agentId, "10", "Initial reply", {
            active_turn_id: "turn-1",
            active_turn_started_at: POOL_T0,
          }),
        );
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => POOL_T0_MS + 5_000);
    pool.handleConnectionEvent({ type: "open" });
    const unselect = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));
    requests.length = 0;

    pool.handleTimelineSignal({
      role: "timeline_draft",
      agent_id: 1,
      epoch: 0,
      context_id: "ctx-1",
      turn_id: "turn-1",
      block_id: "blk-gap",
      kind: "reasoning",
      delta_seq: "1",
      op: "append",
      text: "part-1 ",
      started_at: POOL_T0,
      ended_at: null,
    });
    expect(pool.getView(1).items.at(-1)?.payload).toBe("part-1 ");

    pool.handleTimelineSignal({
      role: "timeline_draft",
      agent_id: 1,
      epoch: 0,
      context_id: "ctx-1",
      turn_id: "turn-1",
      block_id: "blk-gap",
      kind: "reasoning",
      delta_seq: "3",
      op: "append",
      text: "part-3 ",
      started_at: POOL_T0,
      ended_at: null,
    });
    expect(pool.getView(1).items.at(-1)?.payload).toBe("part-1 ");
    expect(requests).toEqual([{ agentId: 1, selector: { after_seq: "10" } }]);

    refetchGate.resolve(
      makeV2Page(1, "10", "Initial reply", {
        active_turn_id: "turn-1",
        active_turn_started_at: POOL_T0,
        active_drafts: [
          {
            turn_id: "turn-1",
            block_id: "blk-gap",
            kind: "reasoning",
            delta_seq: "3",
            text: "part-1 part-2 part-3 ",
            started_at: POOL_T0,
            ended_at: null,
            done: false,
          },
        ],
      }),
    );
    await waitFor(() => expect(pool.getView(1).items.at(-1)?.payload).toBe("part-1 part-2 part-3 "));

    pool.handleTimelineSignal({
      role: "timeline_draft",
      agent_id: 1,
      epoch: 0,
      context_id: "ctx-1",
      turn_id: "turn-1",
      block_id: "blk-gap",
      kind: "reasoning",
      delta_seq: "4",
      op: "append",
      text: "part-4",
      started_at: POOL_T0,
      ended_at: null,
    });
    expect(pool.getView(1).items.at(-1)?.payload).toBe("part-1 part-2 part-3 part-4");
    expect(pool.getView(1).items.at(-1)?.started_at).toBe(POOL_T0);

    unselect();
    pool.dispose();
  });

  it("computes serverClockOffsetMs once from server_now and preserves server draft timing across SSE reconnect and agent switch", async () => {
    let localNow = POOL_T0_MS - 15_000;
    const activePage = makeV2Page(1, "10", "Prompt reply", {
      active_turn_id: "turn-1",
      active_turn_started_at: POOL_T0,
      server_now: new Date(POOL_T0_MS + 5_000).toISOString(),
      active_drafts: [
        {
          turn_id: "turn-1",
          block_id: "blk-1",
          kind: "reasoning",
          delta_seq: "1",
          text: "working...",
          started_at: POOL_T0,
          ended_at: null,
          done: false,
        },
      ],
    });
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number) =>
        Promise.resolve(
          agentId === 1
            ? activePage
            : makeV2Page(agentId, "5", "Other agent", {
                server_now: new Date(POOL_T0_MS + 9_000).toISOString(),
              }),
        ),
      ),
    };

    const pool = new RuntimeTimelinePool(api, () => localNow);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: POOL_T0 },
      { agent_id: 2, display_to_user: true, last_active_at: POOL_T0 },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const un1 = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).ready).toBe(true));
    expect(pool.getView(1).serverClockOffsetMs).toBe(20_000);
    expect(pool.getView(1).activeTurnStartedAt).toBe(POOL_T0);
    expect(pool.getView(1).items.at(-1)?.started_at).toBe(POOL_T0);

    localNow += 4_000;
    un1();
    const un2 = pool.select(2, { isVisible: true });
    await waitFor(() => expect(pool.getView(2).ready).toBe(true));
    expect(pool.getView(2).serverClockOffsetMs).toBe(20_000);
    un2();
    const back1 = pool.select(1, { isVisible: true });
    expect(pool.getView(1).serverClockOffsetMs).toBe(20_000);
    expect(pool.getView(1).items.at(-1)?.started_at).toBe(POOL_T0);

    pool.handleConnectionEvent({ type: "reconnecting" });
    expect(pool.getView(1).working).toBe(true);
    expect(pool.getView(1).activeTurnStartedAt).toBe(POOL_T0);
    expect(pool.getView(1).items.at(-1)?.payload).toBe("working...");
    pool.handleConnectionEvent({ type: "open" });
    expect(pool.getView(1).items.at(-1)?.payload).toBe("working...");
    await waitFor(() => expect(pool.getView(1).items.at(-1)?.payload).toBe("working..."));
    expect(pool.getView(1).items.at(-1)?.started_at).toBe(POOL_T0);
    expect(pool.getView(1).serverClockOffsetMs).toBe(20_000);

    back1();
    pool.dispose();
  });
});

describe("useRuntimeTimeline with RuntimeTimelinePoolProvider", () => {
  it("prewarms sibling visible agents into both pool and route cache for 0ms instant switch", async () => {
    const requests: string[] = [];
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: Record<string, unknown>) => {
        const key = `${agentId}:${JSON.stringify(selector ?? {})}`;
        requests.push(key);
        return Promise.resolve(makeV2Page(agentId, "7", `Hello from ${agentId}`));
      }),
    } as unknown as Api;

    let emitConnection: (event: ConnectionEvent) => void = () => undefined;
    let emitTimeline: (event: TimelineSignal) => void = () => undefined;
    let emitActivity: (event: SystemEvent) => void = () => undefined;
    const stream: EventStreamContextValue = {
      subscribe: (business, connection, _batch, timeline) => {
        if (timeline) {
          emitTimeline = timeline;
          emitConnection = connection;
        } else {
          emitActivity = business;
        }
        return () => undefined;
      },
    };

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const roster = [
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 2, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ];

    function Wrapper({ children }: { children: ReactNode }) {
      return createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(WallClockProvider, {
          wallNow: () => 5_000,
          children: createElement(
            ApiProvider,
            { api },
            createElement(RuntimeTimelinePoolProvider, {
              children: createElement(AgentEventStreamContext.Provider, { value: stream }, children),
            }),
          ),
        }),
      );
    }

    const { result, rerender, unmount } = renderHook(
      ({ activeId }: { activeId: number }) => {
        useRuntimeTimelinePoolStream(true);
        const timeline = useRuntimeTimeline(activeId, { isVisible: true });
        useRuntimeTimelinePrewarm({ enabled: timeline.sourceReady, roster, requireLiveSse: true });
        return timeline;
      },
      { initialProps: { activeId: 1 }, wrapper: Wrapper },
    );

    try {
      await waitFor(() => expect(result.current.sourceReady).toBe(true));
      act(() => emitConnection({ type: "open" }));
      await waitFor(() =>
        expect(queryClient.getQueryData(runtimeTimelineRouteKey(2))).toBe("v2"),
      );
      expect(requests).toEqual(["1:{}", '1:{"after_seq":"7"}', "2:{}"]);

      act(() => {
        emitActivity({
          role: "compact_started",
          agent_id: 2,
          compact_id: "cmp-bg",
          started_at: "2026-12-02T00:00:03Z",
          mode: "auto",
        });
        emitTimeline({
          role: "timeline_head",
          agent_id: 2,
          head_seq: "7",
          freshness: "fresh",
        });
      });

      requests.length = 0;
      rerender({ activeId: 2 });
      expect(result.current.sourceReady).toBe(true);
      expect(result.current.sourceFresh).toBe(true);
      expect(result.current.isLoading).toBe(false);
      expect(result.current.items[0]?.payload).toBe("Hello from 2");
      expect(result.current.liveCompact?.compactId).toBe("cmp-bg");
      await Promise.resolve();
      expect(requests).toEqual([]);
    } finally {
      unmount();
      queryClient.clear();
    }
  });

  it("tracks view.fresh across TimelineHead lag, reconnect rehydration, and catch-up", async () => {
    const catchUpGate = deferred<RuntimeTimelineResponse>();
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        if (afterSeqOf(selector) === "10") return catchUpGate.promise;
        return Promise.resolve(makeV2Page(agentId, "10", `Initial ${agentId}`));
      }),
    };

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });

    const unselect = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).fresh).toBe(true));

    pool.handleTimelineSignal({ role: "timeline_head", agent_id: 1, head_seq: "11", freshness: "fresh" });
    expect(pool.getView(1).ready).toBe(true);
    expect(pool.getView(1).fresh).toBe(false);

    catchUpGate.resolve(makeV2Page(1, "11", "Caught up"));
    await waitFor(() => expect(pool.getView(1).fresh).toBe(true));

    unselect();
    pool.dispose();
  });

  it("resolves warm pooled capability synchronously without HTTP even after route cache eviction, and scopes readerLoadingOlder to reader origin", async () => {
    const olderGate = deferred<RuntimeTimelineResponse>();
    const api = {
      getRuntimeTimeline: vi.fn((agentId: number, selector?: SelectorArg) => {
        if (selector && "before_seq" in selector) return olderGate.promise;
        return Promise.resolve(makeV2Page(agentId, "10", `Reply ${agentId}`, { older_before_seq: "5" }));
      }),
    } as unknown as Api;

    const pool = new RuntimeTimelinePool(api, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 1, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });
    const unselect = pool.select(1, { isVisible: true });
    await waitFor(() => expect(pool.getView(1).fresh).toBe(true));
    unselect();

    const callsBefore = (api.getRuntimeTimeline as ReturnType<typeof vi.fn>).mock.calls.length;
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const noopStream: EventStreamContextValue = { subscribe: () => () => undefined };
    function Wrapper({ children }: { children: ReactNode }) {
      return createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(WallClockProvider, {
          wallNow: () => 5_000,
          children: createElement(
            ApiProvider,
            { api },
            createElement(RuntimeTimelinePoolProvider, {
              pool,
              children: createElement(AgentEventStreamContext.Provider, { value: noopStream }, children),
            }),
          ),
        }),
      );
    }

    const { result, unmount } = renderHook(
      () => ({
        capability: useRuntimeTimelineCapability(1),
        timeline: useRuntimeTimeline(1, { isVisible: true }),
      }),
      { wrapper: Wrapper },
    );

    try {
      expect(result.current.capability.data).toBe("v2");
      expect(result.current.capability.isPending).toBe(false);
      expect(result.current.timeline.sourceReady).toBe(true);
      expect(result.current.timeline.sourceFresh).toBe(true);
      expect((api.getRuntimeTimeline as ReturnType<typeof vi.fn>).mock.calls.length).toBe(callsBefore);

      act(() => result.current.timeline.loadOlder("background"));
      expect(result.current.timeline.loadingOlder).toBe(true);
      expect(result.current.timeline.readerLoadingOlder).toBe(false);

      await act(async () => {
        olderGate.resolve(makeV2Page(1, "4", "Older reply", { older_before_seq: null }));
        await olderGate.promise;
      });
      await waitFor(() => expect(result.current.timeline.loadingOlder).toBe(false));
      expect(result.current.timeline.readerLoadingOlder).toBe(false);
    } finally {
      unmount();
      queryClient.clear();
      pool.dispose();
    }
  });
});
