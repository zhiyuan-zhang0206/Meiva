import type {
  ConnectionEvent,
  RuntimeTimelinePage,
  RuntimeTimelineResponse,
  SystemEvent,
  TimelineSignal,
} from "../contracts/types";
import {
  computeServerClockOffsetMs,
  nextDraftRefetchDelayMs,
  selectLruEvictionVictim,
  selectVisiblePrewarmCandidates,
  type PrewarmRosterAgent,
  type PrewarmRouteHooks,
  type TimelineRouteKind,
} from "../fold";
import { ApiError, type Api } from "../transport/api";
import {
  compareSeq,
  EMPTY_RUNTIME_SNAPSHOT,
  RuntimeTimelineStore,
  type RuntimeTimelineSnapshot,
} from "./runtime-timeline-store";
import type { UseTimelineResult } from "./use-timeline";

export type { PrewarmRosterAgent, PrewarmRouteHooks, TimelineRouteKind };

export const MAX_RETAINED_TIMELINE_STORES = 64;
export const MAX_PREWARM_VISIBLE_AGENTS = 32;
export const PREWARM_CONCURRENCY = 2;
export const BACKGROUND_SYNC_CONCURRENCY = 2;
export const CATCH_UP_RETRY_MS = 2_000;
export const DRAFT_REFETCH_MIN_INTERVAL_MS = 500;
const MAX_OBSERVED_HEADS = 512;

export interface RuntimeTimelinePoolOptions {
  readonly maxRetainedStores?: number;
  readonly maxPrewarmVisible?: number;
  readonly prewarmConcurrency?: number;
  readonly backgroundSyncConcurrency?: number;
  readonly catchUpRetryMs?: number;
  readonly draftRefetchMinIntervalMs?: number;
}

export interface RuntimeTimelinePoolView extends RuntimeTimelineSnapshot {
  readonly serverClockOffsetMs: number;
  readonly connectionState: UseTimelineResult["connectionState"];
  readonly error: Error | null;
  readonly loadingOlder: boolean;
  readonly fresh: boolean;
}

type ConnectionState = UseTimelineResult["connectionState"];

const EMPTY_VIEWS: Record<ConnectionState, RuntimeTimelinePoolView> = {
  open: { ...EMPTY_RUNTIME_SNAPSHOT, serverClockOffsetMs: 0, connectionState: "open", error: null, loadingOlder: false, fresh: false },
  reconnecting: { ...EMPTY_RUNTIME_SNAPSHOT, serverClockOffsetMs: 0, connectionState: "reconnecting", error: null, loadingOlder: false, fresh: false },
  closed: { ...EMPTY_RUNTIME_SNAPSHOT, serverClockOffsetMs: 0, connectionState: "closed", error: null, loadingOlder: false, fresh: false },
};

interface PoolEntry {
  readonly agentId: number;
  readonly store: RuntimeTimelineStore;
  unsubscribeStore: () => void;
  lastAccessedAt: number;
  catchingUp: boolean;
  dirty: boolean;
  rehydrateRequested: number;
  rehydrateCompleted: number;
  syncedSseEpoch: number;
  catchUpController: AbortController | null;
  retryTimer: ReturnType<typeof setTimeout> | null;
  draftRefetchTimer: ReturnType<typeof setTimeout> | null;
  lastDraftRefetchAt: number;
  olderController: AbortController | null;
  error: Error | null;
  loadingOlder: boolean;
  cachedView: RuntimeTimelinePoolView;
}

export class RuntimeTimelinePool {
  private readonly maxRetainedStores: number;
  private readonly maxPrewarmVisible: number;
  private readonly prewarmConcurrency: number;
  private readonly backgroundSyncConcurrency: number;
  private readonly catchUpRetryMs: number;
  private readonly draftRefetchMinIntervalMs: number;

  private readonly entries = new Map<number, PoolEntry>();
  private readonly viewListeners = new Map<number | null, Set<() => void>>();
  private readonly connectionListeners = new Set<() => void>();
  private readonly observedHeads = new Map<number, string>();
  private readonly visibleAgentIds = new Set<number>();
  private readonly bgSyncQueue = new Set<number>();
  private readonly inFlightPrewarms = new Map<number, Promise<void>>();
  private readonly prewarmControllers = new Map<number, AbortController>();
  private readonly legacyAgents = new Set<number>();
  private readonly prewarmFailed = new Set<number>();

