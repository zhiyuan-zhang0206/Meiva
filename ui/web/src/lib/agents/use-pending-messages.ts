// usePendingMessages — the queue of chat inbounds the agent has not
// claimed yet (status='pending'), shown as a compact strip above the
// composer.
//
// Source of truth is the server: GET /api/agents/{id}/pending returns only
// status='pending' rows. We never hold a hand-rolled local list — instead
// we refetch on the SSE events that change the queue (a new inbound was
// enqueued, or the agent started a turn / committed, which claims the
// pending batch). Because the GET filters status='pending' server-side, a
// claimed/committed message simply drops out on the next refetch. This
// deliberately avoids client-side add/remove/dedup bookkeeping (the class
// of races that makes optimistic timeline updates fragile).
//
// meiva:note
// One gap is presentation-only: an external-harness chat stays in the server's
// list (status 'pending', or 'claimed' while the harness holds it) until the
// provider confirms it, and the timeline can already carry the same inbound
// when the two reads land at different moments (task #3683) — the message would
// render in both surfaces. `withoutTimelineDuplicates` drops those twins at the
// render site; the server list stays authoritative.

"use client";

import { type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useSyncExternalStore } from "react";

import { useApi } from "../transport/transport-context";
import { useAgentReconcile } from "./agent-reconcile";
import { useAgentReadRepair } from "./use-agent-read-repair";
import { CONVERSATION_RETENTION_MS } from "../layout/switch-budget";
import { isEventForThread } from "../fold";
import type { PendingInbound, SystemEvent } from "../contracts/types";
import type { ConnectionEvent } from "../transport/useEventStream";
import { useAgentEventStream } from "../transport/useEventStream";

// Roles that change the pending set: inbound_arrived adds one; a turn
// starting (the agent claims the whole pending batch) or inbound_committed
// removes them (they leave status='pending' and show in the timeline).
//
// Two tiers by frequency:
//  - inbound_arrived / inbound_committed each change the set by one and fire at
//    most once per message → refetch immediately so the strip stays responsive.
//  - the *_start roles fire repeatedly across a multi-step turn, yet the batch
//    is claimed exactly once (at the first start). Refetching per start was the
//    R11 storm; collapse the burst into a coalesced read with a fixed deadline instead.
const IMMEDIATE_REFETCH_ROLES: readonly SystemEvent["role"][] = Object.freeze([
  "inbound_arrived",
  "inbound_committed",
]);
const TURN_START_ROLES: readonly SystemEvent["role"][] = Object.freeze([
  "chat_start",
  "code_start",
  "reasoning_start",
  "exec_start",
]);

// meiva:note
// Drop pending inbounds already visible in the timeline (task #3683). An external-harness chat
// leaves the server's pending list only once the provider confirms it, so the strip could show a
// message the timeline already carries when the reads land at different moments. The conversation
// wins.
export function withoutTimelineDuplicates(
  pending: readonly PendingInbound[],
  timelineItems: readonly { readonly inbound_id: number | null }[],
): PendingInbound[] {
  const inTimeline = new Set<number>();
  for (const item of timelineItems) {
    if (item.inbound_id !== null) inTimeline.add(item.inbound_id);
  }
  return pending.filter((p) => !inTimeline.has(p.id));
}

export interface PendingMessagesState {
  items: PendingInbound[];
  updateCount: number;
  isFetching: boolean;
  readUpdateCount: (agentId: number) => number;
}

interface PendingRevState {
  nextSeq: number;
  completed: Map<number, number>;
  lastDataCount: Map<number, number>;
  expectedDataCount: Map<number, number>;
}

const pendingRevByClient = new WeakMap<QueryClient, PendingRevState>();

function pendingRevState(client: QueryClient): PendingRevState {
  let state = pendingRevByClient.get(client);
  if (!state) {
    state = { nextSeq: 0, completed: new Map(), lastDataCount: new Map(), expectedDataCount: new Map() };
    pendingRevByClient.set(client, state);
  }
  return state;
}

function syncPendingDataCount(client: QueryClient, agentId: number): number {
  const tracker = pendingRevState(client);
  const count = client.getQueryState(["pending", agentId])?.dataUpdateCount ?? 0;
  const prevCount = tracker.lastDataCount.get(agentId) ?? 0;
  if (count > prevCount) {
    tracker.lastDataCount.set(agentId, count);
    if (count !== tracker.expectedDataCount.get(agentId)) {
      const seq = ++tracker.nextSeq;
      tracker.completed.set(agentId, Math.max(tracker.completed.get(agentId) ?? 0, seq));
    }
  }
  return tracker.completed.get(agentId) ?? 0;
}

