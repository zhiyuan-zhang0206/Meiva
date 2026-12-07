import type {
  BackendTimelineItem,
  CompactFinishedEvent,
  CompactStartedEvent,
  ErrorEvent,
  RuntimeTimelinePage,
  TimelineDraftEvent,
} from "../contracts/types";
import {
  projectRuntimeDraftItem,
  RuntimeDraftBook,
  standingHeadNoteIds,
  type RuntimeDraftContext,
} from "../fold";
import type { BufferedTimelineRow, CompactTransitionBuffer } from "../layout/compact-transition";
import { mayBeMarkdownMetadata } from "../markdown/streaming-repair";
import { applyLiveCompactEvent, retireLiveCompact, type LiveCompact } from "./live-compact";
import { appendBeforePickup, canAnchorReply, instant, isTimedWork, restorePrePickupOrder, sameObservedReply } from "./work-display-order";
import {
  displayScope, displayTurn, emptySpan, firstObservedWorkAfter, matchingPickupTurn, rememberDisplayFact,
  type DisplayTurnSpan, type ObservedWorkStart, type PickupBoundary,
} from "./work-observations";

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

function isPickup(event: Event, input: { source?: string | null; inbound_id?: number | null }): boolean {
  return event.provenance === "inbound" &&
    event.turn_id === null && input.source === "user" && input.inbound_id != null &&
    event.started_at !== null && event.started_at === event.ended_at &&
    event.source_identity?.message_id == null;
}

export interface RuntimeTimelineSnapshot {
  readonly items: BackendTimelineItem[];
  readonly compactBuffer: CompactTransitionBuffer | null;
  readonly streamingCode: boolean;
  readonly liveCompact: LiveCompact | null;
  readonly working: boolean;
  readonly activeTurnStartedAt: string | null;
  readonly ready: boolean;
  readonly historyUnmigrated: boolean;
  readonly hasMoreOlder: boolean;
}

function visibleConfirmedItems(rows: { event: Event; item: BackendTimelineItem }[]) {
  const displayed = new Set<number>();
  return rows.filter(({ item }) => {
    const id = item.inbound_id;
    if (item.kind !== "inbound_chat" || id === null) return true;
    if (displayed.has(id)) return false;
    displayed.add(id);
    return true;
  });
}

