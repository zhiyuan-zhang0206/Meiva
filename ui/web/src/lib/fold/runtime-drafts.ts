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
const MAX_BUFFERED_DRAFT_FRAMES = 512;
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
  readonly browserSendId: string | null;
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
  readonly hasConfirmedBlock?: (blockId: string, kind: TimelineDraftKind) => boolean;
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
        browser_send_id: draft.browserSendId,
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

type DraftTurn = Pick<TimelineDraftEvent, "epoch" | "context_id" | "turn_id">;
type DraftScope = DraftTurn & Pick<TimelineDraftEvent, "block_id" | "kind" | "inbound_id">;

interface DraftGap {
  readonly scope: DraftScope;
  readonly frames: Map<string, TimelineDraftEvent>;
  throughSeq: string;
  missedPages: number;
}

function belongsToDraftTurn(scope: DraftTurn, ctx: RuntimeDraftContext): boolean {
  return scope.epoch === ctx.epoch && scope.context_id === ctx.context && scope.turn_id === ctx.turn;
}

function gapKey(scope: DraftScope): string {
  return JSON.stringify([scope.epoch, scope.context_id, scope.turn_id, scope.block_id, scope.kind]);
}

export class RuntimeDraftBook {
  private readonly drafts = new Map<string, RuntimeDraftBlock>();
  private readonly gaps = new Map<string, DraftGap>();
  private bufferedFrames = 0;
  private overflowTurn: DraftTurn | null = null;
  private snapshotProgress = 0;

  values(): IterableIterator<RuntimeDraftBlock> {
    return this.drafts.values();
  }

  hasDrafts(): boolean {
    return this.drafts.size > 0;
  }

  hasUnresolvedGap(): boolean {
    return this.gaps.size > 0 || this.overflowTurn !== null;
  }

  get snapshotRevision(): number {
    return this.snapshotProgress;
  }

  clearAll(): void {
    this.drafts.clear();
    this.gaps.clear();
    this.bufferedFrames = 0;
    this.overflowTurn = null;
  }

  clearTurnState(ctx: RuntimeDraftContext): void {
    this.drafts.clear();
    for (const [key, gap] of this.gaps) {
      if (belongsToDraftTurn(gap.scope, ctx)) this.deleteGap(key, gap);
    }
    if (this.overflowTurn && belongsToDraftTurn(this.overflowTurn, ctx)) this.overflowTurn = null;
  }

  deleteFenced(block: string | null, ctx: RuntimeDraftContext): void {
    for (const [key, entry] of this.drafts) {
      if (isUnanchoredRuntimeDraftBlock(entry.blockId) || entry.blockId === block) {
        this.drafts.delete(key);
      }
    }
    for (const [key, gap] of this.gaps) {
      if (belongsToDraftTurn(gap.scope, ctx) &&
          (isUnanchoredRuntimeDraftBlock(gap.scope.block_id) || gap.scope.block_id === block)) {
        this.deleteGap(key, gap);
      }
    }
  }

  retireConfirmedInputs(ctx: RuntimeDraftContext): void {
    for (const [key, entry] of this.drafts) {
      if (entry.kind === "input" && entry.inboundId !== null && ctx.hasConfirmedInbound(entry.inboundId)) {
        this.drafts.delete(key);
      }
    }
    for (const [key, gap] of this.gaps) {
      if (belongsToDraftTurn(gap.scope, ctx) && gap.scope.kind === "input" &&
          gap.scope.inbound_id != null && ctx.hasConfirmedInbound(gap.scope.inbound_id)) {
        this.deleteGap(key, gap);
      }
    }
  }