  private prewarmCandidates: number[] = [];
  private prewarmEnabled = false;
  private prewarmHooks: PrewarmRouteHooks | null = null;
  private prewarmActive = 0;
  private bgSyncActive = 0;
  private activeId: number | null = null;
  private accessTick = 0;
  private connectionState: ConnectionState = "reconnecting";
  private sseEpoch = 0;
  private serverClockOffsetMs: number | null = null;
  private documentVisible = true;
  private disposed = false;

  constructor(
    private readonly api: Pick<Api, "getRuntimeTimeline">,
    private readonly wallNow: () => number,
    options: RuntimeTimelinePoolOptions = {},
  ) {
    this.maxRetainedStores = Math.max(1, options.maxRetainedStores ?? MAX_RETAINED_TIMELINE_STORES);
    this.maxPrewarmVisible = Math.max(0, options.maxPrewarmVisible ?? MAX_PREWARM_VISIBLE_AGENTS);
    this.prewarmConcurrency = Math.max(1, options.prewarmConcurrency ?? PREWARM_CONCURRENCY);
    this.backgroundSyncConcurrency = Math.max(1, options.backgroundSyncConcurrency ?? BACKGROUND_SYNC_CONCURRENCY);
    this.catchUpRetryMs = Math.max(0, options.catchUpRetryMs ?? CATCH_UP_RETRY_MS);
    this.draftRefetchMinIntervalMs = Math.max(0, options.draftRefetchMinIntervalMs ?? DRAFT_REFETCH_MIN_INTERVAL_MS);
  }

  get size(): number { return this.entries.size; }
  peekStore(agentId: number): RuntimeTimelineStore | null { return this.entries.get(agentId)?.store ?? null; }
  hasWarmEntry(agentId: number): boolean {
    const entry = this.entries.get(agentId);
    return entry !== undefined && entry.store.contextId !== null;
  }
  readonly getConnectionState = (): ConnectionState => this.connectionState;
  readonly subscribeConnection = (listener: () => void): (() => void) => {
    this.connectionListeners.add(listener);
    return () => { this.connectionListeners.delete(listener); };
  };
  getView(agentId: number | null): RuntimeTimelinePoolView {
    if (agentId === null) return EMPTY_VIEWS[this.connectionState];
    return this.entries.get(agentId)?.cachedView ?? EMPTY_VIEWS[this.connectionState];
  }
  subscribeView(agentId: number | null, listener: () => void): () => void {
    let set = this.viewListeners.get(agentId);
    if (set === undefined) {
      set = new Set();
      this.viewListeners.set(agentId, set);
    }
    set.add(listener);
    return () => {
      const current = this.viewListeners.get(agentId);
      if (current === undefined) return;
      current.delete(listener);
      if (current.size === 0) this.viewListeners.delete(agentId);
    };
  }

  select(agentId: number, options: { readonly isVisible?: boolean } = {}): () => void {
    if (this.disposed) return () => undefined;
    const isVisible = options.isVisible ?? true;
    const previousActive = this.activeId;
    this.activeId = agentId;
    if (isVisible) this.visibleAgentIds.add(agentId);
    this.legacyAgents.delete(agentId);
    this.prewarmFailed.delete(agentId);

    if (previousActive !== null && previousActive !== agentId) {
      this.entries.get(previousActive)?.olderController?.abort();
    }

    const entry = this.ensureEntry(agentId);
    entry.lastAccessedAt = this.nextAccessTick();
    this.bgSyncQueue.delete(agentId);

    const needsHiddenReconcile = !isVisible && entry.store.contextId !== null;
    if (needsHiddenReconcile) this.markRehydrate(entry);

    const hotAndFresh = isVisible && this.isEntryFresh(entry);
    if (!hotAndFresh) this.startCatchUp(entry, "foreground");
    else {
      this.pumpBackgroundSync();
      this.pumpPrewarm();
    }

    return () => {
      if (this.activeId === agentId) {
        this.activeId = null;
        entry.olderController?.abort();
        if (!this.disposed) {
          this.pumpBackgroundSync();
          this.pumpPrewarm();
        }
      }
    };
  }

