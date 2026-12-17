"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import type { BackendTimelineItem, UserMessage } from "../contracts/types";
import { isLiveOverlayId } from "../fold";
import { useApi } from "../transport/transport-context";

export function useUserMessages(agentId: number | null, target: number | string | null) {
  const api = useApi();
  const cachePrefix = ["user-messages", agentId] as const;
  return useQuery({
    queryKey: typeof target === "number" ? cachePrefix : [...cachePrefix, target],
    queryFn: target === null ? skipToken : ({ signal }) => api.getUserMessages(target, signal),
    staleTime: Infinity,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
}

export function withUserMessages(items: BackendTimelineItem[], messages: readonly UserMessage[]): BackendTimelineItem[] {
  const byKey = new Map(messages.map((message) => [message.source_key, message]));
  return items.map((item) => {
    if (isLiveOverlayId(item.item_id)) return item;
    const block = item.item_id.split(".").at(-1);
    const key = item.publication_key ?? (item.source_message_id ? `assistant:${item.source_message_id}:0.${block}` : null);
    const message = key === null ? undefined : byKey.get(key);
    if (!message) return item;
    return { ...item, userDelivery: message };
  });
}
