"use client";

import { createContext, useCallback, useEffect, useRef, useState } from "react";
import type { BrowserObjectUrls } from "@/lib/browser/browser";
import type { BackendTimelineItem, PendingInbound, Quote, TimelineUploadFile } from "@/lib/contracts/types";
export interface LocalSendRequest {
  agentId: number;
  clientMessageId: string;
  content: string;
  fileIds: string[];
  quote?: Quote;
  sentAt: number;
  files: readonly { file: File | null; name: string; size: number; contentType: string }[];
}

export interface LocalSendHandlers {
  retry: (id: string) => void;
  dismiss: (id: string) => void;
}

export const LocalSendActions = createContext<LocalSendHandlers | null>(null);

export type SendDelivery =
  | { state: "sending" }
  | { state: "accepted"; inboundId?: number | null; timelineRev?: number; pendingRev?: number }
  | { state: "held" | "failed" | "unknown" };

export interface LocalSend {
  request: LocalSendRequest;
  operationKey: string;
  delivery: SendDelivery;
  files: TimelineUploadFile[];
}

const SENDING: SendDelivery = { state: "sending" };
const localItemId = (id: string) => `_local.${id}`;

function deliveryInboundId(send: LocalSend): number | null | undefined {
  return send.delivery.state === "accepted" ? send.delivery.inboundId : undefined;
}

export function projectLocalSends(
  items: BackendTimelineItem[],
  pending: PendingInbound[],
  sends: readonly LocalSend[],
  workingSendId?: string,
) {
  if (sends.length === 0 && workingSendId === undefined) return { canonical: new Set<string>(), items, pending };
  const byKey = new Map(sends.map((send) => [send.request.clientMessageId, send]));
  const byInbound = new Map(sends.flatMap((send) => {
    const id = deliveryInboundId(send);
    return id == null ? [] : [[id, send] as const];
  }));
  const matching = (key: string | null | undefined, id: number | null | undefined) =>
    (key == null ? undefined : byKey.get(key)) ?? (id == null ? undefined : byInbound.get(id));
  const canonical = new Set<string>();
  const merged = items.map((item) => {
    const send = item.kind === "inbound_chat" && matching(item.browser_send_id, item.source_inbound_id ?? item.inbound_id);
    const id = send ? send.request.clientMessageId : item.browser_send_id;
    if (id == null) return item;
    if (send) canonical.add(id);
    const ownWork = id === workingSendId;
    if (item.browser_send_id === id && !ownWork) return item;
    return { ...item, browser_send_id: id, startsLocalWork: ownWork };
  });

  for (const send of sends) {
    const { clientMessageId: id, content, quote, sentAt } = send.request;
    if (canonical.has(id)) continue;
    const state = send.delivery.state;
    const row: BackendTimelineItem = {
      item_id: localItemId(id),
      browser_send_id: id,
      inbound_id: deliveryInboundId(send) ?? null,
      kind: "inbound_chat",
      source: "user",
      payload: content,
      created_at: new Date(sentAt).toISOString(),
      show_timestamp: true,
      quote,
      files: send.files,
      startsLocalWork: id === workingSendId,
      localSend: { state: state === "held" ? "failed" : state },
    };
    merged.push(row);
  }

  return {
    canonical,
    items: merged,
    pending: pending.filter((item) => matching(item.browser_send_id, item.id) === undefined),
  };
}

export interface LocalClock {
  id: string;
  startedAt: number;
  settled: boolean;
  inboundId?: number | null;
  timelineRev?: number;
  pendingRev?: number;
}

export function reconcileLocalSends({
  agentSends,
  clock,
  items,
  pendingMessages,
  idleAuthoritative,
  snapshotRevision,
  pendingUpdateCount,
}: {
  agentSends: readonly LocalSend[];
  clock: LocalClock | undefined;
  items: readonly BackendTimelineItem[];
  pendingMessages: readonly PendingInbound[];
  idleAuthoritative: boolean;
  snapshotRevision: number;
  pendingUpdateCount: number;
}): { staleAcceptedIds: Set<string>; clockSettled: boolean } {
  const staleAcceptedIds = new Set<string>();
  if (idleAuthoritative) {
    for (const send of agentSends) {
      if (send.delivery.state !== "accepted") continue;
      const { inboundId, timelineRev, pendingRev } = send.delivery;
      if (timelineRev === undefined || pendingRev === undefined) continue;
      if (snapshotRevision <= timelineRev || pendingUpdateCount <= pendingRev) continue;
      const id = send.request.clientMessageId;
      const inItems = items.some(
        (item) =>
          item.kind === "inbound_chat" &&
          (item.browser_send_id === id || (inboundId != null && (item.source_inbound_id ?? item.inbound_id) === inboundId)),
      );
      const inPending = pendingMessages.some(
        (p) => p.browser_send_id === id || (inboundId != null && p.id === inboundId),
      );
      if (!inItems && !inPending) staleAcceptedIds.add(id);
    }
  }
  const clockId = clock?.id;
  if (clockId === undefined) return { staleAcceptedIds, clockSettled: false };
  const clockSend = agentSends.find((s) => s.request.clientMessageId === clockId);
  const clockInboundId = clock?.inboundId ?? (clockSend?.delivery.state === "accepted" ? clockSend.delivery.inboundId : undefined);
  const hasUnaccepted = agentSends.some(
    (s) => !staleAcceptedIds.has(s.request.clientMessageId) && s.request.clientMessageId === clockId && s.delivery.state !== "accepted",
  );
  const inPending = pendingMessages.some(
    (p) => p.browser_send_id === clockId || (clockInboundId != null && p.id === clockInboundId),
  );
  const advancedPast =
    idleAuthoritative &&
    !hasUnaccepted &&
    !inPending &&
    clock?.timelineRev !== undefined &&
    clock.pendingRev !== undefined &&
    snapshotRevision > clock.timelineRev &&
    pendingUpdateCount > clock.pendingRev;
  const clockSettled =
    Boolean(clock?.settled) ||
    staleAcceptedIds.has(clockId) ||
    advancedPast ||
    items.some((item) => item.kind === "inbound_chat" && item.browser_send_id === clockId) ||
    agentSends.some((send) => {
      if (send.request.clientMessageId !== clockId || send.delivery.state !== "accepted" || send.delivery.inboundId == null) return false;
      const inboundId = send.delivery.inboundId;
      return items.some((item) => item.kind === "inbound_chat" && (item.source_inbound_id ?? item.inbound_id) === inboundId);
    });
  return { staleAcceptedIds, clockSettled };
}

