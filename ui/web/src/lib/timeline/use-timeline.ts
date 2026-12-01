// The selected conversation owns one HTTP tail snapshot and one live view.
// Switching freezes the reading window in QueryClient and releases live ownership.
// Snapshot reads and history pages abort when their selection loses ownership.
// A retained window renders instantly on a switch back; the shared reconcile
// (agent-reconcile.ts) refreshes the trio with one read on every re-attach.

"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { startTransition, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { useApi, useWallNow } from "../transport/transport-context";
import {
  beginSnapshotRead,
  completeExternalSnapshotRead,
  completeSnapshotRead,
  readSnapshotWatermark,
  useAgentReconcile,
  useSnapshotReadRevision,
} from "../agents/agent-reconcile";
import { useDisplayLimit } from "../format/display-limits";
import { useAgentReadRepair } from "../agents/use-agent-read-repair";
import { errMsg } from "../contracts/errors";
import {
  inspectLiveQueryKey,
  type BackendTimelineItem,
  type ConnectionEvent,
  type ConnectionState,
  type SystemEvent,
  type TimelineResponse,
} from "../contracts/types";
import { noteTurnStart } from "../format/interaction-timing";
import type { CompactTransitionBuffer } from "../layout/compact-transition";
import type { LiveCompact } from "./timeline-store";
import { CONVERSATION_RETENTION_MS } from "../layout/switch-budget";
import { useAgentEventStream } from "../transport/useEventStream";
import {
  awaitingPickup,
  computeOlderPageLimit,
  findOldestTimelineCursor,
  hasUnsettledClock,
  isStreamingDelta,
  startsTurn,
  type OlderLoadOrigin,
  type OlderSegmentLoadResult,
} from "./timeline-plan";
import { useTimelineStore } from "./timeline-store";
import { useCompactHistoryRetention } from "./use-compact-history-retention";

export type { ConnectionState } from "../contracts/types";
// meiva:note
// The paging contract is public through this module and only through it:
// `lib/timeline/timeline-plan.ts` is the internal planner, so a caller outside
// the library (components/timeline) names the origin here rather than reaching
// into the planner.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
export type { OlderLoadOrigin } from "./timeline-plan";

const OLDER_BASE_LIMIT = 50;
const RETAINED_ITEMS_FALLBACK = 250;
const EMPTY_ITEMS: BackendTimelineItem[] = [];
const timelineRuntime: {
  runTransition: (cb: () => void) => void;
} = {
  runTransition: startTransition,
};

export function setTimelineTransitionForTest(runner?: (cb: () => void) => void): void {
  timelineRuntime.runTransition = runner ?? startTransition;
}

