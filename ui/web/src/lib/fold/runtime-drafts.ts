import type {
  AgentRow,
  BackendTimelineItem,
  RuntimeTimelinePage,
  TimelineDraftEvent,
  TimelineDraftKind,
} from "../contracts/types";
import { resolveStreamingChat } from "./reply-visibility";

type DeliveryMode = RuntimeTimelinePage["delivery_mode"];
type ActiveDraftBlock = NonNullable<RuntimeTimelinePage["active_drafts"]>[number];

const MAX_DRAFT_BLOCKS = 512;
const MAX_DRAFT_TEXT_CHARS = 256 * 1024;
const MAX_DRAFT_BUFFER_PER_BLOCK = 512;
const MAX_PENDING_TURN_DRAFTS = 512;
const MAX_PENDING_STALE_POLLS = 3;

function isPriorityDraftKind(kind: TimelineDraftKind): boolean {
  return kind === "input" || kind === "reply";
}

export interface RuntimeDraftBlock {
  readonly blockId: string | null;
  readonly kind: TimelineDraftKind;
  readonly seq: string;
  readonly text: string;
  readonly startedAt: string;
  readonly endedAt: string | null;
  readonly done: boolean;
  readonly source: string | null;
  readonly inboundId: number | null;
  readonly isError: boolean | null;
}

export interface RuntimeDraftContext {
  readonly agentId: number;
  readonly epoch: number;
  readonly context: string | null;
  readonly turn: string | null;
  readonly readyForLive: boolean;
  readonly isBlockFenced: (blockId: string | null) => boolean;
  readonly hasConfirmedInbound: (inboundId: number) => boolean;
  readonly onWarn?: (message: string, meta: Record<string, unknown>) => void;
}

function compareRuntimeSeq(a: string, b: string): number {
  if (a === b) return 0;
  return BigInt(a) < BigInt(b) ? -1 : 1;
}

function isUnanchoredRuntimeDraftBlock(blockId: string | null): boolean {
  return blockId === null || blockId.startsWith("live_");
}

function draftKey(blockId: string | null, kind: TimelineDraftKind): string {
  return `${blockId ?? "turn"}:${kind}`;
}

export function projectRuntimeDraftItem(
  turn: string | null,
  draft: RuntimeDraftBlock,
  deliveryMode: DeliveryMode,
): BackendTimelineItem | null {
  const baseId = `live.runtime.${turn}.${draft.blockId ?? "turn"}`;
  const timing = {
    started_at: draft.startedAt,
    ended_at: draft.endedAt,
  };
  switch (draft.kind) {
    case "input":
      if (!draft.text) return null;
      return {
        item_id: `${baseId}.input`,
        kind: "inbound_chat",
        payload: draft.text,
        created_at: null,
        ...timing,
        source: draft.source ?? "user",
        inbound_id: draft.inboundId,
        partial: true,
        show_timestamp: false,
      };
    case "reply": {
      if (!draft.text) return null;
      const resolved = resolveStreamingChat(
        draft.text,
        false,
        deliveryMode === "prefix",
        deliveryMode,
      );
      if (!resolved.payload) return null;
      return {
        item_id: baseId,
        kind: "agent_chat",
        user_facing: resolved.user_facing,
        payload: resolved.payload,
        created_at: null,
        ...timing,
        source: null,
        inbound_id: null,
        partial: !draft.done,
        show_timestamp: false,
      };
    }
    case "reasoning":
      if (!draft.text) return null;
      return {
        item_id: `${baseId}.reasoning`,
        kind: "agent_reasoning",
        payload: draft.text,
        created_at: null,
        ...timing,
        source: null,
        inbound_id: null,
        partial: !draft.done,
        show_timestamp: false,
      };
    case "tool_call":
      if (!draft.text) return null;
      return {
        item_id: `${baseId}.tool_call`,
        kind: "agent_code",
        payload: draft.text,
        created_at: null,
        ...timing,
        source: draft.source,
        inbound_id: null,
        partial: !draft.done,
        show_timestamp: false,
        ...(draft.source ? { sdk_calls: [{ method: draft.source, count: 1 }] } : {}),
      };
    case "tool_result":
      return {
        item_id: `${baseId}.tool_result`,
        kind: "code_output",
        payload: draft.text,
        created_at: null,
        ...timing,
        source: null,
        inbound_id: null,
        partial: !draft.done,
        show_timestamp: false,
        ...(draft.done ? {} : { execPending: true as const }),
      };
  }
}