export function useLocalSends(agentId: number | null, objectUrls: BrowserObjectUrls) {
  const [sends, setSends] = useState<LocalSend[]>([]);
  const [target, setTarget] = useState<{ agentId: number; itemId: string; rowItemId: string; token: number }>();
  const [selected, setSelected] = useState(agentId);
  const [clocks, setClocks] = useState(() => new Map<number, LocalClock>());
  const sequence = useRef(0);
  const previews = useRef(new Map<string, string[]>());

  if (selected !== agentId) {
    setSelected(agentId);
    setTarget(undefined);
  }

  useEffect(() => {
    const urls = previews.current;
    return () => {
      for (const values of urls.values()) values.forEach((url) => objectUrls.revoke(url));
      urls.clear();
    };
  }, [objectUrls]);

  const start = useCallback((request: LocalSendRequest, startClock: boolean) => {
    const files = request.files.map(({ file, name, size, contentType }) => ({
      name, size, content_type: contentType, url: file ? objectUrls.create(file) : "",
    }));
    previews.current.set(request.clientMessageId, files.flatMap(({ url }) => url ? [url] : []));
    setSends((prev) => [...prev, { request, files, operationKey: request.clientMessageId, delivery: SENDING }]);
    setTarget({
      agentId: request.agentId,
      itemId: request.clientMessageId,
      rowItemId: localItemId(request.clientMessageId),
      token: ++sequence.current,
    });
    if (startClock) setClocks((prev) => {
      const existing = prev.get(request.agentId);
      return existing && !existing.settled
        ? prev
        : new Map(prev).set(request.agentId, { id: request.clientMessageId, startedAt: request.sentAt, settled: false });
    });
  }, [objectUrls]);

  const markClockSettled = useCallback((id: string) => {
    setClocks((prev) => {
      const entry = Array.from(prev).find(([, clock]) => clock.id === id && !clock.settled);
      if (entry === undefined) return prev;
      const next = new Map(prev);
      next.set(entry[0], { ...entry[1], settled: true });
      return next;
    });
  }, []);

  const stopClock = useCallback((id: string) => {
    setClocks((prev) => {
      const entry = Array.from(prev).find(([, clock]) => clock.id === id);
      if (entry === undefined) return prev;
      const next = new Map(prev);
      next.delete(entry[0]);
      return next;
    });
  }, []);

  const update = useCallback((
    id: string,
    delivery: SendDelivery,
    operationKey?: string,
    sentAt?: number,
    restartClock?: { agentId: number; startedAt: number },
  ) => {
    setSends((prev) => prev.map((send) => send.request.clientMessageId === id
      ? {
          ...send,
          delivery,
          operationKey: operationKey ?? send.operationKey,
          request: sentAt === undefined ? send.request : { ...send.request, sentAt },
        }
      : send));
    if (restartClock) {
      setClocks((prev) => {
        const existing = prev.get(restartClock.agentId);
        return existing && !existing.settled
          ? prev
          : new Map(prev).set(restartClock.agentId, { id, startedAt: restartClock.startedAt, settled: false });
      });
    } else if (delivery.state === "accepted" && delivery.timelineRev !== undefined && delivery.pendingRev !== undefined) {
      setClocks((prev) => {
        const entry = Array.from(prev).find(([, clock]) => clock.id === id);
        if (entry === undefined) return prev;
        const next = new Map(prev);
        next.set(entry[0], {
          ...entry[1],
          inboundId: delivery.inboundId,
          timelineRev: delivery.timelineRev,
          pendingRev: delivery.pendingRev,
        });
        return next;
      });
    } else if (delivery.state === "failed" || delivery.state === "unknown" || delivery.state === "held") {
      stopClock(id);
    }
  }, [stopClock]);

  const retire = useCallback((ids: ReadonlySet<string>) => {
    for (const id of ids) {
      previews.current.get(id)?.forEach((url) => objectUrls.revoke(url));
      previews.current.delete(id);
    }
    setSends((prev) => prev.filter(({ request }) => !ids.has(request.clientMessageId)));
    setClocks((prev) => {
      let changed = false;
      const next = new Map(prev);
      for (const [key, clock] of prev) {
        if (ids.has(clock.id) && !clock.settled) {
          next.set(key, { ...clock, settled: true });
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [objectUrls]);

  const dismiss = useCallback((id: string) => {
    previews.current.get(id)?.forEach((url) => objectUrls.revoke(url));
    previews.current.delete(id);
    setSends((prev) => prev.filter(({ request }) => request.clientMessageId !== id));
    stopClock(id);
  }, [objectUrls, stopClock]);

  return { start, update, retire, dismiss, markClockSettled, stopClock, sends, target,
    clock: agentId === null ? undefined : clocks.get(agentId) };
}