  rehydrate(agentId: number): void {
    if (this.disposed) return;
    const entry = this.ensureEntry(agentId);
    entry.lastAccessedAt = this.nextAccessTick();
    entry.dirty = true;
    this.markRehydrate(entry);
    this.startCatchUp(entry, entry.agentId === this.activeId ? "foreground" : "background");
  }

  loadOlder(agentId: number, onError?: (error: unknown) => void): void {
    if (this.disposed) return;
    const entry = this.entries.get(agentId);
    if (entry === undefined) return;
    void this.runLoadOlder(entry, onError);
  }

  loadAround(agentId: number, seq: string): void {
    if (this.disposed) return;
    const entry = this.entries.get(agentId);
    if (entry === undefined) return;
    void this.runLoadAround(entry, seq);
  }

  cancelOlder(agentId: number): boolean {
    const controller = this.entries.get(agentId)?.olderController ?? null;
    if (controller === null || controller.signal.aborted) return false;
    controller.abort();
    return true;
  }

  handleTimelineSignal(event: TimelineSignal): void {
    if (this.disposed) return;
    if (event.role === "timeline_head") {
      this.recordObservedHead(event.agent_id, event.head_seq);
      const entry = this.entries.get(event.agent_id);
      if (entry === undefined) return;
      const prevHead = entry.store.target;
      entry.store.observeHead(event.head_seq);
      const headAdvanced = compareSeq(event.head_seq, prevHead) > 0;
      this.syncEntryView(entry);
      if ((event.freshness === "fresh" && this.entryNeedsSync(entry)) || headAdvanced) {
        this.scheduleSync(entry);
      }
      return;
    }
    const entry = this.entries.get(event.agent_id);
    if (entry === undefined) return;
    if (entry.store.draft(event) === "buffered") this.scheduleDraftRefetch(entry);
  }

  handleActivityEvent(event: SystemEvent): void {
    if (this.disposed) return;
    const agentId = event.agent_id;
    if (typeof agentId !== "number" || agentId <= 0) return;
    const entry = this.entries.get(agentId);
    if (entry === undefined) return;
    if (
      event.role === "agent_updated" &&
      (entry.store.pending().length > 0 || entry.store.working || entry.store.hasDrafts() || entry.store.hasUnresolvedDraftGap())
    ) {
      this.markRehydrate(entry);
      this.scheduleSync(entry);
    } else if (event.role === "compact_started" || event.role === "compact_finished") {
      entry.store.applyCompactEvent(event);
    } else if (event.role === "compact_done") {
      entry.store.noteCompactDone();
      this.markRehydrate(entry);
      this.scheduleSync(entry);
    } else if (event.role === "error") {
      entry.store.applyErrorEvent(event, this.wallNow());
    }
  }

  handleConnectionEvent(event: ConnectionEvent): void {
    if (this.disposed || event.type === "parse-failed") return;
    const prev = this.connectionState;
    this.connectionState = event.type;
    if (event.type === "open") {
      this.sseEpoch += 1;
      this.prewarmFailed.clear();
      for (const entry of this.entries.values()) {
        entry.rehydrateRequested += 1;
      }
      this.refreshAllViews();
      if (prev !== "open") this.notifyConnectionListeners();
      if (this.activeId !== null) {
        const activeEntry = this.entries.get(this.activeId);
        if (activeEntry !== undefined) {
          this.startCatchUp(activeEntry, "foreground");
        }
      }
      for (const entry of this.entries.values()) {
        if (
          entry.agentId !== this.activeId &&
          entry.store.contextId !== null &&
          this.visibleAgentIds.has(entry.agentId)
        ) {
          this.bgSyncQueue.add(entry.agentId);
        }
      }
      this.pumpBackgroundSync();
      this.pumpPrewarm();
      return;
    }
    this.refreshAllViews();
    if (prev !== event.type) this.notifyConnectionListeners();
  }

  setDocumentVisible(visible: boolean): void {
    if (this.disposed || this.documentVisible === visible) return;
    this.documentVisible = visible;
    if (!visible) {
      this.abortPrewarms();
      return;
    }
    this.pumpBackgroundSync();
    this.pumpPrewarm();
  }