export class RuntimeDraftBook {
  private readonly drafts = new Map<string, RuntimeDraftBlock>();
  private readonly buffers = new Map<string, Map<string, TimelineDraftEvent>>();
  private pendingTurn: { event: TimelineDraftEvent; stalePolls: number }[] = [];

  values(): IterableIterator<RuntimeDraftBlock> {
    return this.drafts.values();
  }

  hasDrafts(): boolean {
    return this.drafts.size > 0;
  }

  hasUnresolvedGap(): boolean {
    return this.buffers.size > 0 || this.pendingTurn.length > 0;
  }

  clearAll(): void {
    this.drafts.clear();
    this.buffers.clear();
    this.pendingTurn = [];
  }

  clearTurnState(): void {
    this.drafts.clear();
    this.buffers.clear();
  }

  deleteFenced(block: string | null): void {
    for (const [key, entry] of this.drafts) {
      if (isUnanchoredRuntimeDraftBlock(entry.blockId) || entry.blockId === block) {
        this.drafts.delete(key);
      }
    }
    for (const [key, buf] of this.buffers) {
      const sample = buf.values().next().value;
      if (sample && (isUnanchoredRuntimeDraftBlock(sample.block_id) || sample.block_id === block)) {
        this.buffers.delete(key);
      }
    }
  }

  retireConfirmedInputs(hasConfirmedInbound: (inboundId: number) => boolean): void {
    for (const [key, entry] of this.drafts) {
      if (entry.kind === "input" && entry.inboundId !== null && hasConfirmedInbound(entry.inboundId)) {
        this.drafts.delete(key);
        this.buffers.delete(key);
      }
    }
    for (const [key, buf] of this.buffers) {
      const sample = buf.values().next().value;
      if (sample?.kind === "input" && sample.inbound_id != null && hasConfirmedInbound(sample.inbound_id)) {
        this.buffers.delete(key);
      }
    }
  }

  ingest(event: TimelineDraftEvent, ctx: RuntimeDraftContext): "applied" | "buffered" | "ignored" {
    if (event.agent_id !== ctx.agentId) return "ignored";
    if (ctx.context === null) {
      this.enqueuePending(event);
      return "buffered";
    }
    if (event.epoch < ctx.epoch) return "ignored";
    if (event.epoch > ctx.epoch || event.context_id !== ctx.context || event.turn_id !== ctx.turn) {
      this.enqueuePending(event);
      return "buffered";
    }
    if (ctx.isBlockFenced(event.block_id)) return "ignored";
    if (event.kind === "input" && event.inbound_id != null && ctx.hasConfirmedInbound(event.inbound_id)) {
      return "ignored";
    }
    const key = draftKey(event.block_id, event.kind);
    const appliedSeq = this.drafts.get(key)?.seq ?? "0";
    if (compareRuntimeSeq(event.delta_seq, appliedSeq) <= 0) return "ignored";
    const nextExpected = (BigInt(appliedSeq) + BigInt(1)).toString();
    if (ctx.readyForLive && event.delta_seq === nextExpected) {
      if (!this.applyFrame(key, event, ctx)) return "ignored";
      this.drainKey(key, ctx);
      return this.buffers.has(key) ? "buffered" : "applied";
    }
    this.bufferFrame(key, event);
    return "buffered";
  }

  hydrateSnapshot(blocks: readonly ActiveDraftBlock[] | undefined, ctx: RuntimeDraftContext): void {
    if (!blocks || blocks.length === 0 || ctx.turn === null) return;
    for (const block of blocks) {
      if (block.turn_id !== ctx.turn) continue;
      const blockId = block.block_id ?? null;
      if (ctx.isBlockFenced(blockId)) continue;
      if (block.kind === "input" && block.inbound_id != null && ctx.hasConfirmedInbound(block.inbound_id)) {
        continue;
      }
      const key = draftKey(blockId, block.kind);
      const existing = this.drafts.get(key);
      if (existing && compareRuntimeSeq(block.delta_seq, existing.seq) < 0) continue;
      if (!existing && !this.evictFor(block.kind)) continue;
      const done = block.done;
      const endedAt = done ? (block.ended_at ?? null) : null;
      if (done && endedAt === null) {
        ctx.onWarn?.("[runtime-timeline] snapshot draft marked done without ended_at", {
          agentId: ctx.agentId,
          blockId,
          kind: block.kind,
          seq: block.delta_seq,
        });
      }
      this.drafts.set(key, {
        blockId,
        kind: block.kind,
        seq: block.delta_seq,
        text: block.text,
        startedAt: block.started_at,
        endedAt,
        done,
        source: block.source ?? existing?.source ?? null,
        inboundId: block.inbound_id ?? existing?.inboundId ?? null,
        isError: block.is_error ?? existing?.isError ?? null,
      });
    }
  }

