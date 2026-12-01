"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { ConnectionEvent, RuntimeTimelineResponse, SystemEvent, TimelineSignal } from "../contracts/types";
import { ApiError } from "../transport/api";
import { useApi, useWallNow } from "../transport/transport-context";
import { useAgentEventStream, useTimelineSignals } from "../transport/useEventStream";
import { compareSeq, RuntimeTimelineStore } from "./runtime-timeline-store";
import type { UseTimelineResult } from "./use-timeline";

export function useRuntimeTimelineCapability(agentId: number | null) {
  const api = useApi();
  return useQuery({
    queryKey: ["runtime-timeline-route", agentId],
    enabled: agentId !== null,
    staleTime: Infinity,
    queryFn: async ({ signal }) => {
      if (agentId === null) throw new Error("A timeline requires an agent");
      try {
        return (await api.getRuntimeTimeline(agentId, { limit: 1 }, signal)).route;
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return "legacy";
        throw error;
      }
    },
  });
}

const ignoreConnection = () => undefined;
const CATCH_UP_RETRY_MS = 2_000;

interface Reader {
  kick(): void;
  open(): void;
  older(): void;
  around(seq: string): void;
  cancelOlder(): boolean;
}

export function useRuntimeTimeline(agentId: number | null): UseTimelineResult {
  const api = useApi();
  const wallNow = useWallNow();
  const store = useMemo(() => new RuntimeTimelineStore(agentId ?? 0), [agentId]);
  const view = useSyncExternalStore(store.subscribe, store.snapshot, store.snapshot);
  const reader = useRef<Reader | null>(null);
  const [connectionState, setConnection] = useState<UseTimelineResult["connectionState"]>("reconnecting");
  const [failure, setFailure] = useState<{ owner: RuntimeTimelineStore; error: Error } | null>(null);
  const [olderOwner, setOlderOwner] = useState<RuntimeTimelineStore | null>(null);

  useEffect(() => {
    if (agentId === null) return;
    const session = new AbortController();
    const id = agentId;
    let catchingUp = false;
    let dirty = false;
    let rehydrate = false;
    let older: AbortController | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;

    function report(error: unknown): boolean {
      if (session.signal.aborted) return false;
      setFailure({ owner: store, error: error instanceof Error ? error : new Error(String(error)) });
      return true;
    }

    async function page(response: Promise<RuntimeTimelineResponse>) {
      const result = await response;
      session.signal.throwIfAborted();
      if (result.route !== "v2") throw new Error("The runtime timeline is unavailable");
      return result;
    }

    async function readTail() {
      store.acceptPage(await page(api.getRuntimeTimeline(id, undefined, session.signal)), "tail");
    }

    async function fillFence(next: string | null) {
      while (next !== null) {
        const result = await page(api.getRuntimeTimeline(id, { fence_after_seq: next }, session.signal));
        if (!store.applyFence(result)) return;
        next = result.fence_after_seq;
      }
    }

    async function hydratePending() {
      const pending = store.pending();
      const through = pending.at(-1);
      if (through === undefined) return;
      let scanned = "0";
      const deferred = new Set<string>();
      for (const seq of pending) {
        if (compareSeq(seq, scanned) <= 0 && !deferred.delete(seq)) continue;
        const result = await page(api.getRuntimeTimeline(id, {
          after_seq: (BigInt(seq) - BigInt(1)).toString(), through_seq: through,
        }, session.signal));
        if (result.active_context_id !== store.contextId) return;
        if (!store.acceptPage(result, "hydrate")) continue;
        scanned = result.scanned_through;
        for (const event of result.items) {
          if (event.body_state === "budget_exhausted") deferred.add(event.seq);
          else deferred.delete(event.seq);
        }
      }
    }

    function catchUpDemanded(): boolean {
      return dirty || compareSeq(store.scan, store.target) < 0;
    }

    async function catchUp() {
      if (catchingUp || session.signal.aborted) return;
      clearTimeout(retry);
      catchingUp = true;
      try {
        do {
          dirty = false;
          if (store.contextId === null) await readTail();
          if (rehydrate || compareSeq(store.scan, store.target) < 0) {
            const before = store.scan;
            const result = await page(api.getRuntimeTimeline(id, { after_seq: before }, session.signal));
            if (!store.acceptPage(result, "after")) await readTail();
            if (store.scan === before && compareSeq(store.scan, store.target) < 0) {
              retry = setTimeout(() => { void catchUp(); }, CATCH_UP_RETRY_MS);
              return;
            }
          }
          await fillFence(store.nextFence);
          if (rehydrate) {
            rehydrate = false;
            await hydratePending();
          }
          setFailure(null);
        } while (catchUpDemanded());
      } catch (error) {
        if (report(error) && catchUpDemanded()) {
          retry = setTimeout(() => { void catchUp(); }, CATCH_UP_RETRY_MS);
        }
      } finally {
        catchingUp = false;
      }
    }

    async function loadOlder() {
      if (older !== null) return;
      let before = store.olderBefore();
      if (before === null) return;
      const controller = new AbortController();
      older = controller;
      const owner = store.contextId;
      setOlderOwner(store);
      try {
        const count = store.items().length;
        do {
          const result = await page(api.getRuntimeTimeline(id, { before_seq: before }, controller.signal));
          if (controller.signal.aborted || owner !== store.contextId) return;
          if (!store.acceptPage(result, "older")) return;
          const next = store.olderBefore();
          if (next === null) break;
          before = next;
        } while (store.items().length === count);
      } catch (error) {
        if (!controller.signal.aborted) report(error);
      } finally {
        older = null;
        if (!session.signal.aborted) setOlderOwner(null);
      }
    }

    async function loadAround(seq: string) {
      if (older !== null) return;
      const controller = new AbortController();
      older = controller;
      setOlderOwner(store);
      try {
        const result = await page(api.getRuntimeTimeline(id, { around_seq: seq }, controller.signal));
        if (!controller.signal.aborted) store.acceptPage(result, "around");
      } catch (error) {
        if (!controller.signal.aborted) report(error);
      } finally {
        older = null;
        if (!session.signal.aborted) setOlderOwner(null);
      }
    }

    reader.current = {
      kick() { dirty = true; void catchUp(); },
      open() { rehydrate = true; dirty = true; void catchUp(); },
      older() { void loadOlder(); },
      around(seq) { void loadAround(seq); },
      cancelOlder() {
        if (older === null || older.signal.aborted) return false;
        older.abort();
        return true;
      },
    };
    void catchUp();
    return () => {
      session.abort();
      clearTimeout(retry);
      older?.abort();
      reader.current = null;
    };
  }, [agentId, api, store]);

  const onTimeline = useCallback((event: TimelineSignal) => {
    if (event.agent_id !== agentId) return;
    if (event.role === "timeline_head") {
      store.observeHead(event.head_seq);
      if (event.freshness === "fresh") reader.current?.kick();
    } else {
      store.draft(event, wallNow());
    }
  }, [agentId, store, wallNow]);

  const onConnection = useCallback((event: ConnectionEvent) => {
    if (event.type === "parse-failed") return;
    store.clearDrafts();
    setConnection(event.type);
    if (event.type === "open") reader.current?.open();
  }, [store]);

  const onActivity = useCallback((event: SystemEvent) => {
    if (event.agent_id !== agentId) return;
    if (event.role === "agent_updated" && store.pending().length) {
      reader.current?.open();
    } else if (event.role === "compact_started" || event.role === "compact_finished") {
      store.applyCompactEvent(event);
    } else if (event.role === "compact_done") {
      store.noteCompactDone();
      reader.current?.open();
    }
  }, [agentId, store]);
  useTimelineSignals(agentId !== null, onTimeline, onConnection);
  useAgentEventStream(onActivity, ignoreConnection, undefined, agentId !== null);

  const retryTimeline = useCallback(() => reader.current?.open(), []);
  const loadOlder = useCallback(() => reader.current?.older(), []);
  const cancelBackgroundOlderLoad = useCallback(() => reader.current?.cancelOlder() ?? false, []);
  const loadAround = useCallback((seq: string) => reader.current?.around(seq), []);
  const ready = view.ready;
  const error = failure?.owner === store ? failure.error : null;
  const loadingOlder = olderOwner === store;
  return {
    items: view.items, compactBuffer: view.compactBuffer, liveCompact: view.liveCompact,
    streamingCode: view.streamingCode, connectionState,
    turnActive: view.working, awaitingPickup: false, settlingIdle: false, runtimeCoordinates: true,
    snapshotRevision: 0, readSnapshotRevision: () => 0,
    sourceReady: ready, isLoading: !ready && error === null, isRefetching: false,
    error, isFetching: !ready && error === null, loadingNewer: false, retryTimeline,
    hasMoreOlder: view.hasMoreOlder, loadingOlder, readerLoadingOlder: loadingOlder,
    loadOlder, loadAround, cancelBackgroundOlderLoad, retainedItemsMax: 250,
  };
}
