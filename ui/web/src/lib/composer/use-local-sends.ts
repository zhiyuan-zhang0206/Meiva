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
  | { state: "accepted"; inboundId?: number | null }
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
    if (startClock) setClocks((prev) => prev.has(request.agentId)
      ? prev : new Map(prev).set(request.agentId, { id: request.clientMessageId, startedAt: request.sentAt, settled: false }));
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

  const update = useCallback((id: string, delivery: SendDelivery, operationKey?: string, sentAt?: number) => {
    setSends((prev) => prev.map((send) => send.request.clientMessageId === id
      ? {
          ...send,
          delivery,
          operationKey: operationKey ?? send.operationKey,
          request: sentAt === undefined ? send.request : { ...send.request, sentAt },
        }
      : send));
    if (delivery.state === "failed" || delivery.state === "unknown" || delivery.state === "held") stopClock(id);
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
