"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import type { BackendTimelineItem, UserMessage } from "../contracts/types";
import { useDocumentVisible } from "../layout/use-document-visible";
import { useStore } from "../state/store";
import { useApi } from "../transport/transport-context";

// meiva:note
// Waits before each retry of a failed advance; once they are spent the advance waits for the next trigger.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export const SEEN_RETRY_DELAYS_MS: readonly number[] = [1_000, 3_000, 9_000];
// meiva:note
// Older pages loaded, at most, to bring the first unseen delivery into the timeline.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export const REVEAL_MAX_OLDER_PAGES = 5;

export interface RevealRequest {
  itemId: string;
  token: number;
}

export interface UnseenTarget {
  itemId: string | null;
  complete: boolean;
  any: boolean;
}

export function newestDeliveryId(messages: readonly UserMessage[]): number | null {
  return messages.reduce<number | null>((top, message) => (top === null ? message.id : Math.max(top, message.id)), null);
}

// meiva:note
// The reader's position is one cursor per agent: the newest delivery id they have seen. The first
// unseen content is the loaded item of the lowest delivery id above the cursor. `any` says a
// delivery lies past the cursor; `complete` says the item found belongs to the oldest such delivery.
// Deliveries with no loaded item (older pages, or PREFIX/NAIVE records that match no row) leave
// `complete` false, and the caller decides how far to look for them.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function unseenTarget(
  items: readonly BackendTimelineItem[],
  messages: readonly UserMessage[],
  seenId: number,
): UnseenTarget {
  const unseen = messages.filter((message) => message.content !== null && message.id > seenId);
  const oldest = unseen.reduce<number | null>((low, message) => (low === null ? message.id : Math.min(low, message.id)), null);
  let target: BackendTimelineItem | null = null;
  for (const item of items) {
    const delivery = item.userDelivery;
    if (delivery?.content == null || delivery.id <= seenId) continue;
    if (target === null || delivery.id < (target.userDelivery?.id ?? Infinity)) target = item;
  }
  return {
    itemId: target?.item_id ?? null,
    complete: target !== null && target.userDelivery?.id === oldest,
    any: oldest !== null,
  };
}

export interface SeenFeed {
  seenId: number | undefined;
  messages: readonly UserMessage[];
  updatedAt: number;
  // meiva:note
  // The feed read failed and is not retrying: no seen position will arrive for this look.
  failed?: boolean;
}

// meiva:note
// Whether the look has decided where a first visit opens, and the first unseen item if it has one.
// A first visit keeps its rows hidden until this is decided, so it never paints the tail and then
// jumps to the reveal.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
export interface SeenReveal {
  decided: boolean;
  itemId: string | null;
  entrySeenId?: number;
  olderPages?: number;
}

interface Session {
  agentId: number;
  target: number | string;
  look: number;
  baseline: number;
  entry: number | null;
  decided: boolean;
  olderPages: number;
  waiting: readonly BackendTimelineItem[] | null;
  reveal: RevealRequest | null;
}