export const EMPTY_RUNTIME_SNAPSHOT: RuntimeTimelineSnapshot = {
  items: [],
  compactBuffer: null,
  streamingCode: false,
  liveCompact: null,
  working: false,
  activeTurnStartedAt: null,
  ready: false,
  historyUnmigrated: false,
  hasMoreOlder: false,
};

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
  private readonly draftBook = new RuntimeDraftBook();
  private readonly displayOpenings = new Map<string, { started: number; seq: string | null }>();
  private readonly draftBlocks = new Map<string, string>();
  private readonly observedWork = new Map<string, ObservedWorkStart>();
  private readonly observedReplyRevisions = new Map<string, { revision: number; text: string }>();
  private observationRevision = 0;
  private readonly replyWitnesses = new Map<string, {
    turn: string;
    blocks: Map<string, { nextWork: string | null; text: string }>;
  }>();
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
  private rendered: BackendTimelineItem[] = [];
  private buffer: CompactTransitionBuffer | null = null;
  private compactEpoch = 0;
  private compactPending = false;
  private activeCompact: LiveCompact | null = null;
  private streamingCodeActive = false;
  private acceptedPage = false;
  private currentSnapshot = EMPTY_RUNTIME_SNAPSHOT;
  private sequence = "0";
  private context: string | null = null;
  private older: string | null = null;
  private deliveryMode: DeliveryMode = "prefix";
  private readonly listeners = new Set<() => void>();

  constructor(
    readonly agentId: number,
    private readonly onWarn: (message: string, meta?: Record<string, unknown>) => void = (
      message,
      meta,
    ) => console.warn(message, meta),
    private readonly classifyMarkdownMetadata?: (content: string) => boolean | undefined,
  ) {}

  get contextId() { return this.context; }
  get scan() { return this.sequence; }
  get target() { return this.head; }
  olderBefore() { return this.older; }
  get nextFence() { return this.fenceCursor; }
  get working() { return this.turn !== null; }
  get draftSnapshotRevision() { return this.draftBook.snapshotRevision; }
  get activeTurnStartedAt() { return this.activeTurnStartedAtValue; }
  get streamingCode() { return this.streamingCodeActive; }
  get compactBuffer() { return this.buffer; }
  get liveCompact() { return this.activeCompact; }

  hasDrafts(): boolean { return this.draftBook.hasDrafts(); }
  hasUnresolvedDraftGap(): boolean { return this.draftBook.hasUnresolvedGap(); }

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
    this.draftBook.clearAll();
    this.publish();
  }

  acceptPage(
    page: RuntimeTimelinePage,
    kind: "tail" | "after" | "older" | "around" | "hydrate",
  ): boolean {
    if (page.reset_window) return false;
    const newWindow = kind === "tail";
    if (!newWindow && this.context !== page.active_context_id) return false;
    this.rememberPickupReplies(page);
    this.rememberTurnOpenings(page, newWindow || kind === "after");
    if (newWindow) {
      this.acceptedPage = true;
      this.captureCompactedWindow(page);
      this.confirmed.clear();
      this.fence.clear();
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
      if (
        event.body_state === "available" &&
        prior?.event.body_state !== "available" &&
        event.started_at != null && event.ended_at == null &&
        (event.kind === "reasoning" || event.kind === "tool_call" || event.kind === "tool_result")
      ) {
        this.onWarn("[runtime-timeline] completed work item missing ended_at", {
          agentId: this.agentId, itemId: item.item_id, kind: item.kind,
        });
      }
      this.confirmed.set(event.source_key, { event, item });
    }
    if (newWindow || kind === "after") {
      const ctx = this.draftContext();
      this.draftBook.retireConfirmedInputs(ctx);
      this.draftBook.retireConfirmedBlocks(ctx);
      this.draftBook.hydrateSnapshot(page.active_drafts, ctx);
      this.draftBook.replayBuffers(ctx);
    } else if (page.items.length > 0) {
      this.draftBook.retireConfirmedBlocks(this.draftContext());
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
    this.updateFence(page);
    this.draftBook.replayBuffers(this.draftContext());
    this.publish();
    return true;
  }

  private updateFence(page: RuntimeTimelinePage): void {
    const ctx = this.draftContext();
    for (const block of page.fence) {
      this.fenceUnanchored = true;
      this.fence.add(null);
      this.fence.add(block);
      this.draftBook.deleteFenced(block, ctx);
    }
    this.fenceComplete = page.fence_after_seq === null;
    this.fenceCursor = page.fence_after_seq;
  }

  draft(event: TimelineDraftEvent): "applied" | "buffered" | "ignored" {
    const outcome = this.draftBook.ingest(event, this.draftContext());
    if (outcome === "applied") this.publish();
    return outcome;
  }

  pending(): string[] {
    return Array.from(this.confirmed.values())
      .filter(({ event }) => ["offline", "timeout", "budget_exhausted", "revision_pending"].includes(event.body_state))
      .map(({ event }) => event.seq).sort(compareSeq);
  }

  private draftContext(): RuntimeDraftContext {
    return {
      agentId: this.agentId,
      epoch: this.epoch,
      context: this.context,
      turn: this.turn,
      readyForLive: this.fenceComplete && compareSeq(this.sequence, this.head) >= 0,
      isBlockFenced: (blockId) => this.isBlockFenced(blockId),
      hasConfirmedInbound: (inboundId) => this.hasConfirmedInbound(inboundId),
      hasConfirmedBlock: (blockId, kind) => this.hasConfirmedBlock(blockId, kind),
      onWarn: this.onWarn,
    };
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
    const previousItems = this.placeLateWork(this.orderedConfirmed().map(({ item }) => item));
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

  private isBlockFenced(blockId: string | null): boolean {
    return this.fence.has(blockId) || (this.fenceUnanchored && (blockId === null || blockId.startsWith("live_")));
  }

  private hasConfirmedInbound(inboundId: number): boolean {
    for (const { item } of this.confirmed.values()) {
      if (item.kind === "inbound_chat" && item.inbound_id === inboundId) return true;
    }
    return false;
  }

  private hasConfirmedBlock(blockId: string, kind: TimelineDraftEvent["kind"]): boolean {
    for (const { event } of this.confirmed.values()) {
      if (event.block_id === blockId && event.kind === kind &&
          event.epoch === this.epoch && event.context_id === this.context) return true;
    }
    return false;
  }

  private applyHead(page: RuntimeTimelinePage): void {
    if (this.turn !== page.active_turn_id || this.context !== page.active_context_id || this.epoch !== page.active_epoch) {
      this.draftBook.clearTurnState(this.draftContext());
      this.fence.clear();
      this.fenceUnanchored = false;
      if (this.activeCompact?.compactId.startsWith("external:")) {
        this.activeCompact = null;
      }
    }
    this.context = page.active_context_id;
    this.epoch = page.active_epoch ?? 0;
    this.turn = page.active_turn_id;
    this.activeTurnStartedAtValue = page.active_turn_id !== null ? page.active_turn_started_at : null;
    this.deliveryMode = page.delivery_mode;
    this.sequence = page.scanned_through;
    this.observeHead(page.head_seq);
    this.updateFence(page);
  }

  private itemFor(event: Event, quoteEligible: boolean): BackendTimelineItem | null {
    const kind = event.kind;
    const locator = `runtime:v2:${event.seq}`;
    const base = {
      item_id: event.source_key,
      source: null,
      inbound_id: null,
      created_at: null,
      started_at: event.started_at ?? null,
      ended_at: event.ended_at ?? null,
      runtimeSeq: event.seq,
      runtimeQuoteEligible: quoteEligible,
      reading_locator: locator,
      source_message_id: event.source_identity?.message_id,
      source_inbound_id: event.source_identity?.inbound_id,
      source_block_idx: event.source_identity?.block_idx,
    };
    if (kind === "turn_opened" || kind === "turn_ended") {
      return {
        ...base,
        kind: "system_marker",
        payload: "",
        runtimeTurnBoundary: kind,
        runtimeQuoteEligible: false,
        show_timestamp: false,
      };
    }
    const mappedKind = itemKind[kind];
    if (mappedKind === undefined) return null;
    if (event.body_state === "available" && event.body) {
      switch (event.body.type) {
        case "input": {
          const input = event.body;
          return {
            ...base,
            kind: "inbound_chat",
            payload: input.text,
            source: input.source ?? null,
            inbound_id: input.inbound_id ?? null,
            ...(isPickup(event, input) ? { runtimePickup: "pickup" as const } : {}),
            browser_send_id: input.browser_send_id ?? null,
            created_at: input.created_at ?? null,
            quote: input.quote ?? null,
            images: input.images ?? null,
            image_dimensions: input.image_dimensions ?? null,
            files: input.files ?? null,
            show_timestamp: true,
          };
        }
        case "reply":
          return {
            ...base,
            kind: "agent_chat",
            payload: event.body.text,
            created_at: event.body.created_at ?? null,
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
            created_at: event.body.created_at ?? null,
            reasoning_tokens: event.body.reasoning_tokens ?? null,
            show_timestamp: true,
          };
        case "tool_call":
          return {
            ...base,
            kind: "agent_code",
            payload: event.body.text,
            source: event.body.source ?? null,
            created_at: event.body.created_at ?? null,
            activity_pending: event.body.activity_pending ?? null,
            sdk_calls: event.body.sdk_calls ?? null,
            show_timestamp: true,
          };
        case "tool_result":
          return {
            ...base,
            kind: "code_output",
            payload: event.body.text,
            created_at: event.body.created_at ?? null,
            show_timestamp: true,
          };
        case "attachment":
          return {
            ...base,
            kind: "attach",
            payload: event.body.text,
            created_at: event.body.created_at ?? null,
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
            created_at: event.body.created_at ?? null,
            compact_id: event.body.compact_id ?? null,
            show_timestamp: true,
          };
        case "text":
          return {
            ...base,
            kind: mappedKind,
            payload: event.body.text,
            source: event.body.source ?? (event.kind === "harness_switch" ? "harness_switch" : null),
            created_at: event.body.created_at ?? null,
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
      started_at: event.started_at ?? null, ended_at: event.ended_at ?? null,
      kind: "system_marker", show_timestamp: false, payload: unavailableText(event.body_state), runtimeSeq: event.seq, reading_locator: locator,
    };
  }

  private orderedConfirmed() {
    return visibleConfirmedItems(
      Array.from(this.confirmed.values()).sort((a, b) => compareSeq(a.event.seq, b.event.seq)),
    );
  }

  private rememberTurnOpenings(page: RuntimeTimelinePage, active: boolean): void {
    for (const [key, evidence] of this.displayOpenings) {
      if (evidence.seq !== null && compareSeq(evidence.seq, page.retention_floor) <= 0) {
        this.displayOpenings.delete(key);
      }
    }
    if (active && page.active_turn_id !== null && page.active_epoch !== null) {
      const key = displayTurn(displayScope(page.active_epoch, page.active_context_id), page.active_turn_id);
      const started = instant(page.active_turn_started_at);
      if (Number.isFinite(started) && !this.displayOpenings.has(key)) {
        rememberDisplayFact(this.displayOpenings, key, { started, seq: null });
      }
    }
    for (const opening of page.turn_openings ?? []) {
      const key = displayTurn(displayScope(opening.epoch, opening.context_id), opening.turn_id);
      const started = instant(opening.started_at);
      if (Number.isFinite(started)) rememberDisplayFact(this.displayOpenings, key, { started, seq: opening.seq });
    }
    for (const event of page.items) {
      if (event.kind !== "turn_opened" || event.turn_id === null || event.agent_id !== this.agentId) continue;
      const started = instant(event.started_at);
      if (!Number.isFinite(started)) continue;
      const key = displayTurn(displayScope(event.epoch, event.context_id), event.turn_id);
      rememberDisplayFact(this.displayOpenings, key, { started, seq: event.seq });
    }
  }

  private rememberPickupReplies(page: RuntimeTimelinePage): void {
    if (this.turn === null || this.draftBlocks.size === 0) return;
    const turn = displayTurn(displayScope(this.epoch, this.context), this.turn);
    for (const event of page.items) {
      if (event.epoch !== this.epoch || event.context_id !== this.context || this.confirmed.has(event.source_key) ||
        this.replyWitnesses.has(event.source_key) || event.body?.type !== "input" || !isPickup(event, event.body)) continue;
      const pickupTime = instant(event.started_at);
      const blocks = new Map<string, { nextWork: string | null; text: string }>();
      for (const item of this.rendered) {
        const block = this.draftBlocks.get(item.item_id);
        const ended = instant(item.ended_at);
        if (item.kind === "agent_chat" && item.user_facing !== false && block !== undefined &&
          instant(item.started_at) < pickupTime && ended <= pickupTime &&
          (!mayBeMarkdownMetadata(item.payload) || this.classifyMarkdownMetadata?.(item.payload) === false)) {
          const revision = this.observedReplyRevisions.get(displayTurn(turn, block))?.revision;
          const nextWork = firstObservedWorkAfter(this.observedWork.values(), turn, ended, pickupTime, revision);
          blocks.set(block, { nextWork, text: item.payload });
        }
      }
      rememberDisplayFact(this.replyWitnesses, event.source_key, { turn, blocks });
    }
  }

  private closedTurnSpans(): Map<string, Map<string, DisplayTurnSpan>> {
    const scopes = new Map<string, Map<string, DisplayTurnSpan>>();
    for (const { event, item } of this.confirmed.values()) {
      if (event.turn_id === null) continue;
      const key = displayScope(event.epoch, event.context_id);
      const scope = scopes.get(key) ?? new Map<string, DisplayTurnSpan>();
      const turn = scope.get(event.turn_id) ?? emptySpan();
      turn.opened = this.displayOpenings.get(displayTurn(key, event.turn_id))?.started ?? Infinity;
      if (event.kind === "turn_ended") {
        const end = instant(event.ended_at);
        if (Number.isFinite(end)) turn.ended = Math.min(turn.ended, end);
      } else if (isTimedWork(item)) {
        const start = instant(event.started_at);
        if (Number.isFinite(start)) turn.firstWork = Math.min(turn.firstWork, start);
      }
      scope.set(event.turn_id, turn);
      scopes.set(key, scope);
    }
    return scopes;
  }

  private placeLateWork(items: BackendTimelineItem[]): BackendTimelineItem[] {
    if (!items.some((item) => item.runtimePickup)) return items;
    const closedSpans = this.closedTurnSpans();
    const pickups = new Map<string, PickupBoundary[]>();
    const openTurns = new Map<string, string | null>();
    const beforePickup = new Map<string, BackendTimelineItem[]>();
    const nextWorkBlocks = new Map<string, string>();
    const latestPickup = new Map<string, number>();
    const pickupIds = new Map<number, { id: string; scope: string }>();
    const kept: BackendTimelineItem[] = [];
    let hasDisplayChanges = false;
    const live = {
      scope: displayScope(this.epoch, this.context), turn: this.turn, opened: instant(this.activeTurnStartedAtValue),
    };
    for (const item of items) {
      const event = this.confirmed.get(item.item_id)?.event;
      const scope = event ? displayScope(event.epoch, event.context_id) : live.scope;
      const time = instant(item.started_at);
      if (event?.kind === "turn_opened") openTurns.set(scope, event.turn_id);
      if (event?.kind === "turn_ended" && openTurns.get(scope) === event.turn_id) openTurns.set(scope, null);
      const turn = event ? event.turn_id : live.turn;
      const key = turn === null ? null : displayTurn(scope, turn);
      const boundaries = key === null ? undefined : pickups.get(key);
      const block = event ? event.block_id : this.draftBlocks.get(item.item_id);
      const replyPickup = event?.kind === "reply" && key !== null && block != null &&
        event.reply_before_pickup_id != null ? pickupIds.get(event.reply_before_pickup_id) : undefined;
      if (item.kind === "agent_chat" && item.user_facing !== false && key !== null && block != null) {
        const local = boundaries?.find(({ id }) => {
          const witness = this.replyWitnesses.get(id);
          const observation = witness?.turn === key ? witness.blocks.get(block) : undefined;
          return observation && sameObservedReply(observation.text, item.payload);
        });
        const target = replyPickup?.scope === scope ? replyPickup.id : local?.id;
        if (target !== undefined) {
          const localWork = local?.id === target ? this.replyWitnesses.get(target)?.blocks.get(block)?.nextWork : null;
          const nextWork = event?.reply_before_work_block_id ?? localWork;
          if (nextWork != null) nextWorkBlocks.set(item.item_id, displayTurn(key, nextWork));
          appendBeforePickup(beforePickup, target, item);
          continue;
        }
      }
      if (item.runtimePickup && Number.isFinite(time)) {
        if (item.inbound_id !== null) pickupIds.set(item.inbound_id, { id: item.item_id, scope });
        latestPickup.set(scope, time);
        const match = matchingPickupTurn(scope, time, openTurns.get(scope), closedSpans.get(scope), live);
        if (match !== null) {
          const key = displayTurn(scope, match.turn);
          const boundaries = pickups.get(key) ?? [];
          boundaries.push({ id: item.item_id, time });
          pickups.set(key, boundaries);
          if (match.steering) {
            kept.push({ ...item, runtimePickup: "steer" });
            hasDisplayChanges = true;
            continue;
          }
        }
      } else if (Number.isFinite(time)) {
        const boundary = boundaries?.find((pickup) => event?.kind === "turn_ended"
          ? time <= pickup.time : isTimedWork(item) && time < pickup.time);

        if (boundary) {
          appendBeforePickup(beforePickup, boundary.id, item);
          continue;
        }
        const pickupAt = latestPickup.get(scope);
        if (key !== null && pickupAt !== undefined && isTimedWork(item) && time >= pickupAt) {
          latestPickup.delete(scope);
          const opening = this.displayOpenings.get(key)?.started;
          if (opening !== undefined && pickupAt < opening && opening <= time) {
            kept.push({ ...item, runtimeDisplayOpenedAt: opening });
            hasDisplayChanges = true;
            continue;
          }
        }
      }
      if (!item.runtimePickup && ((item.kind === "inbound_chat" && item.source === "user") ||
        (item.kind === "agent_chat" && item.user_facing !== false))) latestPickup.delete(scope);
      kept.push(item);
    }
    if (!hasDisplayChanges && beforePickup.size === 0) return items;
    return restorePrePickupOrder(kept, beforePickup, nextWorkBlocks, (id) => {
      const event = this.confirmed.get(id)?.event;
      if (event?.turn_id != null && event.block_id !== null) {
        return displayTurn(displayTurn(displayScope(event.epoch, event.context_id), event.turn_id), event.block_id);
      }
      const block = this.draftBlocks.get(id);
      return block !== undefined && live.turn !== null ? displayTurn(displayTurn(live.scope, live.turn), block) : null;
    });
  }

  private publish(): void {
    const sortedConfirmed = this.orderedConfirmed();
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
    this.draftBlocks.clear();
    const revision = ++this.observationRevision;
    for (const draft of this.draftBook.values()) {
      const item = projectRuntimeDraftItem(this.turn, draft, this.deliveryMode);
      if (item === null) continue;
      this.rendered.push(item);
      if (draft.blockId === null || this.turn === null) continue;
      this.draftBlocks.set(item.item_id, draft.blockId);
      const turn = displayTurn(displayScope(this.epoch, this.context), this.turn);
      const key = displayTurn(turn, draft.blockId);
      if (draft.kind === "reply" && draft.done && this.observedReplyRevisions.get(key)?.text !== item.payload) {
        rememberDisplayFact(this.observedReplyRevisions, key, { revision, text: item.payload });
      }
      if (canAnchorReply(item) && !this.observedWork.has(key)) {
        const started = instant(draft.startedAt);
        if (Number.isFinite(started)) {
          rememberDisplayFact(this.observedWork, key, { turn, block: draft.blockId, started, revision });
        }
      }
    }
    this.rendered = this.placeLateWork(this.rendered);
    const last = this.rendered.at(-1);
    this.streamingCodeActive = last?.kind === "agent_code" && last.partial === true;
    this.currentSnapshot = {
      items: this.rendered,
      compactBuffer: this.buffer,
      streamingCode: this.streamingCodeActive,
      liveCompact: this.activeCompact,
      working: this.turn !== null,
      activeTurnStartedAt: this.activeTurnStartedAtValue,
      ready: this.acceptedPage,
      historyUnmigrated: this.acceptedPage && this.context === null,
      hasMoreOlder: this.older !== null,
    };
    for (const listener of this.listeners) listener();
  }
}
