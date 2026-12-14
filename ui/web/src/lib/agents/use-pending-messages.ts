// meiva:note
// The queue read is authoritative. A fresh POST receipt seeds its cache before
// the next read so the sender sees the queued input without waiting for another
// round trip. The post-receipt refresh replaces an older in-flight queue read.
// The timeline can show the same inbound before the pending read catches up,
// especially for an external harness. The timeline copy wins.

"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef } from "react";

import { useApi } from "../transport/transport-context";
import { useAgentReconcile } from "./agent-reconcile";
import { useAgentReadRepair } from "./use-agent-read-repair";
import { CONVERSATION_RETENTION_MS } from "../layout/switch-budget";
import { isEventForThread } from "../fold";
import type { PendingInbound, Quote, SystemEvent } from "../contracts/types";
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
type PendingMessage = Omit<PendingInbound, "created_at">;

interface QueuedChat {
  id: number;
  content: string;
  browser_send_id: string;
  quote?: Quote;
}

export function withoutTimelineDuplicates<Item extends { readonly id: number }>(
  pending: readonly Item[],
  timelineItems: readonly { readonly inbound_id: number | null }[],
): Item[] {
  const inTimeline = new Set<number>();
  for (const item of timelineItems) {
    if (item.inbound_id !== null) inTimeline.add(item.inbound_id);
  }
  return pending.filter((p) => !inTimeline.has(p.id));
}

export function usePendingMessages(
  agentId: number | null,
  showError: (msg: string) => void,
) {
  const api = useApi();
  const queryClient = useQueryClient();
  const { isVisible, requestRepair } = useAgentReadRepair("pending", agentId);
  const { requestReconcile } = useAgentReconcile(agentId);
  const seenParseErrors = useRef<Set<string>>(new Set());

  const query = useQuery<PendingMessage[]>({
    queryKey: ["pending", agentId] as const,
    queryFn: ({ signal }) => {
      if (agentId === null) throw new Error("A pending read requires an agent");
      const current = queryClient.getQueryData<PendingMessage[]>(["pending", agentId]);
      return api.getPendingMessages(agentId, signal, current?.map(({ id }) => id));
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

  const refreshAfterSend = useCallback((chat?: QueuedChat) => {
    if (agentId === null) return;
    const queryKey = ["pending", agentId] as const;
    if (chat !== undefined) {
      queryClient.setQueryData<PendingMessage[]>(queryKey, (current = []) => {
        if (current.some((item) => item.id === chat.id)) return current;
        return [...current, { ...chat, source: "user", sender: "user", images: null }];
      });
    }
    void queryClient.invalidateQueries({ queryKey, exact: true });
  }, [agentId, queryClient]);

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
      if (TURN_START_ROLES.includes(ev.role)) {
        requestRepair(false);
        return;
      }
      if (
        ev.role === "agent_updated" &&
        (queryClient.getQueryData<PendingMessage[]>(["pending", agentId])?.length ?? 0) > 0
      ) {
        requestRepair(false);
      }
    },
    [agentId, queryClient, requestRepair],
  );

  const onConnectionEvent = useCallback(
    (ev: ConnectionEvent) => {
      // The runtime timeline pool owns the connection banner. Reopening
      // reconciles the queue, and deduped parse errors expose schema drift.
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

  return { messages: query.data ?? [], refreshAfterSend };
}
