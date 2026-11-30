"use client";

// One composed switch-refresh read for the selected conversation surface
// (an earlier task batch 2 / #3910).
//
// On (re)attach the shared detail stream fires "open" to the timeline,
// token-usage, and pending readers in the same tick; before this module each
// answered with its own trailing read (three requests). Now the three share
// ONE `GET /api/agents/{id}/conversation-snapshot` whose sections are written
// straight into the same three query keys, so every reader renders the
// refreshed snapshot without a read of its own.
//
// Ordering rules — the composed write must never land older data after newer:
// - Join, don't cancel (the same rule as fold/repair.ts): a read already in
//   flight predates the request, so the composed read starts only once
//   nothing is fetching.
// - If a newer write lands while the composed read is in flight (an
//   event-triggered refetch, a fold write), the snapshot is dropped and one
//   trailing read is owed — the pre-reconcile repair semantics.
// - A request during a run (a second subscription gap) also leaves one
//   trailing read.
// - compact_done aborts an in-flight reconcile (use-timeline.ts): a
//   pre-compact snapshot must not land after the post-compact window is
//   re-read — the same staleness the timeline cancelQueries prevents for its
//   own fetch.
// A failed reconcile falls back to invalidating the three keys (the
// pre-batch-2 repair path); each reader then repairs itself and its error
// surfaces through its own query state.

import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useSyncExternalStore } from "react";

import type { Api } from "../transport/api";
import { useApi } from "../transport/transport-context";
import { useDocumentVisible } from "../layout/use-document-visible";

/** Delay before the queued run fires: long enough for the same-tick request
 *  burst (the three readers of one "open") to merge into a single run,
 *  without holding the refresh past the current frame. */
const QUEUE_MS = 0;
/** Join re-check and trailing-run cadence — the coalesce window repair.ts
 *  uses for the same purpose. */
const RETRY_MS = 200;

export type SnapshotReadKind = "timeline" | "pending";

interface SnapshotReadEntry {
  started: number;
  completed: number;
  lastDataCount: number;
  expectedDataCount: number;
}

interface SnapshotReadTracker {
  entries: Map<string, SnapshotReadEntry>;
  listeners: Set<() => void>;
}

const snapshotReadTrackers = new WeakMap<QueryClient, SnapshotReadTracker>();

function trackerFor(client: QueryClient): SnapshotReadTracker {
  let tracker = snapshotReadTrackers.get(client);
  if (tracker === undefined) {
    tracker = { entries: new Map(), listeners: new Set() };
    snapshotReadTrackers.set(client, tracker);
  }
  return tracker;
}

function readEntryKey(kind: SnapshotReadKind, agentId: number): string {
  return `${kind}:${agentId}`;
}

function entryFor(client: QueryClient, kind: SnapshotReadKind, agentId: number): SnapshotReadEntry {
  const tracker = trackerFor(client);
  const key = readEntryKey(kind, agentId);
  let entry = tracker.entries.get(key);
  if (entry === undefined) {
    entry = { started: 0, completed: 0, lastDataCount: 0, expectedDataCount: 0 };
    tracker.entries.set(key, entry);
  }
  return entry;
}

function notifyTracker(client: QueryClient): void {
  for (const listener of trackerFor(client).listeners) listener();
}

function syncPendingCacheCount(client: QueryClient, agentId: number): boolean {
  const entry = entryFor(client, "pending", agentId);
  const count = client.getQueryState(["pending", agentId])?.dataUpdateCount ?? 0;
  if (count <= entry.lastDataCount) return false;
  entry.lastDataCount = count;
  if (count !== entry.expectedDataCount) {
    entry.started += 1;
    entry.completed = Math.max(entry.completed, entry.started);
    return true;
  }
  return false;
}

export function beginSnapshotRead(client: QueryClient, kind: SnapshotReadKind, agentId: number): number {
  if (kind === "pending") syncPendingCacheCount(client, agentId);
  const entry = entryFor(client, kind, agentId);
  entry.started += 1;
  return entry.started;
}

export function completeSnapshotRead(
  client: QueryClient,
  kind: SnapshotReadKind,
  agentId: number,
  seq: number,
  expectCacheWrite = false,
): void {
  const entry = entryFor(client, kind, agentId);
  const prev = entry.completed;
  if (expectCacheWrite && kind === "pending") {
    const count = client.getQueryState(["pending", agentId])?.dataUpdateCount ?? 0;
    entry.expectedDataCount = count + 1;
  }
  entry.completed = Math.max(prev, seq);
  if (entry.completed !== prev) notifyTracker(client);
}

export function completeExternalSnapshotRead(client: QueryClient, kind: SnapshotReadKind, agentId: number): void {
  const entry = entryFor(client, kind, agentId);
  entry.started += 1;
  entry.completed = Math.max(entry.completed, entry.started);
  notifyTracker(client);
}

export function readSnapshotWatermark(client: QueryClient, kind: SnapshotReadKind, agentId: number): number {
  if (kind === "pending") syncPendingCacheCount(client, agentId);
  const entry = entryFor(client, kind, agentId);
  return Math.max(entry.started, entry.completed);
}