  replayBuffers(ctx: RuntimeDraftContext): void {
    const remaining: { event: TimelineDraftEvent; stalePolls: number }[] = [];
    for (const entry of this.pendingTurn) {
      const ev = entry.event;
      if (ev.epoch < ctx.epoch) continue;
      if (ev.epoch === ctx.epoch && ev.context_id === ctx.context && ev.turn_id === ctx.turn) {
        if (ctx.isBlockFenced(ev.block_id)) continue;
        if (ev.kind === "input" && ev.inbound_id != null && ctx.hasConfirmedInbound(ev.inbound_id)) continue;
        const key = draftKey(ev.block_id, ev.kind);
        const appliedSeq = this.drafts.get(key)?.seq ?? "0";
        if (compareRuntimeSeq(ev.delta_seq, appliedSeq) <= 0) continue;
        this.bufferFrame(key, ev);
      } else if (entry.stalePolls + 1 < MAX_PENDING_STALE_POLLS) {
        remaining.push({ event: ev, stalePolls: entry.stalePolls + 1 });
      }
    }
    this.pendingTurn = remaining;
    if (!ctx.readyForLive) return;
    for (const key of [...this.buffers.keys()]) {
      this.drainKey(key, ctx);
    }
  }

  private enqueuePending(event: TimelineDraftEvent): void {
    if (this.pendingTurn.length >= MAX_PENDING_TURN_DRAFTS) return;
    const duplicate = this.pendingTurn.some(
      ({ event: cur }) =>
        cur.epoch === event.epoch &&
        cur.context_id === event.context_id &&
        cur.turn_id === event.turn_id &&
        cur.block_id === event.block_id &&
        cur.kind === event.kind &&
        cur.delta_seq === event.delta_seq,
    );
    if (!duplicate) this.pendingTurn.push({ event, stalePolls: 0 });
  }

  private bufferFrame(key: string, event: TimelineDraftEvent): void {
    let buf = this.buffers.get(key);
    if (buf === undefined) {
      buf = new Map();
      this.buffers.set(key, buf);
    }
    if (!buf.has(event.delta_seq) && buf.size < MAX_DRAFT_BUFFER_PER_BLOCK) {
      buf.set(event.delta_seq, event);
    }
  }

  private applyFrame(key: string, event: TimelineDraftEvent, ctx: RuntimeDraftContext): boolean {
    const previous = this.drafts.get(key);
    if (!previous && !this.evictFor(event.kind)) return false;
    let text: string;
    if (event.op === "clear") {
      text = "";
    } else if (event.op === "replace") {
      text = event.text.length <= MAX_DRAFT_TEXT_CHARS
        ? event.text
        : event.text.slice(0, MAX_DRAFT_TEXT_CHARS);
    } else {
      const next = (previous?.text ?? "") + event.text;
      text = next.length <= MAX_DRAFT_TEXT_CHARS ? next : next.slice(0, MAX_DRAFT_TEXT_CHARS);
    }
    const done = event.done === true ? true : event.done === false ? false : (previous?.done ?? false);
    const startedAt = previous?.startedAt ?? event.started_at;
    const endedAt = done ? (event.ended_at ?? previous?.endedAt ?? null) : null;
    if (done && endedAt === null) {
      ctx.onWarn?.("[runtime-timeline] draft marked done without ended_at", {
        agentId: ctx.agentId,
        blockId: event.block_id,
        kind: event.kind,
        seq: event.delta_seq,
      });
    }
    this.drafts.set(key, {
      blockId: event.block_id,
      kind: event.kind,
      seq: event.delta_seq,
      text,
      startedAt,
      endedAt,
      done,
      source: event.source ?? previous?.source ?? null,
      inboundId: event.inbound_id ?? previous?.inboundId ?? null,
      isError: event.is_error ?? previous?.isError ?? null,
    });
    return true;
  }

