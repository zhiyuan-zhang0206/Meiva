import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  RuntimeTimelinePage,
  RuntimeTimelineResponse,
  TimelineDraftEvent,
  TimelineDraftKind,
} from "../../../contracts/types";
import { RuntimeTimelinePool } from "../../runtime-timeline-pool";

const T0 = "2026-12-04T05:00:00.000Z";
const T0_MS = Date.parse(T0);

interface ServerBlock {
  readonly block_id: string;
  readonly kind: TimelineDraftKind;
  readonly started_at: string;
  ended_at: string | null;
  done: boolean;
  seq: number;
  text: string;
}

class SimulatedDraftHost {
  readonly live = new Map<string, ServerBlock>();
  snapshot = new Map<string, ServerBlock>();
  headSeq = 10;
  turnOpen = true;
  requests = 0;
  private lastFlushAt = 0;

  constructor(
    private readonly now: () => number,
    private readonly flushPeriodMs = 500,
    private readonly rttMs = 20,
  ) {}

  emit(
    blockId: string,
    kind: TimelineDraftKind,
    chunk: string,
    opts: { op?: "append" | "replace"; done?: boolean } = {},
  ): TimelineDraftEvent {
    const t = this.now();
    const iso = new Date(t).toISOString();
    let blk = this.live.get(blockId);
    if (!blk) {
      blk = {
        block_id: blockId,
        kind,
        started_at: iso,
        ended_at: null,
        done: false,
        seq: 0,
        text: "",
      };
      this.live.set(blockId, blk);
    }
    blk.seq += 1;
    const op = opts.op ?? "append";
    blk.text = op === "replace" ? chunk : blk.text + chunk;
    if (opts.done) {
      blk.done = true;
      blk.ended_at = iso;
    }
    if (t - this.lastFlushAt >= this.flushPeriodMs || this.snapshot.size === 0) {
      this.flushSnapshot();
    }
    return {
      role: "timeline_draft",
      agent_id: 1,
      epoch: 0,
      context_id: "ctx-1",
      turn_id: "turn-1",
      block_id: blockId,
      kind,
      delta_seq: String(blk.seq),
      op,
      text: chunk,
      started_at: blk.started_at,
      ended_at: blk.ended_at,
      done: blk.done,
    };
  }

  flushSnapshot(): void {
    this.lastFlushAt = this.now();
    this.snapshot = new Map(
      Array.from(this.live.entries()).map(([k, v]) => [k, { ...v }]),
    );
  }

  makePage(): RuntimeTimelinePage {
    const t = this.now();
    return {
      route: "v2",
      head_seq: String(this.headSeq),
      scanned_through: String(this.headSeq),
      retention_floor: "0",
      active_context_id: "ctx-1",
      active_epoch: 0,
      active_turn_id: this.turnOpen ? "turn-1" : null,
      active_turn_started_at: this.turnOpen ? T0 : null,
      server_now: new Date(t).toISOString(),
      fence: [],
      fence_after_seq: null,
      older_before_seq: null,
      reset_window: false,
      quote_eligible: [],
      delivery_mode: "prefix",
      items: [
        {
          schema_version: 2,
          agent_id: 1,
          seq: "10",
          epoch: 0,
          context_id: "ctx-1",
          kind: "input",
          source_key: "in-10",
          turn_id: "turn-1",
          block_id: null,
          provenance: "inbound",
          started_at: T0,
          ended_at: T0,
          body_state: "available",
          body: { type: "input", text: "go", source: "user", inbound_id: 1 },
        },
      ],
      active_drafts: Array.from(this.turnOpen ? this.snapshot.values() : []).map((blk) => ({
        turn_id: "turn-1",
        block_id: blk.block_id,
        kind: blk.kind,
        delta_seq: String(blk.seq),
        text: blk.text,
        started_at: blk.started_at,
        ended_at: blk.ended_at,
        done: blk.done,
      })),
    };
  }

  api() {
    return {
      getRuntimeTimeline: vi.fn((): Promise<RuntimeTimelineResponse> => {
        this.requests += 1;
        const page = this.makePage();
        return new Promise((resolve) => {
          setTimeout(() => resolve(page), this.rttMs);
        });
      }),
    };
  }
}