  setVisibleRoster(agents: readonly PrewarmRosterAgent[]): void {
    if (this.disposed) return;
    const { visibleIds, candidates } = selectVisiblePrewarmCandidates(agents, this.maxPrewarmVisible);
    this.visibleAgentIds.clear();
    for (const id of visibleIds) this.visibleAgentIds.add(id);
    for (const queuedId of [...this.bgSyncQueue]) {
      if (!this.visibleAgentIds.has(queuedId)) {
        this.bgSyncQueue.delete(queuedId);
      }
    }
    this.prewarmCandidates = candidates;
    this.pumpPrewarm();
  }

  setPrewarmEnabled(enabled: boolean, hooks?: PrewarmRouteHooks): void {
    if (this.disposed) return;
    if (hooks !== undefined) this.prewarmHooks = hooks;
    const changed = this.prewarmEnabled !== enabled;
    this.prewarmEnabled = enabled;
    if (!enabled) {
      if (changed) this.abortPrewarms();
      return;
    }
    this.pumpPrewarm();
  }

  private isEntryLive(entry: PoolEntry, signal?: AbortSignal): boolean {
    return !this.disposed && !(signal?.aborted ?? false) && this.entries.get(entry.agentId) === entry;
  }

  private isPoolLive(signal?: AbortSignal): boolean {
    return !this.disposed && !(signal?.aborted ?? false);
  }

  private clearEntryWork(entry: PoolEntry): void {
    if (entry.retryTimer !== null) {
      clearTimeout(entry.retryTimer);
      entry.retryTimer = null;
    }
    if (entry.draftRefetchTimer !== null) {
      clearTimeout(entry.draftRefetchTimer);
      entry.draftRefetchTimer = null;
    }
    entry.catchUpController?.abort();
    entry.olderController?.abort();
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.abortPrewarms();
    this.bgSyncQueue.clear();
    for (const entry of this.entries.values()) {
      this.clearEntryWork(entry);
      entry.unsubscribeStore();
    }
    this.entries.clear();
    this.viewListeners.clear();
    this.connectionListeners.clear();
    this.observedHeads.clear();
  }

  suspend(): void {
    this.abortPrewarms();
    this.bgSyncQueue.clear();
    for (const entry of this.entries.values()) {
      this.clearEntryWork(entry);
    }
  }

  private nextAccessTick(): number {
    this.accessTick += 1;
    return this.accessTick;
  }

  private recordObservedHead(agentId: number, headSeq: string): void {
    const prev = this.observedHeads.get(agentId);
    if (prev !== undefined && compareSeq(headSeq, prev) <= 0) return;
    this.observedHeads.delete(agentId);
    this.observedHeads.set(agentId, headSeq);
    if (this.observedHeads.size > MAX_OBSERVED_HEADS) {
      const oldest = this.observedHeads.keys().next().value;
      if (oldest !== undefined) this.observedHeads.delete(oldest);
    }
  }

  private ensureEntry(agentId: number): PoolEntry {
    const existing = this.entries.get(agentId);
    if (existing !== undefined) return existing;
    const store = new RuntimeTimelineStore(agentId);
    const observed = this.observedHeads.get(agentId);
    if (observed !== undefined) store.observeHead(observed);
    const entry: PoolEntry = {
      agentId,
      store,
      unsubscribeStore: () => undefined,
      lastAccessedAt: this.nextAccessTick(),
      catchingUp: false,
      dirty: false,
      rehydrateRequested: 0,
      rehydrateCompleted: 0,
      syncedSseEpoch: 0,
      catchUpController: null,
      retryTimer: null,
      draftRefetchTimer: null,
      lastDraftRefetchAt: -Infinity,
      olderController: null,
      error: null,
      loadingOlder: false,
      cachedView: this.buildView(store.snapshot(), null, false, false),
    };
    entry.unsubscribeStore = store.subscribe(() => {
      this.refreshEntryView(entry);
    });
    this.entries.set(agentId, entry);
    this.enforceLruLimit();
    this.notifyViewListeners(agentId);
    return entry;
  }

  private enforceLruLimit(): void {
    while (this.entries.size > this.maxRetainedStores) {
      const victim = selectLruEvictionVictim(this.entries.values(), this.activeId, this.visibleAgentIds);
      if (victim === null) break;
      this.evictEntry(victim);
    }
  }