  private drainKey(key: string, ctx: RuntimeDraftContext): void {
    const buf = this.buffers.get(key);
    if (buf === undefined) return;
    let appliedSeq = this.drafts.get(key)?.seq ?? "0";
    for (const seq of [...buf.keys()]) {
      if (compareRuntimeSeq(seq, appliedSeq) <= 0) buf.delete(seq);
    }
    for (;;) {
      const nextSeq = (BigInt(appliedSeq) + BigInt(1)).toString();
      const nextEvent = buf.get(nextSeq);
      if (nextEvent === undefined) break;
      buf.delete(nextSeq);
      if (!this.applyFrame(key, nextEvent, ctx)) break;
      appliedSeq = nextSeq;
    }
    if (buf.size === 0) this.buffers.delete(key);
  }

  private evictFor(kind: TimelineDraftKind): boolean {
    if (this.drafts.size < MAX_DRAFT_BLOCKS) return true;
    let victim: string | null = null;
    for (const [key, entry] of this.drafts) {
      if (!isPriorityDraftKind(entry.kind) && entry.done) {
        victim = key;
        break;
      }
    }
    if (victim === null) {
      for (const [key, entry] of this.drafts) {
        if (!isPriorityDraftKind(entry.kind)) {
          victim = key;
          break;
        }
      }
    }
    if (victim === null && isPriorityDraftKind(kind)) {
      const first = this.drafts.keys().next();
      victim = first.done ? null : first.value;
    }
    if (victim === null) return false;
    this.drafts.delete(victim);
    return true;
  }
}

export function computeServerClockOffsetMs(
  currentOffsetMs: number | null,
  serverNowIso: string,
  localNowMs: number,
): number | null {
  if (currentOffsetMs !== null) return currentOffsetMs;
  const serverMs = Date.parse(serverNowIso);
  return Number.isFinite(serverMs) && serverMs > 0 ? serverMs - localNowMs : null;
}

export function nextDraftRefetchDelayMs(
  lastRefetchAtMs: number,
  nowMs: number,
  minIntervalMs: number,
): number {
  return Math.max(0, minIntervalMs - (nowMs - lastRefetchAtMs));
}

export type TimelineRouteKind = "v2" | "legacy";

export interface PrewarmRosterAgent {
  readonly agent_id: AgentRow["agent_id"];
  readonly display_to_user?: AgentRow["display_to_user"];
  readonly last_active_at: AgentRow["last_active_at"];
}

export interface PrewarmRouteHooks {
  readonly onRouteDiscovered?: (agentId: number, route: TimelineRouteKind) => void;
  readonly getCachedRoute?: (agentId: number) => TimelineRouteKind | undefined;
}

function parseIsoMs(value: string | null | undefined): number {
  if (!value) return 0;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? 0 : parsed;
}

export function selectVisiblePrewarmCandidates(
  agents: readonly PrewarmRosterAgent[],
  limit: number,
): { readonly visibleIds: Set<number>; readonly candidates: number[] } {
  const visibleIds = new Set<number>();
  const visible: PrewarmRosterAgent[] = [];
  for (const agent of agents) {
    if (agent.display_to_user === false) continue;
    visibleIds.add(agent.agent_id);
    visible.push(agent);
  }
  visible.sort(
    (a, b) => parseIsoMs(b.last_active_at) - parseIsoMs(a.last_active_at) || b.agent_id - a.agent_id,
  );
  return {
    visibleIds,
    candidates: visible.slice(0, limit).map((agent) => agent.agent_id),
  };
}

export function selectLruEvictionVictim<T extends { readonly agentId: number; readonly lastAccessedAt: number }>(
  candidates: Iterable<T>,
  activeId: number | null,
  visibleAgentIds: ReadonlySet<number>,
): T | null {
  let victim: T | null = null;
  let victimHidden = false;
  for (const candidate of candidates) {
    if (candidate.agentId === activeId) continue;
    const candidateHidden = !visibleAgentIds.has(candidate.agentId);
    if (
      victim === null ||
      (candidateHidden && !victimHidden) ||
      (candidateHidden === victimHidden && candidate.lastAccessedAt < victim.lastAccessedAt)
    ) {
      victim = candidate;
      victimHidden = candidateHidden;
    }
  }
  return victim;
}