export function readCompletedSnapshotRevision(client: QueryClient, kind: SnapshotReadKind, agentId: number): number {
  return entryFor(client, kind, agentId).completed;
}

export function useSnapshotReadRevision(kind: SnapshotReadKind, agentId: number | null): number {
  const client = useQueryClient();
  const subscribe = useCallback(
    (onStoreChange: () => void) => {
      const tracker = trackerFor(client);
      tracker.listeners.add(onStoreChange);
      const unsubCache = kind === "pending"
        ? client.getQueryCache().subscribe((event) => {
            const key: unknown = event.query.queryKey;
            if (!Array.isArray(key) || key[0] !== "pending" || typeof key[1] !== "number") return;
            const advanced = syncPendingCacheCount(client, key[1]);
            if (advanced && key[1] === agentId) onStoreChange();
          })
        : undefined;
      return () => {
        tracker.listeners.delete(onStoreChange);
        unsubCache?.();
      };
    },
    [agentId, client, kind],
  );
  const getSnapshot = useCallback(
    () => (agentId === null ? 0 : readCompletedSnapshotRevision(client, kind, agentId)),
    [agentId, client, kind],
  );
  return useSyncExternalStore(subscribe, getSnapshot, () => 0);
}

interface Reconcile {
  /** Conversation readers attached for this agent. */
  subscribers: number;
  readRevision: number;
  timelineSeq: number;
  running: boolean;
  /** A request arrived during a run — another read is owed afterwards. */
  dirty: boolean;
  timer: ReturnType<typeof setTimeout> | null;
  controller: AbortController | null;
}

export interface AgentReconcile {
  /** Observe the existing coordinator's queued/running lifecycle. */
  watch: (listener: () => void) => () => void;
  isRefreshing(agentId: number | null): boolean;
  readRevision(agentId: number | null): number;
  readTimelineSeq(agentId: number | null): number;
  /** Attach one conversation reader for `agentId`; returns its detach.
   *  Detaching the last reader abandons in-flight and queued work. */
  subscribe(agentId: number): () => void;
  /** A subscription gap opened for `agentId` — refresh its three read models
   *  with one composed read. No-op without a live reader. */
  request(agentId: number): void;
  /** Drop queued/in-flight reconcile work for `agentId` (compact_done: a
   *  superseding read takes over). */
  abort(agentId: number): void;
}