  private evictEntry(entry: PoolEntry): void {
    this.clearEntryWork(entry);
    entry.unsubscribeStore();
    this.bgSyncQueue.delete(entry.agentId);
    this.entries.delete(entry.agentId);
    this.notifyViewListeners(entry.agentId);
  }

  private isEntryFresh(entry: PoolEntry): boolean {
    return entry.store.contextId !== null && !this.needsRehydrate(entry) && entry.error === null &&
      compareSeq(entry.store.scan, entry.store.target) >= 0 && entry.store.nextFence === null &&
      (this.connectionState !== "open" || entry.syncedSseEpoch === this.sseEpoch);
  }

  private buildView(snapshot: RuntimeTimelineSnapshot, error: Error | null, loadingOlder: boolean, fresh: boolean): RuntimeTimelinePoolView {
    return { ...snapshot, serverClockOffsetMs: this.serverClockOffsetMs ?? 0, connectionState: this.connectionState, error, loadingOlder, fresh };
  }

  private viewForEntry(entry: PoolEntry): RuntimeTimelinePoolView {
    return this.buildView(entry.store.snapshot(), entry.error, entry.loadingOlder, this.isEntryFresh(entry));
  }

  private refreshEntryView(entry: PoolEntry): void {
    entry.cachedView = this.viewForEntry(entry);
    this.notifyViewListeners(entry.agentId);
  }

  private syncEntryView(entry: PoolEntry): void {
    if (entry.cachedView.fresh !== this.isEntryFresh(entry)) this.refreshEntryView(entry);
  }

  private markRehydrate(entry: PoolEntry): void {
    entry.rehydrateRequested += 1;
    this.syncEntryView(entry);
  }

  private refreshAllViews(): void {
    for (const entry of this.entries.values()) entry.cachedView = this.viewForEntry(entry);
    for (const listeners of this.viewListeners.values()) {
      for (const listener of listeners) listener();
    }
  }

  private notifyViewListeners(agentId: number): void {
    const listeners = this.viewListeners.get(agentId);
    if (listeners === undefined) return;
    for (const listener of listeners) listener();
  }

  private notifyConnectionListeners(): void {
    for (const listener of this.connectionListeners) listener();
  }

  private needsRehydrate(entry: PoolEntry): boolean { return entry.rehydrateCompleted < entry.rehydrateRequested; }

  private entryNeedsSync(entry: PoolEntry): boolean {
    return entry.store.contextId === null || this.needsRehydrate(entry) ||
      compareSeq(entry.store.scan, entry.store.target) < 0 || entry.store.nextFence !== null;
  }

  private catchUpDemanded(entry: PoolEntry): boolean { return entry.dirty || this.entryNeedsSync(entry); }

  private isForegroundBusy(): boolean {
    if (this.activeId === null) return false;
    const active = this.entries.get(this.activeId);
    return active !== undefined && (active.catchingUp || active.loadingOlder);
  }

  private scheduleSync(entry: PoolEntry): void {
    if (entry.agentId === this.activeId) {
      this.startCatchUp(entry, "foreground");
      return;
    }
    if (!this.visibleAgentIds.has(entry.agentId)) return;
    if (entry.catchingUp) {
      entry.dirty = true;
      return;
    }
    this.bgSyncQueue.add(entry.agentId);
    this.pumpBackgroundSync();
  }

  private startCatchUp(entry: PoolEntry, priority: "foreground" | "background"): void {
    if (entry.catchingUp) {
      entry.dirty = true;
      return;
    }
    if (priority === "background") {
      this.bgSyncQueue.add(entry.agentId);
      this.pumpBackgroundSync();
      return;
    }
    this.bgSyncQueue.delete(entry.agentId);
    void this.runCatchUp(entry, "foreground");
  }

  private pumpBackgroundSync(): void {
    if (this.disposed || !this.documentVisible || this.isForegroundBusy()) return;
    while (this.bgSyncActive < this.backgroundSyncConcurrency && this.bgSyncQueue.size > 0) {
      const nextId = this.bgSyncQueue.values().next().value;
      if (nextId === undefined) break;
      this.bgSyncQueue.delete(nextId);
      const entry = this.entries.get(nextId);
      if (entry === undefined || entry.catchingUp || !this.entryNeedsSync(entry)) continue;
      void this.runCatchUp(entry, "background");
    }
  }

