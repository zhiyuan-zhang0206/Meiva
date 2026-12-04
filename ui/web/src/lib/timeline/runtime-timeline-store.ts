import type {
  BackendTimelineItem,
  CompactFinishedEvent,
  CompactStartedEvent,
  ErrorEvent,
  RuntimeTimelinePage,
  TimelineDraftEvent,
  TimelineDraftKind,
} from "../contracts/types";
import { resolveStreamingChat, standingHeadNoteIds } from "../fold";
import type { BufferedTimelineRow, CompactTransitionBuffer } from "../layout/compact-transition";
import { applyLiveCompactEvent, retireLiveCompact, type LiveCompact } from "./timeline-store-events";

function captureRuntimeCompactTransition(
  items: readonly BackendTimelineItem[],
  retainedIds: ReadonlySet<string>,
  previous: CompactTransitionBuffer | null,
  threadId: number,
  epoch: number,
): CompactTransitionBuffer | null {
  const headNoteIds = standingHeadNoteIds(items);
  const rows: BufferedTimelineRow[] = previous
    ? previous.rows
        .filter((row) => !retainedIds.has(row.item.item_id))
        .map((row) => ({ ...row, rank: row.rank + 1 }))
    : [];
  for (const item of items) {
    if (
      item.partial ||
      retainedIds.has(item.item_id) ||
      item.kind === "system_prompt" ||
      headNoteIds.has(item.item_id)
    ) {
      continue;
    }
    rows.push({ item, rank: 1, needsCanonicalRow: false });
  }
  if (rows.length === 0) return null;
  return { threadId, epoch, rows, oldestRealByRank: new Map(), tailReady: true };
}

type Event = RuntimeTimelinePage["items"][number];
type ItemKind = BackendTimelineItem["kind"];
type DeliveryMode = RuntimeTimelinePage["delivery_mode"];

const itemKind: Partial<Record<Event["kind"], ItemKind>> = {
  input: "inbound_chat",
  prompt: "system_prompt",
  standing_note: "system_marker",
  system_return: "system_marker",
  reply: "agent_chat",
  reasoning: "agent_reasoning",
  tool_call: "agent_code",
  tool_result: "code_output",
  attachment: "attach",
  compact: "inbound_compact_summary",
  harness_switch: "system_marker",
  history_gap: "system_marker",
};

function unavailableText(state: Event["body_state"]): string {
  if (state === "expired" || state === "withdrawn") return "status:Content is no longer available.";
  return "status:Content is temporarily unavailable.";
}

function gapText(reason: "withdrawn" | "expired" | "unrecoverable"): string {
  if (reason === "expired" || reason === "withdrawn") return "status:Content is no longer available.";
  return "status:Content is temporarily unavailable.";
}

export function compareSeq(a: string, b: string): number {
  if (a === b) return 0;
  return BigInt(a) < BigInt(b) ? -1 : 1;
}

const MAX_DRAFT_BLOCKS = 512;
const MAX_DRAFT_TEXT_CHARS = 256 * 1024;
const PRIORITY_DRAFT_KINDS = new Set<TimelineDraftKind>(["input", "reply"]);

function isUnanchoredDraftBlock(blockId: string | null): boolean {
  return blockId === null || blockId.startsWith("live_");
}