export interface UseTimelineResult {
  items: BackendTimelineItem[];
  compactBuffer: CompactTransitionBuffer | null;
  liveCompact?: LiveCompact | null;
  /** Whether the last agent_code is streaming — drives the code row live reveal and PythonCode data-streaming */
  streamingCode: boolean;
  /** SSE connection state — when agentId=null, keeps the initial value (no subscription, no banner). */
  connectionState: ConnectionState;
  /** Whether the current turn is running — derived from the SSE
   *  event stream; the composer button uses it to switch between
   *  send / stop as the selected conversation progresses. Turn boundaries:
   *    start: inbound_arrived / chat_start / code_start / reasoning_start /
   *           exec_start
   *           (chat/code/reasoning/exec)
   *    end:   llm_done / exec_output / cancelled / error / SSE closed
   *  Multi-step: briefly false between exec_output → next *_start,
   *  which matches the agent's real state (agent is idle waiting for
   *  the next step at that moment).
   *  ~100ms (network RTT) between send and inbound_arrived: the button
   *  still shows send; accept this delay in exchange for "the message
   *  renders as a single envelope-wrap" cleanness. */
  turnActive: boolean;
  runtimeCoordinates?: boolean;
  loadAround?: (seq: string) => void;
  awaitingPickup: boolean;
  settlingIdle: boolean;
  snapshotRevision: number;
  readSnapshotRevision: (agentId: number) => number;
  // meiva:note
  // Cached rows can paint immediately. Initial loading and restoration await
  // this selection's accepted authoritative read, including an empty response.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  isLoading: boolean;
  sourceReady: boolean;
  /** Background refresh in flight — during stale-while-revalidate;
   *   data is already displayed at this point. */
  isRefetching: boolean;
  /** The authoritative read failed; retained rows remain available. */
  error: Error | null;
  isFetching: boolean;
  loadingNewer: boolean;
  retryTimeline: () => void;
  /** Whether older items exist before the oldest loaded one — the timeline
   *   shows a scroll-up affordance only when true. */
  hasMoreOlder: boolean;
  /** An older-window fetch is in flight (scroll-up). */
  loadingOlder: boolean;
  // meiva:note
  // The reader's own older-page read — the loading strip above the messages
  // presents this, never `loadingOlder`. That flag is the concurrency guard
  // four callers hold, and two of them read history nobody pulled for.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  readerLoadingOlder: boolean;
  // meiva:note
  // Fetch the previous window of older items and prepend them, recording who
  // asked: only a `reader` origin presents the loading strip. No-op when
  // already loading or no older items remain.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  loadOlder: (origin: OlderLoadOrigin) => void;
  cancelBackgroundOlderLoad: () => boolean;
  retainedItemsMax: number;
}