  private syncClockOffset(page: RuntimeTimelinePage): void {
    const next = computeServerClockOffsetMs(this.serverClockOffsetMs, page.server_now, this.wallNow());
    if (next === this.serverClockOffsetMs) return;
    this.serverClockOffsetMs = next;
    this.refreshAllViews();
  }

  private scheduleDraftRefetch(entry: PoolEntry): void {
    if (this.disposed || entry.draftRefetchTimer !== null || entry.catchingUp) return;
    const delay = nextDraftRefetchDelayMs(entry.lastDraftRefetchAt, this.wallNow(), this.draftRefetchMinIntervalMs);
    if (delay === 0) {
      entry.lastDraftRefetchAt = this.wallNow();
      this.markRehydrate(entry);
      this.scheduleSync(entry);
      return;
    }
    entry.draftRefetchTimer = setTimeout(() => {
      entry.draftRefetchTimer = null;
      if (!this.isEntryLive(entry) || !entry.store.hasUnresolvedDraftGap()) return;
      entry.lastDraftRefetchAt = this.wallNow();
      this.markRehydrate(entry);
      this.scheduleSync(entry);
    }, delay);
  }

  private async fetchV2Page(
    agentId: number,
    selector: Parameters<Api["getRuntimeTimeline"]>[1],
    signal: AbortSignal,
  ): Promise<RuntimeTimelinePage> {
    const result: RuntimeTimelineResponse = await this.api.getRuntimeTimeline(agentId, selector, signal);
    signal.throwIfAborted();
    if (result.route !== "v2") throw new Error("The runtime timeline is unavailable");
    this.syncClockOffset(result);
    return result;
  }

  private async readTail(entry: PoolEntry, signal: AbortSignal): Promise<void> {
    const result = await this.fetchV2Page(entry.agentId, undefined, signal);
    entry.store.acceptPage(result, "tail");
    const observed = this.observedHeads.get(entry.agentId);
    if (observed !== undefined) {
      entry.store.observeHead(observed);
      this.syncEntryView(entry);
    }
  }

  private async fillFence(entry: PoolEntry, next: string | null, signal: AbortSignal): Promise<void> {
    let cursor = next;
    while (cursor !== null) {
      const result = await this.fetchV2Page(entry.agentId, { fence_after_seq: cursor }, signal);
      if (!entry.store.applyFence(result)) return;
      cursor = result.fence_after_seq;
    }
  }

  private async hydratePending(entry: PoolEntry, signal: AbortSignal): Promise<void> {
    const pending = entry.store.pending();
    const through = pending.at(-1);
    if (through === undefined) return;
    let scanned = "0";
    const deferred = new Set<string>();
    for (const seq of pending) {
      if (compareSeq(seq, scanned) <= 0 && !deferred.delete(seq)) continue;
      const result = await this.fetchV2Page(
        entry.agentId,
        { after_seq: (BigInt(seq) - BigInt(1)).toString(), through_seq: through },
        signal,
      );
      if (result.active_context_id !== entry.store.contextId) return;
      if (!entry.store.acceptPage(result, "hydrate")) continue;
      scanned = result.scanned_through;
      for (const event of result.items) {
        if (event.body_state === "budget_exhausted") deferred.add(event.seq);
        else deferred.delete(event.seq);
      }
    }
  }

  private scheduleRetry(entry: PoolEntry): void {
    if (this.disposed || entry.retryTimer !== null) return;
    entry.retryTimer = setTimeout(() => {
      entry.retryTimer = null;
      if (this.disposed || this.entries.get(entry.agentId) !== entry) return;
      this.scheduleSync(entry);
    }, this.catchUpRetryMs);
  }