  retireConfirmedBlocks(ctx: RuntimeDraftContext): void {
    const hasConfirmed = ctx.hasConfirmedBlock;
    if (!hasConfirmed) return;
    for (const [key, entry] of this.drafts) {
      if (entry.blockId !== null && hasConfirmed(entry.blockId, entry.kind)) {
        this.drafts.delete(key);
      }
    }
    for (const [key, gap] of this.gaps) {
      if (
        belongsToDraftTurn(gap.scope, ctx) &&
        gap.scope.block_id !== null &&
        hasConfirmed(gap.scope.block_id, gap.scope.kind)
      ) {
        this.deleteGap(key, gap);
      }
    }
  }

  ingest(event: TimelineDraftEvent, ctx: RuntimeDraftContext): "applied" | "buffered" | "ignored" {
    if (event.agent_id !== ctx.agentId || event.epoch < ctx.epoch) return "ignored";
    if (!belongsToDraftTurn(event, ctx)) {
      this.bufferFrame(event);
      return "buffered";
    }
    if (ctx.isBlockFenced(event.block_id)) return "ignored";
    if (event.block_id !== null && ctx.hasConfirmedBlock?.(event.block_id, event.kind)) {
      return "ignored";
    }
    if (event.kind === "input" && event.inbound_id != null && ctx.hasConfirmedInbound(event.inbound_id)) {
      return "ignored";
    }
    const key = draftKey(event.block_id, event.kind);
    const appliedSeq = this.drafts.get(key)?.seq ?? "0";
    if (compareRuntimeSeq(event.delta_seq, appliedSeq) <= 0) return "ignored";
    const nextExpected = (BigInt(appliedSeq) + BigInt(1)).toString();
    if (ctx.readyForLive && event.delta_seq === nextExpected && this.applyFrame(key, event, ctx)) {
      const id = gapKey(event);
      const gap = this.gaps.get(id);
      if (gap !== undefined) this.drainGap(id, gap, ctx);
      return "applied";
    }
    this.bufferFrame(event);
    return "buffered";
  }