export function usePendingMessagesState(
  agentId: number | null,
  showError: (msg: string) => void,
): PendingMessagesState {
  const api = useApi();
  const queryClient = useQueryClient();
  const { isVisible, requestRepair } = useAgentReadRepair("pending", agentId);
  const { requestReconcile } = useAgentReconcile(agentId);
  const seenParseErrors = useRef<Set<string>>(new Set());

  const query = useQuery({
    queryKey: ["pending", agentId] as const,
    queryFn: async ({ signal }) => {
      if (agentId === null) throw new Error("A pending read requires an agent");
      const tracker = pendingRevState(queryClient);
      const seq = ++tracker.nextSeq;
      const data = await api.getPendingMessages(agentId, signal);
      tracker.completed.set(agentId, Math.max(tracker.completed.get(agentId) ?? 0, seq));
      const nextCount = (queryClient.getQueryState(["pending", agentId])?.dataUpdateCount ?? 0) + 1;
      tracker.expectedDataCount.set(agentId, nextCount);
      return data;
    },
    enabled: agentId !== null && isVisible,
    // A retained queue is also fresh (task #3900 batch 2): a switch back
    // shows it immediately and fires no read of its own — RQ auto-reads a
    // key switch only when the target key is stale. The one refresh is the
    // re-attach reconcile (agent-reconcile.ts); the queue's own event
    // invalidations (inbound/turn roles below) still refetch explicitly.
    staleTime: CONVERSATION_RETENTION_MS,
    gcTime: CONVERSATION_RETENTION_MS,
    refetchOnMount: false,
  });

  const onEvent = useCallback(
    (ev: SystemEvent) => {
      if (agentId == null || !isEventForThread(ev, agentId)) return;
      // A fresh inbound / a commit changes the set once and is low-frequency —
      // refetch now so the strip reflects it without lag.
      if (IMMEDIATE_REFETCH_ROLES.includes(ev.role)) {
        requestRepair();
        return;
      }
      // Repeated turn starts share a fixed repair deadline. A start during
      // the read leaves one trailing repair instead of starving the strip.
      if (TURN_START_ROLES.includes(ev.role)) requestRepair(false);
    },
    [agentId, requestRepair],
  );

  const onConnectionEvent = useCallback(
    (ev: ConnectionEvent) => {
      // Banner/closed states are owned by useTimeline on the same shared
      // connection; reopening refreshes the REST snapshot, and parse failures are
      // surfaced (deduped) so schema drift doesn't fail silently.
      switch (ev.type) {
        case "open":
          // The shared composed reconcile refreshes the queue (and the other
          // two conversation models) with one request on re-attach.
          requestReconcile();
          return;
        case "parse-failed": {
          const key = String(ev.error);
          if (seenParseErrors.current.has(key)) return;
          seenParseErrors.current.add(key);
          showError(`Pending SSE parse failed: ${key}`);
          return;
        }
        case "reconnecting":
        case "closed":
          return;
      }
    },
    [requestReconcile, showError],
  );

  useAgentEventStream(onEvent, onConnectionEvent);

  const subscribePending = useCallback(
    (onStoreChange: () => void) =>
      queryClient.getQueryCache().subscribe((event) => {
        const key: unknown = event.query.queryKey;
        if (!Array.isArray(key) || key[0] !== "pending" || typeof key[1] !== "number") return;
        syncPendingDataCount(queryClient, key[1]);
        if (key[1] === agentId) onStoreChange();
      }),
    [agentId, queryClient],
  );
  const updateCount = useSyncExternalStore(
    subscribePending,
    () => (agentId === null ? 0 : (pendingRevState(queryClient).completed.get(agentId) ?? 0)),
    () => 0,
  );
  const readUpdateCount = useCallback(
    (id: number) => {
      syncPendingDataCount(queryClient, id);
      const tracker = pendingRevState(queryClient);
      return Math.max(tracker.nextSeq, tracker.completed.get(id) ?? 0);
    },
    [queryClient],
  );

  return {
    items: query.data ?? [],
    updateCount,
    isFetching: query.isFetching,
    readUpdateCount,
  };
}

export function usePendingMessages(
  agentId: number | null,
  showError: (msg: string) => void,
): PendingInbound[] {
  return usePendingMessagesState(agentId, showError).items;
}