  private async runCatchUp(entry: PoolEntry, priority: "foreground" | "background"): Promise<void> {
    if (entry.catchingUp || this.disposed) return;
    if (entry.retryTimer !== null) {
      clearTimeout(entry.retryTimer);
      entry.retryTimer = null;
    }
    if (entry.draftRefetchTimer !== null) {
      clearTimeout(entry.draftRefetchTimer);
      entry.draftRefetchTimer = null;
    }
    entry.catchingUp = true;
    const isBg = priority === "background";
    if (isBg) this.bgSyncActive += 1;
    const controller = new AbortController();
    entry.catchUpController = controller;
    const id = entry.agentId;

    try {
      const inFlightPrewarm = this.inFlightPrewarms.get(id);
      if (entry.store.contextId === null && inFlightPrewarm !== undefined) {
        await inFlightPrewarm;
        if (!this.isEntryLive(entry, controller.signal)) return;
      }

      do {
        entry.dirty = false;
        const epochAtStart = this.sseEpoch;
        const onlineAtStart = this.connectionState === "open";
        const targetRehydrate = entry.rehydrateRequested;
        const rehydrateThisPass = entry.rehydrateCompleted < targetRehydrate;

        if (entry.store.contextId === null) {
          await this.readTail(entry, controller.signal);
        }

        if (rehydrateThisPass || compareSeq(entry.store.scan, entry.store.target) < 0) {
          const before = entry.store.scan;
          entry.lastDraftRefetchAt = this.wallNow();
          const result = await this.fetchV2Page(id, { after_seq: before }, controller.signal);
          if (!entry.store.acceptPage(result, "after")) {
            await this.readTail(entry, controller.signal);
          }
          if (entry.store.scan === before && compareSeq(entry.store.scan, entry.store.target) < 0) {
            this.scheduleRetry(entry);
            return;
          }
        }

        await this.fillFence(entry, entry.store.nextFence, controller.signal);

        if (rehydrateThisPass) {
          await this.hydratePending(entry, controller.signal);
          entry.rehydrateCompleted = Math.max(entry.rehydrateCompleted, targetRehydrate);
        }

        if (onlineAtStart && this.connectionState === "open" && this.sseEpoch === epochAtStart) {
          entry.syncedSseEpoch = epochAtStart;
        }
        if (entry.error !== null) {
          entry.error = null;
          this.refreshEntryView(entry);
        } else {
          this.syncEntryView(entry);
        }
      } while (this.isEntryLive(entry, controller.signal) && this.catchUpDemanded(entry));
    } catch (error) {
      if (this.isEntryLive(entry, controller.signal)) {
        entry.error = error instanceof Error ? error : new Error(String(error));
        this.refreshEntryView(entry);
        if (this.activeId === id && this.catchUpDemanded(entry)) this.scheduleRetry(entry);
        else if (this.activeId !== id) this.markRehydrate(entry);
      }
    } finally {
      entry.catchingUp = false;
      if (entry.catchUpController === controller) entry.catchUpController = null;
      if (isBg) this.bgSyncActive -= 1;
      if (this.isEntryLive(entry, controller.signal) && entry.error === null && entry.store.hasUnresolvedDraftGap()) {
        this.scheduleDraftRefetch(entry);
      }
      if (this.isPoolLive()) {
        this.pumpBackgroundSync();
        this.pumpPrewarm();
      }
    }
  }

  private async runWindowRead(
    entry: PoolEntry,
    read: (signal: AbortSignal) => Promise<void>,
    onError?: (error: unknown) => void,
  ): Promise<void> {
    if (entry.olderController !== null) return;
    const controller = new AbortController();
    entry.olderController = controller;
    entry.loadingOlder = true;
    this.refreshEntryView(entry);
    try {
      await read(controller.signal);
    } catch (error) {
      if (this.isEntryLive(entry, controller.signal)) {
        if (onError !== undefined) {
          onError(error);
        } else {
          entry.error = error instanceof Error ? error : new Error(String(error));
          this.refreshEntryView(entry);
        }
      }
    } finally {
      if (entry.olderController === controller) entry.olderController = null;
      entry.loadingOlder = false;
      if (this.isEntryLive(entry)) {
        this.refreshEntryView(entry);
        this.pumpBackgroundSync();
        this.pumpPrewarm();
      }
    }
  }