  hydrateSnapshot(blocks: readonly ActiveDraftBlock[] | undefined, ctx: RuntimeDraftContext): void {
    if (!blocks || ctx.turn === null || ctx.context === null) return;
    for (const block of blocks) {
      if (block.turn_id !== ctx.turn) continue;
      const blockId = block.block_id ?? null;
      if (ctx.isBlockFenced(blockId)) continue;
      if (blockId !== null && ctx.hasConfirmedBlock?.(blockId, block.kind)) continue;
      if (block.kind === "input" && block.inbound_id != null && ctx.hasConfirmedInbound(block.inbound_id)) {
        continue;
      }
      const key = draftKey(blockId, block.kind);
      const existing = this.drafts.get(key);
      if (existing && compareRuntimeSeq(block.delta_seq, existing.seq) < 0) continue;
      if (!existing && !this.evictFor(block.kind)) continue;
      const id = gapKey({
        epoch: ctx.epoch, context_id: ctx.context, turn_id: ctx.turn, block_id: blockId, kind: block.kind,
      });
      if (this.gaps.has(id) && compareRuntimeSeq(block.delta_seq, existing?.seq ?? "0") > 0) {
        this.snapshotProgress += 1;
      }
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
        browserSendId: block.browser_send_id ?? existing?.browserSendId ?? null,
        isError: block.is_error ?? existing?.isError ?? null,
      });
    }
  }

  replayBuffers(ctx: RuntimeDraftContext): void {
    for (const [id, gap] of this.gaps) {
      if (belongsToDraftTurn(gap.scope, ctx)) {
        if (
          ctx.isBlockFenced(gap.scope.block_id) ||
          (gap.scope.block_id !== null && ctx.hasConfirmedBlock?.(gap.scope.block_id, gap.scope.kind))
        ) {
          this.deleteGap(id, gap);
        } else {
          this.drainGap(id, gap, ctx);
        }
      } else {
        gap.missedPages += 1;
        if (gap.scope.epoch < ctx.epoch || gap.missedPages >= MAX_PENDING_STALE_POLLS) {
          this.deleteGap(id, gap);
        }
      }
    }
  }

  private deleteGap(id: string, gap: DraftGap): void {
    this.bufferedFrames -= gap.frames.size;
    this.gaps.delete(id);
  }

  private bufferFrame(event: TimelineDraftEvent): void {
    const id = gapKey(event);
    let gap = this.gaps.get(id);
    if (gap === undefined) {
      const { epoch, context_id, turn_id, block_id, kind, inbound_id } = event;
      if (this.gaps.size >= MAX_DRAFT_BLOCKS) {
        this.overflowTurn = { epoch, context_id, turn_id };
        return;
      }
      gap = {
        scope: { epoch, context_id, turn_id, block_id, kind, inbound_id },
        throughSeq: event.delta_seq,
        frames: new Map(),
        missedPages: 0,
      };
      this.gaps.set(id, gap);
    }
    if (compareRuntimeSeq(event.delta_seq, gap.throughSeq) > 0) gap.throughSeq = event.delta_seq;
    if (!gap.frames.has(event.delta_seq) && this.bufferedFrames < MAX_BUFFERED_DRAFT_FRAMES) {
      gap.frames.set(event.delta_seq, event);
      this.bufferedFrames += 1;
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
      browserSendId: event.browser_send_id ?? previous?.browserSendId ?? null,
      isError: event.is_error ?? previous?.isError ?? null,
    });
    return true;
  }

  private drainGap(id: string, gap: DraftGap, ctx: RuntimeDraftContext): void {
    const key = draftKey(gap.scope.block_id, gap.scope.kind);
    let appliedSeq = this.drafts.get(key)?.seq ?? "0";
    for (const seq of gap.frames.keys()) {
      if (compareRuntimeSeq(seq, appliedSeq) <= 0) {
        gap.frames.delete(seq);
        this.bufferedFrames -= 1;
      }
    }
    while (ctx.readyForLive) {
      const nextSeq = (BigInt(appliedSeq) + BigInt(1)).toString();
      const nextEvent = gap.frames.get(nextSeq);
      if (nextEvent === undefined || !this.applyFrame(key, nextEvent, ctx)) break;
      gap.frames.delete(nextSeq);
      this.bufferedFrames -= 1;
      appliedSeq = nextSeq;
    }
    if (compareRuntimeSeq(appliedSeq, gap.throughSeq) >= 0) this.deleteGap(id, gap);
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

export interface RuntimeTimelinePoolOptions {
  readonly maxRetainedStores?: number;
  readonly maxPrewarmVisible?: number;
  readonly prewarmConcurrency?: number;
  readonly backgroundSyncConcurrency?: number;
  readonly catchUpRetryMs?: number;
  readonly draftRefetchMinIntervalMs?: number;
  readonly draftRefetchMaxIntervalMs?: number;
}

export function runtimeTimelinePoolConfig(
  options: RuntimeTimelinePoolOptions,
): Required<RuntimeTimelinePoolOptions> {
  const draftRefetchMinIntervalMs = Math.max(1, options.draftRefetchMinIntervalMs ?? 500);
  return {
    maxRetainedStores: Math.max(1, options.maxRetainedStores ?? 64),
    maxPrewarmVisible: Math.max(0, options.maxPrewarmVisible ?? 32),
    prewarmConcurrency: Math.max(1, options.prewarmConcurrency ?? 2),
    backgroundSyncConcurrency: Math.max(1, options.backgroundSyncConcurrency ?? 2),
    catchUpRetryMs: Math.max(0, options.catchUpRetryMs ?? 2_000),
    draftRefetchMinIntervalMs,
    draftRefetchMaxIntervalMs: Math.max(draftRefetchMinIntervalMs, options.draftRefetchMaxIntervalMs ?? 8_000),
  };
}


export interface PrewarmRosterAgent {
  readonly agent_id: AgentRow["agent_id"];
  readonly display_to_user?: AgentRow["display_to_user"];
  readonly last_active_at: AgentRow["last_active_at"];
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