export function useTimeline(
  agentId: number | null,
  showError: (msg: string) => void,
  agentStatus?: string,
  agentHarness?: string,
  enabled = true,
): UseTimelineResult {
  const api = useApi();
  const wallNow = useWallNow();
  const queryClient = useQueryClient();

  const { isVisible } = useAgentReadRepair("timeline", agentId);
  const { requestReconcile, abortReconcile, isReconciling, readRevision, reconcileTimelineSeq } = useAgentReconcile(agentId);
  // meiva:note
  // A retained layout has no authority for a new selection. Each visit owns
  // its head request and the accepted composed-read handoff independently.
  // meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
  const [selection, setSelection] = useState(() => ({ agentId, baseline: readRevision }));
  if (selection.agentId !== agentId) setSelection({ agentId, baseline: readRevision });
  const owner = useRef<typeof selection | null>(selection);
  const [headReceipt, setHeadReceipt] = useState<{ selection: typeof selection; data: TimelineResponse; epoch: number; seq: number; readSeq: number } | null>(null);
  const [qualified, setQualified] = useState<typeof selection | null>(null);
  const appliedReceipt = useRef<typeof headReceipt>(null);
  const lastAppliedReadRevisionRef = useRef<{ selection: typeof selection; rev: number }>({
    selection,
    rev: selection.baseline,
  });
  const fetchSeqRef = useRef(0);
  const [idleSettle, setIdleSettle] = useState<{
    agentId: number | null;
    status: string | undefined;
    waiting: boolean;
    immediateToken: number;
  }>({
    agentId,
    status: agentStatus,
    waiting: false,
    immediateToken: 0,
  });
  let settlingIdle = idleSettle.waiting;
  let immediateToken = idleSettle.immediateToken;
  if (idleSettle.agentId !== agentId) {
    settlingIdle = false;
    setIdleSettle({ agentId, status: agentStatus, waiting: false, immediateToken });
  } else if (idleSettle.status !== agentStatus) {
    const leftRunning = idleSettle.status === "running" && agentStatus !== undefined && agentStatus !== "running";
    settlingIdle = leftRunning && isVisible;
    if (leftRunning && !isVisible) immediateToken += 1;
    setIdleSettle({ agentId, status: agentStatus, waiting: settlingIdle, immediateToken });
  } else if (idleSettle.waiting && !isVisible) {
    settlingIdle = false;
    setIdleSettle({ agentId, status: agentStatus, waiting: false, immediateToken });
  }
  const pendingIdleSettle = useRef<{ selection: typeof selection; minSeq: number; at: number } | null>(null);
  const handledImmediateToken = useRef(0);
  useLayoutEffect(() => { owner.current = selection; return () => { owner.current = null; }; }, [selection]);
  const olderRequest = useRef<{ controller: AbortController; origin: OlderLoadOrigin } | null>(null);
  // meiva:note
  // Whether the older-page read now in flight is the reader's own. Recorded
  // where the request begins, because that is the only place that knows: every
  // automatic fill and the reader's gesture arrive through the same call. The
  // strip presents this, never the bare in-flight flag — keying it on the flag
  // showed a ring for the cold fill and for compact-history retention, and each
  // such load mounted a fresh ring, so the animation restarted instead of
  // turning (user report 2026-10-29).
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/loading-ring.md
  const [readerOrigin, setReaderOrigin] = useState(false);
  const timelineQuery = useQuery({
    queryKey: ["timeline", agentId] as const,
    queryFn: async ({ signal }) => {
      if (agentId === null) throw new Error("A timeline read requires an agent");
      const epoch = useTimelineStore.getState().compactEpoch;
      const seq = ++fetchSeqRef.current;
      const readSeq = beginSnapshotRead(queryClient, "timeline", agentId);
      try {
        const data = await api.getTimeline(agentId, { signal });
        if (signal.aborted) {
          if (fetchSeqRef.current === seq && owner.current === selection && pendingIdleSettle.current?.selection === selection) {
            const at = pendingIdleSettle.current.at;
            pendingIdleSettle.current = null;
            useTimelineStore.getState().settleTurn(at);
            setIdleSettle((cur) => (cur.waiting ? { ...cur, waiting: false } : cur));
          }
          return data;
        }
        if (owner.current === selection) setHeadReceipt({ selection, data, epoch, seq, readSeq });
        return data;
      } catch (error) {
        const noReplacementFetch = !signal.aborted || fetchSeqRef.current === seq;
        if (noReplacementFetch && owner.current === selection && pendingIdleSettle.current?.selection === selection) {
          const at = pendingIdleSettle.current.at;
          pendingIdleSettle.current = null;
          useTimelineStore.getState().settleTurn(at);
          setIdleSettle((cur) => (cur.waiting ? { ...cur, waiting: false } : cur));
        }
        throw error;
      }
    },
    enabled: agentId !== null && isVisible,
    // A retained window is also fresh (task #3900 batch 2): switching back
    // seeds from cache and paints immediately, and the switch itself fires
    // no read — RQ auto-reads a key switch only when the target key is
    // stale. The one refresh is the re-attach reconcile
    // (agent-reconcile.ts); SSE invalidations still refetch explicitly.
    staleTime: CONVERSATION_RETENTION_MS,
    gcTime: CONVERSATION_RETENTION_MS,
    refetchOnMount: false,
  });

  useEffect(() => {
    if (!isVisible && agentId !== null) {
      olderRequest.current?.controller.abort();
      olderRequest.current = null;
      useTimelineStore.setState({ loadingOlder: false });
      useTimelineStore.getState().invalidateCompactEpoch();
    }
    return () => {
      olderRequest.current?.controller.abort();
      olderRequest.current = null;
    };
  }, [agentId, isVisible]);

  // -- Subscribe to timeline state from the Zustand store --
  const activeThreadId = useTimelineStore((s) => s.activeThreadId);
  const items = useTimelineStore((s) => s.items);
  const snapshotReady = useTimelineStore((s) => s.snapshotReady);
  const timelineReadRevision = useSnapshotReadRevision("timeline", agentId);
  const compactBuffer = useTimelineStore((s) => s.compactBuffer);
  const compactEpoch = useTimelineStore((s) => s.compactEpoch);
  const streamingCode = useTimelineStore((s) => s.streamingCode);
  const connectionState = useTimelineStore((s) => s.connectionState);
  const turnActive = useTimelineStore((s) => s.turnActive);
  const turnRunning = useTimelineStore((s) => s.turnRunning);
  const arrivedInboundIds = useTimelineStore((s) => s.arrivedInboundIds);
  const processSseEvent = useTimelineStore((s) => s.processSseEvent);
  const processSseEventBatch = useTimelineStore((s) => s.processSseEventBatch);
  const processConnectionEvent = useTimelineStore((s) => s.processConnectionEvent);
  const reloadSnapshot = useTimelineStore((s) => s.reloadSnapshot);
  const switchThread = useTimelineStore((s) => s.switchThread);
  const clearPartialFlags = useTimelineStore((s) => s.clearPartialFlags);
  const hasMoreOlder = useTimelineStore((s) => s.hasMoreOlder);
  const loadingOlder = useTimelineStore((s) => s.loadingOlder);
  const beginLoadOlder = useTimelineStore((s) => s.beginLoadOlder);
  const prependOlder = useTimelineStore((s) => s.prependOlder);

  // parse-failed dedupe: toast the same error message only once per
  // thread to prevent schema drift on high-frequency events (e.g.
  // code_delta) from flooding the toast slot and crowding out other
  // errors. Reset on the open event (new connection resets noisy state).
  const seenParseErrors = useRef<Set<string>>(new Set());

  const compactPending = useRef(false);

  const lastAppliedDataRef = useRef<TimelineResponse | null>(null);
  type ReadingWindow = Pick<ReturnType<typeof useTimelineStore.getState>, "items" | "compactBuffer" | "hasMoreOlder" | "currentEpoch">;

  useLayoutEffect(() => {
    seenParseErrors.current.clear();
    compactPending.current = false;
    const cached = agentId === null ? null :
      queryClient.getQueryData<TimelineResponse>(["timeline", agentId]);
    queryClient.setQueryDefaults(["timeline-reading-window"], { gcTime: CONVERSATION_RETENTION_MS });
    const retained = agentId === null ? undefined : queryClient.getQueryData<ReadingWindow>(["timeline-reading-window", agentId]);
    switchThread(agentId, retained?.items ?? cached?.items ?? null, retained?.hasMoreOlder ?? cached?.has_more ?? false, retained?.compactBuffer, retained ? retained.currentEpoch : cached?.current_epoch ?? null);
    lastAppliedDataRef.current = cached ?? null;
    if (agentId !== null) queryClient.removeQueries({ queryKey: ["timeline-reading-window", agentId], exact: true });
    return () => {
      const view = useTimelineStore.getState();
      if (agentId !== null && view.activeThreadId === agentId && view.items.length > 0) {
        queryClient.setQueryData<ReadingWindow>(["timeline-reading-window", agentId], {
          items: view.items, compactBuffer: view.compactBuffer, hasMoreOlder: view.hasMoreOlder, currentEpoch: view.currentEpoch,
        });
      }
      switchThread(null, null, false);
    };
  }, [agentId, queryClient, switchThread]);

  useEffect(() => {
    if (agentId === null) return;
    // meiva:note
    // The passive coordinator subscription exists before this cached-entry
    // request joins the normal open burst. Cold reads keep their query owner.
    // meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
    if (queryClient.getQueryData(["timeline", agentId]) !== undefined) requestReconcile();
  }, [agentId, queryClient, requestReconcile]);

  // Apply each distinct authoritative response once.
  useEffect(() => {
    if (!timelineQuery.data || agentId == null) return;
    const rawReceipt = headReceipt?.selection === selection && headReceipt !== appliedReceipt.current ? headReceipt : null;
    const receipt = rawReceipt !== null && rawReceipt.epoch === useTimelineStore.getState().compactEpoch ? rawReceipt : null;
    const data = receipt?.data ?? timelineQuery.data;
    const matchedPending = pendingIdleSettle.current?.selection === selection &&
      rawReceipt !== null && rawReceipt.seq >= pendingIdleSettle.current.minSeq
      ? pendingIdleSettle.current
      : null;
    const settle = receipt !== null ? matchedPending : null;
    const prevReadRev = lastAppliedReadRevisionRef.current.selection === selection
      ? lastAppliedReadRevisionRef.current.rev
      : selection.baseline;
    const reconcileCompleted = readRevision > prevReadRev;
    const completion = receipt !== null || (readRevision > selection.baseline && qualified !== selection);
    let settled = false;
    if (completion || reconcileCompleted || data !== lastAppliedDataRef.current) {
      const applied = reloadSnapshot(data.items, data.msg_count, data.has_more, data.current_epoch ?? null, settle?.at);
      if (applied) {
        lastAppliedDataRef.current = data;
        if (receipt) appliedReceipt.current = receipt;
        if (reconcileCompleted) lastAppliedReadRevisionRef.current = { selection, rev: readRevision };
        const appliedSeq = receipt !== null && reconcileCompleted && reconcileTimelineSeq > 0
          ? Math.max(receipt.readSeq, reconcileTimelineSeq)
          : receipt !== null
            ? receipt.readSeq
            : reconcileCompleted && reconcileTimelineSeq > 0
              ? reconcileTimelineSeq
              : undefined;
        if (appliedSeq !== undefined) {
          completeSnapshotRead(queryClient, "timeline", agentId, appliedSeq, false);
        } else {
          completeExternalSnapshotRead(queryClient, "timeline", agentId);
        }
        if (completion) setQualified(selection);
        if (settle !== null) {
          settled = true;
          pendingIdleSettle.current = null;
          setIdleSettle((cur) => (cur.waiting ? { ...cur, waiting: false } : cur));
        }
      }
    }
    if (matchedPending !== null && !settled) {
      pendingIdleSettle.current = null;
      useTimelineStore.getState().settleTurn(matchedPending.at);
      setIdleSettle((cur) => (cur.waiting ? { ...cur, waiting: false } : cur));
    }
  }, [timelineQuery.data, agentId, queryClient, reloadSnapshot, headReceipt, readRevision, reconcileTimelineSeq, selection, qualified]);

  // -- React Query error → toast + clear partial flags --
  useEffect(() => {
    if (timelineQuery.error) {
      showError(`Failed to load timeline: ${errMsg(timelineQuery.error)}`);
      clearPartialFlags();
    }
  }, [timelineQuery.error, showError, clearPartialFlags]);

  // Compaction changes the selected read models; inactive views own no work.
  const trackCompactForInvalidation = useCallback(
    (ev: SystemEvent) => {
      if (agentId === null || ev.agent_id !== agentId) return;
      if (ev.role === "inbound_arrived" || ev.role === "inbound_committed") {
        void queryClient.invalidateQueries({ queryKey: ["timeline", ev.agent_id] });
      } else if (ev.role === "agent_updated") {
        const st = useTimelineStore.getState();
        if (st.turnActive || hasUnsettledClock(st.items)) {
          void queryClient.invalidateQueries({ queryKey: ["timeline", ev.agent_id] });
        }
      } else if (ev.role === "compact_done") {
        compactPending.current = true;
        olderRequest.current?.controller.abort();
        olderRequest.current = null;
        if (pendingIdleSettle.current !== null) {
          const at = pendingIdleSettle.current.at;
          pendingIdleSettle.current = null;
          useTimelineStore.getState().settleTurn(at);
          setIdleSettle((cur) => (cur.waiting ? { ...cur, waiting: false } : cur));
        }
        void queryClient.cancelQueries({ queryKey: ["timeline", agentId], exact: true });
        // meiva:note
        // Same reason the timeline query's own fetch is cancelled above: a
        // composed reconcile read started before the compact must not land
        // its pre-compact snapshot after the post-compact window.
        abortReconcile();
      } else if (
        ev.role === "timeline_snapshot" &&
        Array.isArray(ev.items) &&
        ev.items.length > 0 &&
        compactPending.current
      ) {
        compactPending.current = false;
        void queryClient.invalidateQueries({ queryKey: ["timeline", ev.agent_id] });
        void queryClient.invalidateQueries({
          queryKey: inspectLiveQueryKey(ev.agent_id),
        });
        void queryClient.invalidateQueries({ queryKey: ["agent-inspect", ev.agent_id] });
        void queryClient.invalidateQueries({ queryKey: ["pending", ev.agent_id] });
        void queryClient.invalidateQueries({ queryKey: ["token-usage", ev.agent_id] });
      }
    },
    [agentId, queryClient, abortReconcile],
  );

  // Streaming-delta roles — rendered through startTransition so a burst of
  // chunks never blocks UI interactions (shared by the per-event and batch
  // paths; a batch containing ANY delta renders as a transition — a lifecycle
  // event in the same frame is delayed by at most one transition commit).
  const onSystemEvent = useCallback(
    (ev: SystemEvent) => {
      // meiva:note
      // token_usage is owned solely by useTokenUsage (its own processSseEvent
      // call on the same shared AgentEventStreamProvider). The timeline slice
      // must not also forward it — otherwise every token_usage event writes the
      // token state twice (R10 double-processing). It carries nothing the
      // timeline renders: applySystemEvent treats token_usage as a no-op.
      if (ev.role === "token_usage") return;
      if (startsTurn(ev)) noteTurnStart(ev.agent_id, wallNow());

      const apply = () => processSseEvent(ev, wallNow());
      if (isStreamingDelta(ev)) {
        timelineRuntime.runTransition(apply);
      } else {
        apply();
      }
      trackCompactForInvalidation(ev);
    },
    [processSseEvent, trackCompactForInvalidation, wallNow],
  );

  // Frame-batch delivery: the provider calls this ONCE per SSE frame with
  // every event in it, and the whole frame folds in one store set() (one
  // notification + one render) instead of one set() per event. This is the
  // subscriber-level half of the streaming render fix — one active agent can
  // still produce many deltas per second, and the per-event path turned every
  // one into a render/layout pass on the home page.
  const onSystemEventBatch = useCallback(
    (events: SystemEvent[]) => {
      // meiva:note
      // token_usage belongs to useTokenUsage's own per-event subscriber.
      const filtered = events.filter((ev) => ev.role !== "token_usage");
      if (filtered.length === 0) return;
      for (const ev of filtered) {
        if (startsTurn(ev)) noteTurnStart(ev.agent_id, wallNow());
      }
      const hasStreaming = filtered.some((ev) => isStreamingDelta(ev));
      const apply = () => processSseEventBatch(filtered, wallNow());
      if (hasStreaming) {
        timelineRuntime.runTransition(apply);
      } else {
        apply();
      }
      for (const ev of filtered) {
        trackCompactForInvalidation(ev);
      }
    },
    [processSseEventBatch, trackCompactForInvalidation, wallNow],
  );

  const onConnectionEvent = useCallback(
    (ev: ConnectionEvent) => {
      switch (ev.type) {
        case "open":
          if (useTimelineStore.getState().compactBuffer) olderRequest.current?.controller.abort();
          processConnectionEvent({ type: "open" });
          if (olderRequest.current?.controller.signal.aborted) {
            olderRequest.current = null;
            useTimelineStore.setState({ loadingOlder: false });
          }
          seenParseErrors.current.clear();
          // meiva:note
          // Opening during an initial/ongoing read cannot trust that read
          // to cover the subscription gap; require a trailing read — the
          // shared composed reconcile joins in-flight reads, then refreshes
          // all three conversation models with one request.
          requestReconcile();
          // meiva:note
          // A compact whose post-compact snapshot was lost in the gap is now
          // covered by the reconnect reconcile — drop any pending marker so a
          // later snapshot does not double-invalidate.
          compactPending.current = false;
          return;
        case "reconnecting":
          processConnectionEvent({ type: "reconnecting" });
          return;
        case "closed":
          processConnectionEvent({ type: "closed" });
          return;
        case "parse-failed": {
          const key = String(ev.error);
          if (seenParseErrors.current.has(key)) return;
          seenParseErrors.current.add(key);
          showError(`SSE event parse failed: ${key}`);
          return;
        }
      }
    },
    [showError, processConnectionEvent, requestReconcile],
  );

  useAgentEventStream(onSystemEvent, onConnectionEvent, onSystemEventBatch, enabled);

  // Scroll-up base window: display.timeline_history_page_base, read at runtime
  // from /api/config; the baked OLDER_BASE_LIMIT holds until the read lands.
  const olderBaseLimit = useDisplayLimit("MEIVA_TIMELINE_HISTORY_PAGE_BASE", OLDER_BASE_LIMIT);
  // Selected-thread follower fuse, resolved through the same config read.
  const retainedItemsMax = useDisplayLimit("MEIVA_TIMELINE_RETAINED_ITEMS_MAX", RETAINED_ITEMS_FALLBACK);

  // -- Scroll-up: fetch + prepend the previous window of older items --
  // Reads live store state via getState() (not the subscribed values) so
  // the callback stays stable and never fires on stale closures. The cursor
  // is the oldest item with a stable backend id (ephemeral `_marker.*` items
  // the backend doesn't know are skipped).
  // A completed page with has_more=false is terminal. A false store flag
  // before the post-compact GET settles is only unready, never exhaustion.
  const loadOlderSegment = useCallback(async (origin: OlderLoadOrigin): Promise<OlderSegmentLoadResult> => {
    if (agentId == null || !isVisible) return "aborted";
    const st = useTimelineStore.getState();
    if (st.activeThreadId !== agentId) return "aborted";
    const ownerEpoch = st.compactEpoch;
    if (!st.hasMoreOlder || st.loadingOlder) return "unready";
    const oldest = findOldestTimelineCursor(st.items);
    if (oldest === undefined) return "unready";
    // meiva:note
    // Exponential growth: first fetch N, second 2N, third 4N, … capped at 1000
    // (the endpoint's protective le — a constant, not config).
    const limit = computeOlderPageLimit(olderBaseLimit, st.olderFetchCount);
    const controller = new AbortController();
    const request = { controller, origin };
    olderRequest.current = request;
    setReaderOrigin(origin === "reader");
    beginLoadOlder();
    try {
      const page = await api.getTimeline(agentId, { before: oldest.item_id, limit, signal: controller.signal });
      if (olderRequest.current === request) olderRequest.current = null;
      // meiva:note
      // Agent switch mid-flight: drop the result so it can't contaminate
      // the now-active thread (switchThread already cleared loadingOlder).
      if (
        controller.signal.aborted ||
        useTimelineStore.getState().activeThreadId !== agentId ||
        useTimelineStore.getState().compactEpoch !== ownerEpoch
      ) return "aborted";
      prependOlder(page.items, page.has_more);
      useTimelineStore.getState().incrementOlderFetchCount();
      return useTimelineStore.getState().hasMoreOlder ? "loaded" : "exhausted";
    } catch (e: unknown) {
      if (olderRequest.current === request) olderRequest.current = null;
      if (
        controller.signal.aborted ||
        useTimelineStore.getState().activeThreadId !== agentId ||
        useTimelineStore.getState().compactEpoch !== ownerEpoch
      ) return "aborted";
      useTimelineStore.setState({ loadingOlder: false });
      showError(`Failed to load older messages: ${errMsg(e)}`);
      return "failed";
    }
  }, [api, agentId, isVisible, beginLoadOlder, prependOlder, showError, olderBaseLimit]);
  const loadOlder = useCallback(
    (origin: OlderLoadOrigin) => { void loadOlderSegment(origin); },
    [loadOlderSegment],
  );
  const cancelBackgroundOlderLoad = useCallback((): boolean => {
    const current = olderRequest.current;
    if (current?.origin !== "background") return false;
    olderRequest.current = null;
    current.controller.abort();
    useTimelineStore.setState({ loadingOlder: false });
    return true;
  }, []);
  const { refetch } = timelineQuery;
  const retryTimeline = useCallback(() => {
    void refetch();
  }, [refetch]);

  // Compact-history retention (task #3698; user ruling 2026-09-17): after a
  // compact wholesale-replace lands on this thread, re-attach the previous
  // session(s) — the logic lives in use-compact-history-retention.ts.
  useCompactHistoryRetention({
    agentId,
    isVisible,
    loadOlderSegment,
    hasMoreOlder,
    loadingOlder,
    itemCount: items.length,
    compactEpoch,
    compactTailReady: compactBuffer?.tailReady ?? false,
    retainedItemsMax,
  });

  const harnessRef = useRef<{ id: number | null; harness: string | undefined }>({ id: agentId, harness: agentHarness });
  useEffect(function restartOnHarnessSwitch() {
    const prev = harnessRef.current;
    harnessRef.current = { id: agentId, harness: agentHarness };
    if (agentId === null || prev.id !== agentId) return;
    if (prev.harness === undefined || agentHarness === undefined || prev.harness === agentHarness) return;
    olderRequest.current?.controller.abort();
    olderRequest.current = null;
    lastAppliedDataRef.current = null;
    switchThread(agentId, null, false);
    requestReconcile();
  }, [agentId, agentHarness, switchThread, requestReconcile]);

  useEffect(function settleOnAgentIdle() {
    if (agentId === null || agentStatus === undefined || agentStatus === "running") {
      pendingIdleSettle.current = null;
      return;
    }
    const st = useTimelineStore.getState();
    if (immediateToken !== handledImmediateToken.current) {
      handledImmediateToken.current = immediateToken;
      pendingIdleSettle.current = null;
      st.settleTurn(wallNow());
      void queryClient.invalidateQueries({ queryKey: ["timeline", agentId] });
      return;
    }
    if (settlingIdle) {
      if (pendingIdleSettle.current?.selection === selection) return;
      pendingIdleSettle.current = { selection, minSeq: fetchSeqRef.current + 1, at: wallNow() };
      void refetch({ cancelRefetch: true });
      return;
    }
    if (pendingIdleSettle.current !== null) {
      const at = pendingIdleSettle.current.at;
      pendingIdleSettle.current = null;
      st.settleTurn(at);
      return;
    }
    if (!st.turnActive && hasUnsettledClock(st.items)) {
      st.settleTurn(wallNow());
    }
  }, [agentId, agentStatus, immediateToken, queryClient, refetch, selection, settlingIdle, wallNow]);

  const readSnapshotRevision = useCallback(
    (id: number) => readSnapshotWatermark(queryClient, "timeline", id),
    [queryClient],
  );
  const selected = activeThreadId === agentId;
  const retained = selected || agentId === null ? undefined : queryClient.getQueryData<ReadingWindow>(["timeline-reading-window", agentId]);
  return {
    items: selected ? items : retained?.items ?? timelineQuery.data?.items ?? EMPTY_ITEMS,
    compactBuffer: selected ? compactBuffer : retained?.compactBuffer ?? null,
    streamingCode: selected && streamingCode,
    connectionState,
    turnActive: selected && turnActive,
    awaitingPickup: selected && awaitingPickup(turnRunning, arrivedInboundIds, items),
    settlingIdle: selected && settlingIdle,
    snapshotRevision: selected && agentId !== null ? timelineReadRevision : 0,
    readSnapshotRevision,
    sourceReady: selected && qualified === selection && snapshotReady,
    isLoading: timelineQuery.isLoading || (agentId !== null && !timelineQuery.error && (qualified !== selection || !snapshotReady)),
    isRefetching: timelineQuery.isRefetching || isReconciling,
    error: timelineQuery.error,
    isFetching: timelineQuery.isFetching || isReconciling,
    loadingNewer: selected && isReconciling,
    retryTimeline,
    hasMoreOlder: selected ? hasMoreOlder : retained?.hasMoreOlder ?? timelineQuery.data?.has_more ?? false,
    loadingOlder: selected && loadingOlder,
    readerLoadingOlder: selected && loadingOlder && readerOrigin,
    loadOlder,
    cancelBackgroundOlderLoad,
    retainedItemsMax,
  };
}