  private async runLoadOlder(entry: PoolEntry, onError?: (error: unknown) => void): Promise<void> {
    const initialBefore = entry.store.olderBefore();
    if (initialBefore === null) return;
    let before: string = initialBefore;
    const owner = entry.store.contextId;
    await this.runWindowRead(
      entry,
      async (signal) => {
        const count = entry.store.items().length;
        do {
          const result = await this.fetchV2Page(entry.agentId, { before_seq: before }, signal);
          if (signal.aborted || owner !== entry.store.contextId) return;
          if (!entry.store.acceptPage(result, "older")) return;
          const next = entry.store.olderBefore();
          if (next === null) break;
          before = next;
        } while (entry.store.items().length === count);
      },
      onError,
    );
  }

  private async runLoadAround(entry: PoolEntry, seq: string): Promise<void> {
    await this.runWindowRead(entry, async (signal) => {
      const result = await this.fetchV2Page(entry.agentId, { around_seq: seq }, signal);
      if (!signal.aborted) entry.store.acceptPage(result, "around");
    });
  }

  private abortPrewarms(): void {
    for (const controller of this.prewarmControllers.values()) {
      controller.abort();
    }
    this.prewarmControllers.clear();
  }

  private pumpPrewarm(): void {
    if (this.disposed || !this.prewarmEnabled || !this.documentVisible) return;
    if (this.isForegroundBusy() || this.bgSyncActive > 0 || this.bgSyncQueue.size > 0) return;
    while (this.prewarmActive < this.prewarmConcurrency) {
      const nextId = this.nextPrewarmCandidate();
      if (nextId === null) break;
      const promise = this.runPrewarm(nextId);
      this.inFlightPrewarms.set(nextId, promise);
    }
  }

  private nextPrewarmCandidate(): number | null {
    for (const id of this.prewarmCandidates) {
      if (id === this.activeId) continue;
      if (this.inFlightPrewarms.has(id)) continue;
      if (this.legacyAgents.has(id)) continue;
      if (this.prewarmFailed.has(id)) continue;
      if (this.prewarmHooks?.getCachedRoute?.(id) === "legacy") {
        this.legacyAgents.add(id);
        continue;
      }
      const existing = this.entries.get(id);
      if (existing !== undefined && existing.store.contextId !== null) continue;
      return id;
    }
    return null;
  }

  private async runPrewarm(agentId: number): Promise<void> {
    this.prewarmActive += 1;
    const controller = new AbortController();
    this.prewarmControllers.set(agentId, controller);
    const startEpoch = this.sseEpoch;
    const wasOnline = this.connectionState === "open";
    try {
      const response = await this.api.getRuntimeTimeline(agentId, undefined, controller.signal);
      if (!this.isPoolLive(controller.signal)) return;
      if (response.route !== "v2") {
        this.legacyAgents.add(agentId);
        this.prewarmHooks?.onRouteDiscovered?.(agentId, "legacy");
        return;
      }
      this.prewarmHooks?.onRouteDiscovered?.(agentId, "v2");
      this.syncClockOffset(response);
      const existing = this.entries.get(agentId);
      if (existing !== undefined && existing.store.contextId !== null) return;
      const entry = this.ensureEntry(agentId);
      entry.store.acceptPage(response, "tail");
      const observed = this.observedHeads.get(agentId);
      if (observed !== undefined) entry.store.observeHead(observed);
      if (entry.store.nextFence !== null) {
        await this.fillFence(entry, entry.store.nextFence, controller.signal);
      }
      if (!this.isEntryLive(entry, controller.signal)) return;
      if (wasOnline && this.connectionState === "open" && this.sseEpoch === startEpoch) {
        entry.syncedSseEpoch = startEpoch;
      } else if (this.connectionState === "open") {
        entry.rehydrateRequested += 1;
      }
      this.syncEntryView(entry);
      if (this.entryNeedsSync(entry)) {
        this.scheduleSync(entry);
      }
    } catch (error) {
      if (!this.isPoolLive(controller.signal)) return;
      if (error instanceof ApiError && error.status === 404) {
        this.legacyAgents.add(agentId);
        this.prewarmHooks?.onRouteDiscovered?.(agentId, "legacy");
      } else {
        this.prewarmFailed.add(agentId);
      }
    } finally {
      if (this.prewarmControllers.get(agentId) === controller) {
        this.prewarmControllers.delete(agentId);
      }
      this.inFlightPrewarms.delete(agentId);
      this.prewarmActive -= 1;
      if (this.isPoolLive()) {
        this.pumpPrewarm();
      }
    }
  }
}