// meiva:note
// Opening an agent's conversation in a visible page marks everything delivered as seen, wherever the
// timeline is scrolled; deliveries arriving while it stays open and visible are seen on arrival. A
// hidden page sees nothing, and a return to the foreground starts a new look. A look first takes the
// cursor the feed held on entry (the first feed newer than the one the page held when the look began),
// reveals the first delivery past it, and only then lets the cursor advance to the newest delivery
// the page has. The advance is a monotonic server write; a failed one is retried with growing waits,
// then waits for the next trigger. While the agent is open and visible its row shows no unread dot.
// The look is derived while rendering, from the agent, the page's visibility and the feed.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function useSeenPosition({
  agentId,
  publicationTarget,
  feed,
  items,
  timelineLoading,
  hasMoreOlder,
  loadingOlder,
  loadOlder,
  revealWanted = true,
  openingShown,
}: {
  agentId: number | null;
  publicationTarget: number | string | null;
  feed: SeenFeed;
  items: readonly BackendTimelineItem[];
  timelineLoading: boolean;
  hasMoreOlder: boolean;
  loadingOlder: boolean;
  loadOlder: () => void;
  // meiva:note
  // The conversation opens on a saved place: no reveal is wanted, so no older page is read for one.
  revealWanted?: boolean;
  openingShown: boolean;
}): SeenReveal {
  const api = useApi();
  const cache = useQueryClient();
  const visible = useDocumentVisible();
  const setReadingAgentId = useStore((state) => state.setReadingAgentId);
  const open = agentId !== null && visible;
  const openWithFeed = open && publicationTarget !== null;
  const { seenId, messages, updatedAt, failed = false } = feed;
  const [looks, setLooks] = useState(0);
  const [session, setSession] = useState<Session | null>(null);
  const operationKeys = useRef(new Map<string, string>());

  if (openWithFeed ? session?.agentId !== agentId || session.target !== publicationTarget : session !== null) {
    setLooks(looks + 1);
    setSession(
      openWithFeed
        ? { agentId, target: publicationTarget, look: looks + 1, baseline: updatedAt, entry: null, decided: false, olderPages: 0, waiting: null, reveal: null }
        : null,
    );
  } else if (session !== null && session.entry === null && seenId !== undefined && updatedAt > session.baseline) {
    setSession({ ...session, entry: seenId });
  } else if (session !== null && session.entry === null && !session.decided && failed) {
    setSession({ ...session, decided: true });
  } else if (session?.entry != null && !session.decided && !timelineLoading) {
    const target = unseenTarget(items, messages, session.entry);
    if (!target.any || !revealWanted) {
      setSession({ ...session, decided: true });
    } else if (!target.complete && hasMoreOlder && session.olderPages < REVEAL_MAX_OLDER_PAGES) {
      if (!loadingOlder && items !== session.waiting) {
        setSession({ ...session, olderPages: session.olderPages + 1, waiting: items });
      }
    } else {
      setSession({
        ...session,
        decided: true,
        reveal: target.itemId === null ? null : { itemId: target.itemId, token: session.look },
      });
    }
  }

  useEffect(() => {
    setReadingAgentId(open ? agentId : null);
    return () => setReadingAgentId(null);
  }, [agentId, open, setReadingAgentId]);

  useEffect(() => {
    if (openWithFeed) void cache.invalidateQueries({ queryKey: ["user-messages", agentId] });
  }, [agentId, openWithFeed, publicationTarget, cache]);

  const olderPages = session?.olderPages ?? 0;
  useEffect(() => {
    if (olderPages > 0) loadOlder();
  }, [olderPages, loadOlder]);

  const ready = openingShown && session !== null && session.agentId === agentId && session.entry !== null;
  const newest = newestDeliveryId(messages);
  useEffect(() => {
    if (!ready || publicationTarget === null || seenId === undefined || newest === null || newest <= seenId) return;
    const ended = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    const intent = `${publicationTarget}:${newest}`;

    const send = async () => {
      let key = operationKeys.current.get(intent);
      if (key === undefined) {
        key = api.newOperationKey();
        operationKeys.current.set(intent, key);
      }
      try {
        if (typeof publicationTarget === "number") {
          await api.markUserMessagesSeen(publicationTarget, { up_to_id: newest }, key);
        } else {
          const outcome = await api.writePublicationReadState(publicationTarget, { action: "advance_seen", up_to_id: newest }, key);
          if (outcome.state === "queued") return;
        }
      } catch {
        const delay = SEEN_RETRY_DELAYS_MS.at(failures++);
        if (!ended.signal.aborted && delay !== undefined) timer = setTimeout(() => void send(), delay);
        return;
      }
      operationKeys.current.delete(intent);
      await Promise.all([
        cache.invalidateQueries({ queryKey: ["user-messages", agentId] }),
        cache.invalidateQueries({ queryKey: ["agents"] }),
      ]);
    };

    void send();
    return () => {
      ended.abort();
      clearTimeout(timer);
    };
  }, [api, cache, ready, agentId, publicationTarget, seenId, newest, updatedAt]);

  if (!openWithFeed) return NOT_OPEN;
  if (session?.agentId !== agentId || session.target !== publicationTarget) return UNDECIDED;
  return session.decided ? {
    decided: true,
    itemId: session.reveal?.itemId ?? null,
    ...(session.entry !== null ? { entrySeenId: session.entry } : {}),
    ...(session.olderPages > 0 ? { olderPages: session.olderPages } : {}),
  } : UNDECIDED;
}

const NOT_OPEN: SeenReveal = { decided: true, itemId: null };
const UNDECIDED: SeenReveal = { decided: false, itemId: null };