function watchDraftLengths(pool: RuntimeTimelinePool): () => void {
  const lengths = new Map<string, number>();
  const regressions: string[] = [];
  const unsubscribe = pool.subscribeView(1, () => {
    const live = new Map(pool.getView(1).items
      .filter((item) => item.item_id.startsWith("live.runtime."))
      .map((item) => [item.item_id, item.payload.length]));
    for (const [id, previous] of lengths) {
      const current = live.get(id) ?? 0;
      if (current < previous) regressions.push(`${id}: ${previous} -> ${current}`);
    }
    for (const [id, length] of live) lengths.set(id, Math.max(length, lengths.get(id) ?? 0));
  });
  return () => {
    unsubscribe();
    expect(lengths.size).toBeGreaterThan(0);
    expect(regressions).toEqual([]);
  };
}

function mulberry32(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

describe("RuntimeTimelinePool + Store convergence (spec section 7 / invariant I8)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps refetch count in single digits during a 2s 10ms/frame continuous stream with gaps and 500ms stale snapshots", async () => {
    const host = new SimulatedDraftHost(() => Date.now(), 500, 20);
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    const unselect = pool.select(1, { isVisible: true });
    await vi.advanceTimersByTimeAsync(25);
    expect(pool.getView(1).ready).toBe(true);
    host.requests = 0;

    let sawText = false;
    let blankedAfterVisible = false;
    for (let i = 1; i <= 200; i += 1) {
      await vi.advanceTimersByTimeAsync(10);
      const frame = host.emit("blk-1", "reasoning", `c${i}-`, { done: i === 200 });
      const drop = i === 2 || i === 3 || i === 55 || i === 120;
      if (!drop) {
        pool.handleTimelineSignal(frame);
      }
      const draftItem = pool.getView(1).items.find((it) => it.kind === "agent_reasoning");
      if (draftItem && draftItem.payload.length > 0) sawText = true;
      else if (sawText) blankedAfterVisible = true;
    }

    const requestsDuringStream = host.requests;
    expect(requestsDuringStream).toBeLessThanOrEqual(6);
    expect(blankedAfterVisible).toBe(false);

    host.flushSnapshot();
    await vi.advanceTimersByTimeAsync(1_200);
    const finalDraft = pool.getView(1).items.find((it) => it.kind === "agent_reasoning");
    const serverBlock = host.live.get("blk-1")!;
    expect(finalDraft).toMatchObject({
      payload: serverBlock.text,
      partial: false,
      started_at: serverBlock.started_at,
      ended_at: serverBlock.ended_at,
    });

    unselect();
    pool.dispose();
  });

  it.each(["agent_updated", "timeline_head"] as const)(
    "converges after an in-flight gap and dropped terminal frames when %s arrives",
    async (trigger) => {
      const host = new SimulatedDraftHost(() => Date.now(), 500, 40);
      const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
      pool.handleConnectionEvent({ type: "open" });
      const unselect = pool.select(1, { isVisible: true });
      await vi.advanceTimersByTimeAsync(50);

      const f1 = host.emit("blk-tail", "reasoning", "A");
      pool.handleTimelineSignal(f1);
      host.emit("blk-tail", "reasoning", "B");
      const f3 = host.emit("blk-tail", "reasoning", "C");
      host.flushSnapshot();
      pool.handleTimelineSignal(f3);

      await vi.advanceTimersByTimeAsync(10);
      host.emit("blk-tail", "reasoning", "D");
      const f5 = host.emit("blk-tail", "reasoning", "E");
      pool.handleTimelineSignal(f5);

      host.emit("blk-tail", "reasoning", "F");
      host.emit("blk-tail", "reasoning", "G", { done: true });

      await vi.advanceTimersByTimeAsync(50);
      expect(pool.getView(1).items.at(-1)?.payload).toBe("ABC");

      host.flushSnapshot();
      await vi.advanceTimersByTimeAsync(600);
      expect(pool.getView(1).items.at(-1)?.payload).toBe("ABCDEFG");

      const host2 = new SimulatedDraftHost(() => Date.now(), 500, 20);
      const pool2 = new RuntimeTimelinePool(host2.api(), () => Date.now());
      pool2.handleConnectionEvent({ type: "open" });
      const unselect2 = pool2.select(1, { isVisible: true });
      await vi.advanceTimersByTimeAsync(30);

      pool2.handleTimelineSignal(host2.emit("blk-drop-end", "reasoning", "one "));
      pool2.handleTimelineSignal(host2.emit("blk-drop-end", "reasoning", "two "));
      host2.emit("blk-drop-end", "reasoning", "three ");
      host2.emit("blk-drop-end", "reasoning", "done", { done: true });
      host2.flushSnapshot();

      expect(pool2.getView(1).items.at(-1)).toMatchObject({
        payload: "one two ",
        partial: true,
        ended_at: null,
      });

      await vi.advanceTimersByTimeAsync(600);
      if (trigger === "agent_updated") {
        pool2.handleActivityEvent({ role: "agent_updated", agent_id: 1 });
      } else {
        host2.headSeq += 1;
        pool2.handleTimelineSignal({
          role: "timeline_head",
          agent_id: 1,
          head_seq: String(host2.headSeq),
          freshness: "fresh",
        });
      }
      await vi.advanceTimersByTimeAsync(50);

      const expected = host2.live.get("blk-drop-end")!;
      expect(pool2.getView(1).items.at(-1)).toMatchObject({
        payload: expected.text,
        partial: false,
        started_at: expected.started_at,
        ended_at: expected.ended_at,
      });

      unselect();
      pool.dispose();
      unselect2();
      pool2.dispose();
    },
  );

  it("publishes contiguous frames before a later gap resolves and rejects a stale refresh", async () => {
    const host = new SimulatedDraftHost(() => Date.now());
    const first = host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    const assertMonotonic = watchDraftLengths(pool);
    await vi.advanceTimersByTimeAsync(500);

    const second = host.emit("block", "reasoning", "b");
    const third = host.emit("block", "reasoning", "c");
    const fourth = host.emit("block", "reasoning", "d");
    const final = host.emit("block", "reasoning", "e", { done: true });
    expect(host.snapshot.get("block")?.seq).toBe(2);

    pool.handleTimelineSignal(fourth);
    pool.handleTimelineSignal(final);
    pool.handleTimelineSignal(second);
    expect(pool.getView(1).items.find((item) => item.kind === "agent_reasoning")?.payload).toBe("ab");
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(true);
    pool.handleTimelineSignal(third);
    await vi.advanceTimersByTimeAsync(25);

    expect(pool.getView(1).items.find((item) => item.kind === "agent_reasoning")).toMatchObject({
      payload: "abcde", partial: false, started_at: first.started_at, ended_at: final.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);

    expect(host.snapshot.get("block")?.seq).toBe(2);
    pool.rehydrate(1);
    await vi.advanceTimersByTimeAsync(25);
    assertMonotonic();
    pool.dispose();
  });

  it("replays buffered terminal data when a partial snapshot supplies the missing prefix", async () => {
    const host = new SimulatedDraftHost(() => Date.now());
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    const assertMonotonic = watchDraftLengths(pool);
    await vi.advanceTimersByTimeAsync(500);

    host.emit("block", "reasoning", "b");
    const third = host.emit("block", "reasoning", "c");
    const last = host.emit("block", "reasoning", "d", { done: true });
    pool.handleTimelineSignal(last);
    pool.handleTimelineSignal(third);
    await vi.advanceTimersByTimeAsync(100);

    expect(host.snapshot.get("block")?.seq).toBe(2);
    expect(pool.getView(1).items.find((item) => item.kind === "agent_reasoning")).toMatchObject({
      payload: "abcd", partial: false, ended_at: last.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);
    assertMonotonic();
    pool.dispose();
  });

  it.each(["current", "pending"] as const)("keeps the %s turn gap after overflowing the frame budget", async (mode) => {
    const host = new SimulatedDraftHost(() => Date.now(), 1_000_000);
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    const assertMonotonic = watchDraftLengths(pool);
    if (mode === "current") await vi.advanceTimersByTimeAsync(25);

    host.emit("block", "reasoning", "b");
    for (let i = 3; i <= 700; i += 1) {
      const frame = host.emit("block", "reasoning", "c", { done: i === 700 });
      if (i === 300) host.flushSnapshot();
      pool.handleTimelineSignal(frame);
    }
    await vi.advanceTimersByTimeAsync(2_000);
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(true);
    expect(pool.getView(1).items.find((item) => item.kind === "agent_reasoning")?.payload.length).toBeLessThan(700);

    host.flushSnapshot();
    await vi.advanceTimersByTimeAsync(8_025);
    expect(pool.getView(1).items.find((item) => item.kind === "agent_reasoning")).toMatchObject({
      payload: `ab${"c".repeat(698)}`, partial: false, ended_at: host.live.get("block")?.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);
    assertMonotonic();
    pool.dispose();
  });

  it.each(["foreground", "background"] as const)("backs off an unchanged snapshot in the %s and stops while hidden or after turn end", async (priority) => {
    const host = new SimulatedDraftHost(() => Date.now(), 1_000_000);
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    const unselect = pool.select(1);
    await vi.advanceTimersByTimeAsync(25);
    if (priority === "background") unselect();

    host.emit("block", "reasoning", "b");
    pool.handleTimelineSignal(host.emit("block", "reasoning", "c"));
    const initialRequests = host.requests;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(host.requests - initialRequests).toBeGreaterThan(1);
    expect(host.requests - initialRequests).toBeLessThanOrEqual(12);

    pool.setDocumentVisible(false);
    const visibleRequests = host.requests;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(host.requests).toBe(visibleRequests);

    host.turnOpen = false;
    pool.setDocumentVisible(true);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(pool.getView(1).working).toBe(false);
    expect(host.requests).toBe(visibleRequests + 1);
    pool.dispose();
  });

  it("converges within 8.5 seconds after a minute of unchanged snapshots", async () => {
    const host = new SimulatedDraftHost(() => Date.now(), 1_000_000);
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    await vi.advanceTimersByTimeAsync(25);

    host.emit("block", "reasoning", "b");
    const final = host.emit("block", "reasoning", "c", { done: true });
    pool.handleTimelineSignal(final);
    await vi.advanceTimersByTimeAsync(65_000);
    expect(host.snapshot.get("block")?.seq).toBe(1);
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(true);
    expect(pool.getView(1).items.at(-1)?.payload).toBe("a");

    host.flushSnapshot();
    await vi.advanceTimersByTimeAsync(8_500);
    expect(pool.getView(1).items.at(-1)).toMatchObject({
      payload: "abc", partial: false, ended_at: final.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);
    pool.dispose();
  });

  it("publishes a late frame that resolves the gap after an unchanged refresh", async () => {
    const host = new SimulatedDraftHost(() => Date.now(), 1_000_000);
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    await vi.advanceTimersByTimeAsync(25);

    const missing = host.emit("block", "reasoning", "b");
    const final = host.emit("block", "reasoning", "c", { done: true });
    const beforeRefresh = host.requests;
    pool.handleTimelineSignal(final);
    await vi.advanceTimersByTimeAsync(750);
    expect(host.requests).toBeGreaterThan(beforeRefresh);
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(true);

    const afterRefresh = host.requests;
    pool.handleTimelineSignal(missing);
    expect(pool.getView(1).items.at(-1)).toMatchObject({
      payload: "abc", partial: false, ended_at: final.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);
    await vi.advanceTimersByTimeAsync(8_500);
    expect(host.requests).toBe(afterRefresh);
    pool.dispose();
  });

  it("ingests incoming frames while hidden and defers gap recovery until visible", async () => {
    const host = new SimulatedDraftHost(() => Date.now(), 1_000_000);
    host.emit("block", "reasoning", "a");
    const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
    pool.handleConnectionEvent({ type: "open" });
    pool.select(1);
    await vi.advanceTimersByTimeAsync(25);
    pool.setDocumentVisible(false);
    const beforeHiddenFrames = host.requests;

    pool.handleTimelineSignal(host.emit("block", "reasoning", "b"));
    host.emit("block", "reasoning", "c");
    const final = host.emit("block", "reasoning", "d", { done: true });
    pool.handleTimelineSignal(final);
    host.flushSnapshot();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(host.requests).toBe(beforeHiddenFrames);
    expect(pool.getView(1).items.at(-1)?.payload).toBe("ab");
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(true);

    pool.setDocumentVisible(true);
    await vi.advanceTimersByTimeAsync(8_500);
    expect(pool.getView(1).items.at(-1)).toMatchObject({
      payload: "abcd", partial: false, ended_at: final.ended_at,
    });
    expect(pool.peekStore(1)?.hasUnresolvedDraftGap()).toBe(false);
    pool.dispose();
  });

  it("converges across 30 randomized seeds with drops, duplicates, reordering, reconnects, and stale snapshots", async () => {
    for (let seed = 1; seed <= 30; seed += 1) {
      const rand = mulberry32(seed * 7919 + 17);
      const host = new SimulatedDraftHost(() => Date.now(), 500, 20);
      const pool = new RuntimeTimelinePool(host.api(), () => Date.now());
      pool.handleConnectionEvent({ type: "open" });
      const unselect = pool.select(1, { isVisible: true });
      await vi.advanceTimersByTimeAsync(25);
      host.requests = 0;

      const delayed: { deliverAt: number; frame: TimelineDraftEvent }[] = [];
      const assertMonotonic = watchDraftLengths(pool);
      const blocks: { id: string; kind: TimelineDraftKind; steps: number }[] = [
        { id: "r-1", kind: "reasoning", steps: 18 },
        { id: "c-1", kind: "tool_call", steps: 14 },
        { id: "o-1", kind: "tool_result", steps: 14 },
      ];

      let stepIndex = 0;
      for (const spec of blocks) {
        for (let s = 1; s <= spec.steps; s += 1) {
          stepIndex += 1;
          await vi.advanceTimersByTimeAsync(30);
          const frame = host.emit(spec.id, spec.kind, `${spec.id}[${s}] `, {
            done: s === spec.steps,
          });
          const roll = rand();
          if (roll < 0.2) {
            continue;
          } else if (roll < 0.35) {
            delayed.push({ deliverAt: Date.now() + 60 + Math.floor(rand() * 120), frame });
          } else {
            pool.handleTimelineSignal(frame);
            if (roll > 0.85) {
              pool.handleTimelineSignal(frame);
            }
          }

          if (stepIndex === 15 || stepIndex === 32) {
            pool.handleConnectionEvent({ type: "reconnecting" });
            pool.handleConnectionEvent({ type: "open" });
          }

          const now = Date.now();
          for (let i = delayed.length - 1; i >= 0; i -= 1) {
            if (delayed[i].deliverAt <= now) {
              pool.handleTimelineSignal(delayed[i].frame);
              delayed.splice(i, 1);
            }
          }


        }
      }

      for (const pending of delayed) {
        pool.handleTimelineSignal(pending.frame);
      }
      expect(host.requests, `seed=${seed} exceeded request bound`).toBeLessThanOrEqual(12);

      host.flushSnapshot();
      await vi.advanceTimersByTimeAsync(1_100);
      pool.handleActivityEvent({ role: "agent_updated", agent_id: 1 });
      await vi.advanceTimersByTimeAsync(600);

      const viewItems = pool.getView(1).items;
      for (const spec of blocks) {
        const expected = host.live.get(spec.id)!;
        const found = viewItems.find((it) => it.item_id.includes(spec.id));
        expect(found, `seed=${seed} missing ${spec.id}`).toBeDefined();
        expect(found, `seed=${seed} mismatch ${spec.id}`).toMatchObject({
          payload: expected.text,
          partial: false,
          started_at: expected.started_at,
          ended_at: expected.ended_at,
        });
      }

      assertMonotonic();
      unselect();
      pool.dispose();
    }
  });
});