interface DraftBlock {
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

export interface RuntimeTimelineSnapshot {
  readonly items: BackendTimelineItem[];
  readonly compactBuffer: CompactTransitionBuffer | null;
  readonly streamingCode: boolean;
  readonly liveCompact: LiveCompact | null;
  readonly working: boolean;
  readonly activeTurnStartedAt: string | null;
  readonly serverClockOffsetMs: number;
  readonly ready: boolean;
  readonly hasMoreOlder: boolean;
}

function draftKey(blockId: string | null, kind: TimelineDraftKind): string {
  return `${blockId ?? "turn"}:${kind}`;
}

function draftItem(
  turn: string | null,
  draft: DraftBlock,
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

interface EphemeralErrorMarker {
  anchorSeq: string | null;
  readonly item: BackendTimelineItem;
}

function formatErrorPayload(event: ErrorEvent): string {
  const blockedError =
    event.blocked === true &&
    event.error_class !== null &&
    event.error_class !== undefined &&
    event.reason !== null &&
    event.reason !== undefined &&
    event.recovery !== null &&
    event.recovery !== undefined
      ? "Provider permanently rejected the request " +
        `(classification: ${event.error_class}; reason: ${event.reason}). ` +
        "The agent is blocked and will not retry automatically. " +
        `Recovery: ${event.recovery} Details: ${event.content}`
      : event.content;
  return `error:${blockedError}`;
}

export class RuntimeTimelineStore {
  private readonly confirmed = new Map<string, { event: Event; item: BackendTimelineItem }>();
  private readonly drafts = new Map<string, DraftBlock>();
  private readonly errorMarkers: EphemeralErrorMarker[] = [];
  private errorMarkerCounter = 0;
  private readonly fence = new Set<string | null>();
  private fenceUnanchored = false;
  private fenceComplete = false;
  private fenceCursor: string | null = null;
  private head = "0";
  private epoch = 0;
  private turn: string | null = null;
  private activeTurnStartedAtValue: string | null = null;
  private clockOffsetMs: number | null = null;
  private rendered: BackendTimelineItem[] = [];
  private buffer: CompactTransitionBuffer | null = null;
  private compactEpoch = 0;
  private compactPending = false;
  private activeCompact: LiveCompact | null = null;
  private streamingCodeActive = false;
  private currentSnapshot: RuntimeTimelineSnapshot = {
    items: [],
    compactBuffer: null,
    streamingCode: false,
    liveCompact: null,
    working: false,
    activeTurnStartedAt: null,
    serverClockOffsetMs: 0,
    ready: false,
    hasMoreOlder: false,
  };
  private sequence = "0";
  private context: string | null = null;
  private older: string | null = null;
  private deliveryMode: DeliveryMode = "prefix";
  private readonly listeners = new Set<() => void>();

  constructor(readonly agentId: number) {}

  get contextId() { return this.context; }
  get scan() { return this.sequence; }
  get target() { return this.head; }
  olderBefore() { return this.older; }
  get nextFence() { return this.fenceCursor; }
  get working() { return this.turn !== null; }
  get activeTurnStartedAt() { return this.activeTurnStartedAtValue; }
  get serverClockOffsetMs() { return this.clockOffsetMs ?? 0; }
  get streamingCode() { return this.streamingCodeActive; }
  get compactBuffer() { return this.buffer; }
  get liveCompact() { return this.activeCompact; }

  readonly items = (): BackendTimelineItem[] => this.rendered;
  readonly snapshot = (): RuntimeTimelineSnapshot => this.currentSnapshot;

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  observeHead(head: string): void {
    if (compareSeq(head, this.head) > 0) this.head = head;
  }

  noteCompactDone(): void {
    this.compactPending = true;
  }

  applyCompactEvent(event: CompactStartedEvent | CompactFinishedEvent): void {
    if (event.agent_id !== this.agentId) return;
    const next = applyLiveCompactEvent(this.activeCompact, event);
    if (next === this.activeCompact) return;
    this.activeCompact = next;
    this.publish();
  }

  applyErrorEvent(event: ErrorEvent, nowMs: number): void {
    if (event.agent_id !== this.agentId) return;
    const iso = new Date(nowMs).toISOString();
    const baseId = `_marker.${iso}`;
    const duplicate = this.errorMarkers.some((entry) => entry.item.item_id === baseId);
    this.errorMarkerCounter += 1;
    const itemId = duplicate ? `${baseId}.${this.errorMarkerCounter}` : baseId;
    let anchorSeq: string | null = compareSeq(this.head, "0") > 0 ? this.head : null;
    for (const { event: confirmed } of this.confirmed.values()) {
      if (anchorSeq === null || compareSeq(confirmed.seq, anchorSeq) > 0) {
        anchorSeq = confirmed.seq;
      }
    }
    this.errorMarkers.push({
      anchorSeq,
      item: {
        item_id: itemId,
        kind: "system_marker",
        source: null,
        payload: formatErrorPayload(event),
        created_at: iso,
        inbound_id: null,
        show_timestamp: true,
      },
    });
    this.drafts.clear();
    this.publish();
  }

  acceptPage(
    page: RuntimeTimelinePage,
    kind: "tail" | "after" | "older" | "around" | "hydrate",
    nowMs?: number,
  ): boolean {
    if (page.reset_window) return false;
    const newWindow = kind === "tail";
    if (!newWindow && this.context !== page.active_context_id) return false;
    this.observeServerNow(page.server_now, nowMs);
    if (newWindow) {
      this.captureCompactedWindow(page);
      this.confirmed.clear();
      this.drafts.clear();
      this.fenceUnanchored = false;
      this.fenceComplete = false;
      this.fenceCursor = null;
    }
    if (newWindow || kind === "after") this.applyHead(page);
    if (newWindow || kind === "older") this.older = page.older_before_seq;
    for (const event of page.items) {
      if (event.agent_id !== this.agentId) continue;
      const item = this.itemFor(event, page.quote_eligible.includes(event.seq));
      if (item === null) continue;
      if (kind === "hydrate" && !this.confirmed.has(event.source_key)) continue;
      const prior = this.confirmed.get(event.source_key);
      if (kind !== "after" && prior?.event.body_state === "available" && event.body_state !== "available") continue;
      this.confirmed.set(event.source_key, { event, item });
    }
    if (newWindow || kind === "after") {
      this.retireConfirmedInputDrafts();
      this.hydrateActiveDrafts(page);
    }
    if (this.buffer !== null && (kind === "older" || kind === "around")) {
      const remaining = this.buffer.rows.filter((row) => !this.confirmed.has(row.item.item_id));
      this.buffer = remaining.length > 0 ? { ...this.buffer, rows: remaining } : null;
    }
    this.activeCompact = retireLiveCompact(
      this.activeCompact,
      Array.from(this.confirmed.values(), ({ item }) => item),
    );
    if (kind === "after" && compareSeq(this.sequence, "0") > 0) {
      for (const marker of this.errorMarkers) {
        marker.anchorSeq ??= this.sequence;
      }
    }
    this.publish();
    return true;
  }

  applyFence(page: RuntimeTimelinePage): boolean {
    if (this.context !== page.active_context_id || this.turn !== page.active_turn_id) return false;
    for (const block of page.fence) {
      this.fenceUnanchored = true;
      this.fence.add(null);
      this.fence.add(block);
      for (const [key, entry] of this.drafts) {
        if (isUnanchoredDraftBlock(entry.blockId) || entry.blockId === block) {
          this.drafts.delete(key);
        }
      }
    }
    this.fenceComplete = page.fence_after_seq === null;
    this.fenceCursor = page.fence_after_seq;
    this.publish();
    return true;
  }

  clearDrafts(): void {
    this.drafts.clear();
    this.fenceUnanchored = false;
    this.fenceComplete = false;
    this.fenceCursor = null;
    this.publish();
  }

  draft(event: TimelineDraftEvent): "applied" | "gap" | "ignored" {
    if (
      !this.fenceComplete ||
      compareSeq(this.sequence, this.head) < 0 ||
      event.agent_id !== this.agentId ||
      event.context_id !== this.context ||
      event.epoch !== this.epoch ||
      event.turn_id !== this.turn ||
      this.isBlockFenced(event.block_id)
    ) {
      return "ignored";
    }
    if (event.kind === "input" && event.inbound_id != null && this.hasConfirmedInbound(event.inbound_id)) {
      return "ignored";
    }
    const key = draftKey(event.block_id, event.kind);
    const previous = this.drafts.get(key);
    if (previous && compareSeq(event.delta_seq, previous.seq) <= 0) return "ignored";
    const contiguous = BigInt(event.delta_seq) === BigInt(previous?.seq ?? "0") + BigInt(1);
    if (!contiguous && event.op === "append") {
      return "gap";
    }
    if (!previous && !this.evictDraftFor(event.kind)) return "ignored";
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
    this.publish();
    return "applied";
  }

  pending(): string[] {
    return Array.from(this.confirmed.values())
      .filter(({ event }) => ["offline", "timeout", "budget_exhausted", "revision_pending"].includes(event.body_state))
      .map(({ event }) => event.seq).sort(compareSeq);
  }

  private captureCompactedWindow(page: RuntimeTimelinePage): void {
    const contextChanged = this.context !== null && this.context !== page.active_context_id;
    const sameEpoch = this.epoch === page.active_epoch;
    const isCompaction = contextChanged && sameEpoch
      && (this.compactPending || page.items.some((event) => event.kind === "compact"));
    this.compactPending = false;
    if (!isCompaction) {
      if (contextChanged) this.buffer = null;
      return;
    }
    const previousItems = Array.from(this.confirmed.values())
      .sort((a, b) => compareSeq(a.event.seq, b.event.seq))
      .map(({ item }) => item);
    const retainedIds = new Set(page.items.map((event) => event.source_key));
    this.compactEpoch += 1;
    this.buffer = captureRuntimeCompactTransition(
      previousItems,
      retainedIds,
      this.buffer,
      this.agentId,
      this.compactEpoch,
    );
  }

  private evictDraftFor(kind: TimelineDraftKind): boolean {
    if (this.drafts.size < MAX_DRAFT_BLOCKS) return true;
    let victim: string | null = null;
    for (const [key, entry] of this.drafts) {
      if (!PRIORITY_DRAFT_KINDS.has(entry.kind) && entry.done) {
        victim = key;
        break;
      }
    }
    if (victim === null) {
      for (const [key, entry] of this.drafts) {
        if (!PRIORITY_DRAFT_KINDS.has(entry.kind)) {
          victim = key;
          break;
        }
      }
    }
    if (victim === null && PRIORITY_DRAFT_KINDS.has(kind)) {
      for (const [key, entry] of this.drafts) {
        if (entry.done) {
          victim = key;
          break;
        }
      }
      victim ??= this.drafts.keys().next().value ?? null;
    }
    if (victim === null) return false;
    this.drafts.delete(victim);
    return true;
  }

  private isBlockFenced(blockId: string | null): boolean {
    return this.fence.has(blockId) || (this.fenceUnanchored && isUnanchoredDraftBlock(blockId));
  }

  private hasConfirmedInbound(inboundId: number): boolean {
    for (const { item } of this.confirmed.values()) {
      if (item.kind === "inbound_chat" && item.inbound_id === inboundId) return true;
    }
    return false;
  }

  private retireConfirmedInputDrafts(): void {
    for (const [key, entry] of this.drafts) {
      if (entry.kind === "input" && entry.inboundId !== null && this.hasConfirmedInbound(entry.inboundId)) {
        this.drafts.delete(key);
      }
    }
  }

  private observeServerNow(serverNow: string | undefined, nowMs: number | undefined): void {
    if (this.clockOffsetMs !== null || !serverNow || nowMs === undefined) return;
    const serverMs = Date.parse(serverNow);
    if (!Number.isFinite(serverMs) || serverMs <= 0) return;
    this.clockOffsetMs = serverMs - nowMs;
  }

  private hydrateActiveDrafts(page: RuntimeTimelinePage): void {
    const blocks = page.active_drafts;
    if (!blocks || blocks.length === 0 || this.turn === null || page.active_turn_id !== this.turn) {
      return;
    }
    for (const block of blocks) {
      if (block.turn_id !== this.turn) continue;
      const blockId = block.block_id ?? null;
      if (this.isBlockFenced(blockId)) continue;
      if (block.kind === "input" && block.inbound_id != null && this.hasConfirmedInbound(block.inbound_id)) {
        continue;
      }
      const key = draftKey(blockId, block.kind);
      const existing = this.drafts.get(key);
      if (existing && compareSeq(block.delta_seq, existing.seq) <= 0) continue;
      if (!existing && !this.evictDraftFor(block.kind)) continue;
      const done = block.done;
      this.drafts.set(key, {
        blockId,
        kind: block.kind,
        seq: block.delta_seq,
        text: block.text,
        startedAt: block.started_at,
        endedAt: done ? (block.ended_at ?? null) : null,
        done,
        source: block.source ?? existing?.source ?? null,
        inboundId: block.inbound_id ?? existing?.inboundId ?? null,
        isError: block.is_error ?? existing?.isError ?? null,
      });
    }
  }

  private applyHead(page: RuntimeTimelinePage): void {
    if (this.turn !== page.active_turn_id || this.context !== page.active_context_id || this.epoch !== page.active_epoch) {
      this.drafts.clear();
      this.fence.clear();
      this.fenceUnanchored = false;
      if (this.activeCompact?.compactId.startsWith("external:")) {
        this.activeCompact = null;
      }
    }
    this.context = page.active_context_id;
    this.epoch = page.active_epoch;
    this.turn = page.active_turn_id;
    this.activeTurnStartedAtValue = page.active_turn_id !== null ? page.active_turn_started_at : null;
    this.deliveryMode = page.delivery_mode;
    this.sequence = page.scanned_through;
    this.observeHead(page.head_seq);
    this.applyFence(page);
  }

  private itemFor(event: Event, quoteEligible: boolean): BackendTimelineItem | null {
    const mappedKind = itemKind[event.kind];
    if (mappedKind === undefined) return null;
    const locator = `runtime:v2:${event.seq}`;
    const base: {
      item_id: string;
      source: string | null;
      inbound_id: number | null;
      created_at: string | null;
      started_at: string;
      ended_at: string;
      runtimeSeq: string;
      runtimeQuoteEligible: boolean;
      reading_locator: string;
    } = {
      item_id: event.source_key,
      source: null,
      inbound_id: null,
      created_at: event.ended_at,
      started_at: event.started_at,
      ended_at: event.ended_at,
      runtimeSeq: event.seq,
      runtimeQuoteEligible: quoteEligible,
      reading_locator: locator,
    };
    if (event.body_state === "available" && event.body) {
      switch (event.body.type) {
        case "input":
          return {
            ...base,
            kind: "inbound_chat",
            payload: event.body.text,
            source: event.body.source ?? null,
            inbound_id: event.body.inbound_id ?? null,
            created_at: event.body.created_at ?? event.ended_at,
            quote: event.body.quote ?? null,
            images: event.body.images ?? null,
            image_dimensions: event.body.image_dimensions ?? null,
            files: event.body.files ?? null,
            show_timestamp: true,
          };
        case "reply":
          return {
            ...base,
            kind: "agent_chat",
            payload: event.body.text,
            created_at: event.body.created_at ?? event.ended_at,
            user_facing: event.body.user_facing,
            publication_key: event.body.publication_key ?? null,
            activity_pending: event.body.activity_pending ?? null,
            show_timestamp: true,
          };
        case "reasoning":
          return {
            ...base,
            kind: "agent_reasoning",
            payload: event.body.text,
            created_at: event.body.created_at ?? event.ended_at,
            reasoning_tokens: event.body.reasoning_tokens ?? null,
            show_timestamp: true,
          };
        case "tool_call":
          return {
            ...base,
            kind: "agent_code",
            payload: event.body.text,
            source: event.body.source ?? null,
            created_at: event.body.created_at ?? event.ended_at,
            activity_pending: event.body.activity_pending ?? null,
            sdk_calls: event.body.sdk_calls ?? null,
            show_timestamp: true,
          };
        case "tool_result":
          return {
            ...base,
            kind: "code_output",
            payload: event.body.text,
            created_at: event.body.created_at ?? event.ended_at,
            show_timestamp: true,
          };
        case "attachment":
          return {
            ...base,
            kind: "attach",
            payload: event.body.text,
            created_at: event.body.created_at ?? event.ended_at,
            images: event.body.images ?? null,
            image_dimensions: event.body.image_dimensions ?? null,
            image_captions: event.body.image_captions ?? null,
            files: event.body.files ?? null,
            show_timestamp: true,
          };
        case "compact":
          return {
            ...base,
            kind: event.body.compact_kind === "request" ? "inbound_compact_request" : "inbound_compact_summary",
            payload: event.body.text,
            created_at: event.body.created_at ?? event.ended_at,
            compact_id: event.body.compact_id ?? null,
            show_timestamp: true,
          };
        case "text":
          return {
            ...base,
            kind: mappedKind,
            payload: event.body.text,
            source: event.body.source ?? (event.kind === "harness_switch" ? "harness_switch" : null),
            created_at: event.body.created_at ?? event.ended_at,
            show_timestamp: event.kind === "prompt" ? false : event.body.show_timestamp,
            user_facing: mappedKind === "agent_chat",
          };
        case "history_gap":
          return {
            ...base,
            kind: "system_marker",
            show_timestamp: false,
            payload: gapText(event.body.reason),
            runtimeQuoteEligible: undefined,
          };
      }
    }
    return {
      item_id: event.source_key, source: null, inbound_id: null, created_at: null,
      started_at: event.started_at, ended_at: event.ended_at,
      kind: "system_marker", show_timestamp: false, payload: unavailableText(event.body_state), runtimeSeq: event.seq, reading_locator: locator,
    };
  }

  private publish(): void {
    const sortedConfirmed = Array.from(this.confirmed.values()).sort((a, b) =>
      compareSeq(a.event.seq, b.event.seq),
    );
    if (this.errorMarkers.length === 0) {
      this.rendered = sortedConfirmed.map(({ item }) => item);
    } else {
      const merged: BackendTimelineItem[] = [];
      let markerIndex = 0;
      for (let i = 0; i < sortedConfirmed.length; i += 1) {
        const current = sortedConfirmed[i];
        merged.push(current.item);
        const nextSeq = i + 1 < sortedConfirmed.length ? sortedConfirmed[i + 1].event.seq : null;
        while (markerIndex < this.errorMarkers.length) {
          const marker = this.errorMarkers[markerIndex];
          if (marker.anchorSeq === null) break;
          if (compareSeq(marker.anchorSeq, current.event.seq) < 0) break;
          if (nextSeq !== null && compareSeq(marker.anchorSeq, nextSeq) >= 0) break;
          merged.push(marker.item);
          markerIndex += 1;
        }
      }
      while (markerIndex < this.errorMarkers.length) {
        merged.push(this.errorMarkers[markerIndex].item);
        markerIndex += 1;
      }
      this.rendered = merged;
    }
    for (const draft of this.drafts.values()) {
      const item = draftItem(this.turn, draft, this.deliveryMode);
      if (item !== null) this.rendered.push(item);
    }
    const last = this.rendered.at(-1);
    this.streamingCodeActive = last?.kind === "agent_code" && last.partial === true;
    this.currentSnapshot = {
      items: this.rendered,
      compactBuffer: this.buffer,
      streamingCode: this.streamingCodeActive,
      liveCompact: this.activeCompact,
      working: this.turn !== null,
      activeTurnStartedAt: this.activeTurnStartedAtValue,
      serverClockOffsetMs: this.clockOffsetMs ?? 0,
      ready: this.context !== null,
      hasMoreOlder: this.older !== null,
    };
    for (const listener of this.listeners) listener();
  }
}