export function createAgentReconcile(client: QueryClient, api: Pick<Api, "getConversationSnapshot">): AgentReconcile {
  const entries = new Map<number, Reconcile>();
  let readRevision = 0;
  const watchers = new Set<() => void>();
  const publish = () => { for (const listener of watchers) listener(); };

  const keysFor = (agentId: number): QueryKey[] => [
    ["timeline", agentId],
    ["token-usage", agentId],
    ["pending", agentId],
  ];

  const anyFetching = (agentId: number): boolean =>
    keysFor(agentId).some((key) =>
      client
        .getQueryCache()
        .findAll({ queryKey: key })
        .some((query) => query.state.fetchStatus === "fetching"),
    );

  const schedule = (agentId: number, entry: Reconcile, delay: number): void => {
    entry.timer = setTimeout(() => { void run(agentId, entry); }, delay);
    publish();
  };

  const run = async (agentId: number, entry: Reconcile): Promise<void> => {
    entry.timer = null;
    if (entries.get(agentId) !== entry) return;
    if (anyFetching(agentId)) {
      schedule(agentId, entry, RETRY_MS);
      return;
    }
    entry.running = true;
    entry.dirty = false;
    const controller = new AbortController();
    entry.controller = controller;
    publish();
    const timelineSeq = beginSnapshotRead(client, "timeline", agentId);
    const pendingSeq = beginSnapshotRead(client, "pending", agentId);
    // Baselines for the ordering guard: any data identity that replaces these
    // while the read is in flight is newer than its snapshot (identity, not a
    // timestamp — two writes inside one millisecond must not conflate).
    const baseline = keysFor(agentId).map((key) => client.getQueryState(key)?.data);
    try {
      const runtimeRoute = () => client.getQueryData(["runtime-timeline-route", agentId]) === "v2";
      const includeTimeline = !runtimeRoute();
      const snapshot = await (includeTimeline
        ? api.getConversationSnapshot(agentId, controller.signal)
        : api.getConversationSnapshot(agentId, controller.signal, false));
      if (controller.signal.aborted || entries.get(agentId) !== entry) return;
      const superseded = keysFor(agentId).some((key, index) => {
        const state = client.getQueryState(key);
        if (state === undefined) return false;
        return state.fetchStatus === "fetching" || state.data !== baseline[index];
      });
      if (superseded) {
        // A newer read landed (or is landing) while this one was in flight —
        // drop the snapshot and owe one trailing read that starts after it.
        entry.dirty = true;
        return;
      }
      if (includeTimeline && !runtimeRoute()) client.setQueryData(["timeline", agentId], snapshot.timeline);
      client.setQueryData(["token-usage", agentId], snapshot.token_usage);
      completeSnapshotRead(client, "pending", agentId, pendingSeq, true);
      client.setQueryData(["pending", agentId], snapshot.pending);
      // meiva:note
      // Acceptance is observable even when structural sharing keeps the data
      // object unchanged. Aborted or superseded reads never reach this handoff.
      // meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
      entry.timelineSeq = timelineSeq;
      entry.readRevision = ++readRevision;
    } catch {
      if (controller.signal.aborted) return; // ownership was lost; nothing to repair
      for (const key of keysFor(agentId)) {
        void client.invalidateQueries({ queryKey: key }, { cancelRefetch: false });
      }
    } finally {
      entry.controller = null;
      entry.running = false;
      if (entry.dirty && entries.get(agentId) === entry) {
        entry.dirty = false;
        schedule(agentId, entry, RETRY_MS);
      }
      publish();
    }
  };

  return {
    watch(listener) { watchers.add(listener); return () => { watchers.delete(listener); }; },
    readRevision(agentId) { return agentId === null ? 0 : entries.get(agentId)?.readRevision ?? 0; },
    readTimelineSeq(agentId) { return agentId === null ? 0 : entries.get(agentId)?.timelineSeq ?? 0; },
    isRefreshing(agentId) {
      const entry = agentId === null ? undefined : entries.get(agentId);
      return !!entry && (entry.timer !== null || entry.controller !== null);
    },
    subscribe(agentId: number): () => void {
      let entry = entries.get(agentId);
      if (entry === undefined) {
        entry = { subscribers: 0, readRevision: 0, timelineSeq: 0, running: false, dirty: false, timer: null, controller: null };
        entries.set(agentId, entry);
      }
      entry.subscribers += 1;
      return () => {
        const current = entries.get(agentId);
        if (current === undefined) return;
        current.subscribers -= 1;
        if (current.subscribers > 0) return;
        // Ownership lost: abandon queued and in-flight work — a late write
        // must not land for an agent no reader owns any more.
        if (current.timer !== null) {
          clearTimeout(current.timer);
          current.timer = null;
        }
        current.controller?.abort();
        entries.delete(agentId);
        publish();
      };
    },

    request(agentId: number): void {
      const entry = entries.get(agentId);
      if (entry === undefined) return; // no live reader owns the surface
      if (entry.running) {
        entry.dirty = true; // a gap opened during a read — trail it
        return;
      }
      if (entry.timer !== null) return; // the queued run already covers this tick
      schedule(agentId, entry, QUEUE_MS);
    },

    abort(agentId: number): void {
      const entry = entries.get(agentId);
      if (entry === undefined) return;
      if (entry.timer !== null) {
        clearTimeout(entry.timer);
        entry.timer = null;
      }
      entry.dirty = false;
      entry.controller?.abort();
      entry.controller = null;
      publish();
    },
  };
}

// One coordinator per browser QueryClient (therefore per page): the three
// readers mount independently, so the shared instance — not a per-hook one —
// is what lets one "open" burst collapse into one composed read.
const coordinators = new WeakMap<QueryClient, AgentReconcile>();

function coordinatorFor(client: QueryClient, api: Pick<Api, "getConversationSnapshot">): AgentReconcile {
  let coordinator = coordinators.get(client);
  if (coordinator === undefined) {
    coordinator = createAgentReconcile(client, api);
    coordinators.set(client, coordinator);
  }
  return coordinator;
}

/** The conversation readers' shared switch-refresh hook (one call per reader
 *  — the timeline, token-usage, and pending hooks each call it once). */
export function useAgentReconcile(agentId: number | null): {
  requestReconcile: () => void;
  abortReconcile: () => void;
  isReconciling: boolean;
  readRevision: number;
  reconcileTimelineSeq: number;
} {
  const api = useApi();
  const client = useQueryClient();
  const isVisible = useDocumentVisible();
  const coordinator = coordinatorFor(client, api);
  const refreshing = useCallback(() => coordinator.isRefreshing(agentId), [coordinator, agentId]);
  const acceptedRevision = useCallback(() => coordinator.readRevision(agentId), [coordinator, agentId]);
  const acceptedTimelineSeq = useCallback(() => coordinator.readTimelineSeq(agentId), [coordinator, agentId]);
  const readRevision = useSyncExternalStore(coordinator.watch, acceptedRevision, () => 0);
  const reconcileTimelineSeq = useSyncExternalStore(coordinator.watch, acceptedTimelineSeq, () => 0);
  const isReconciling = useSyncExternalStore(coordinator.watch, refreshing, () => false);

  useEffect(() => {
    if (agentId === null || !isVisible) return;
    return coordinator.subscribe(agentId);
  }, [coordinator, agentId, isVisible]);

  const requestReconcile = useCallback(() => {
    if (agentId === null) return;
    coordinator.request(agentId);
  }, [coordinator, agentId]);

  const abortReconcile = useCallback(() => {
    if (agentId === null) return;
    coordinator.abort(agentId);
  }, [coordinator, agentId]);

  return { requestReconcile, abortReconcile, isReconciling, readRevision, reconcileTimelineSeq };
}
