// meiva:note
// The loaded timeline of each recently visited conversation, held in the TanStack Query cache: a
// switch back renders the retained rows at once while the tail is read again, and a session end
// (`queryClient.clear()`) drops them with the rest of the server data.
// meiva:link ui/web/src/docs/frontend-data-flow/frontend-data-flow.md
import type { QueryClient } from "@tanstack/react-query";

import type { LiveChatFrame } from "@/lib/transport/host/live";
import type { TimelinePageV4 } from "@/lib/transport/host/live-wire";

import {
  applyItemDelta,
  applyItemUpsert,
  createTimelineState,
  mergeTimelinePage,
  type TimelineStateMap,
} from "./timeline";

export interface CachedTimeline {
  readonly itemsById: TimelineStateMap;
  readonly nextBeforeSeq: string | null;
  // meiva:note
  // The revision of the last tail read: the stream replays every change after it.
  readonly headRev: string;
  readonly activeTurnId: string | null;
  readonly working: boolean;
  readonly serverClockOffsetMs: number | undefined;
}

export const CACHED_CONVERSATIONS_MAX = 24;

export function timelineQueryKey(scope: string | undefined) {
  return ["live-timeline", scope] as const;
}

const recentScopes = new WeakMap<QueryClient, Set<string>>();

// meiva:note
// Marks `scope` as the latest visit and drops the timelines beyond the newest visits.
export function retainTimeline(queryClient: QueryClient, scope: string): void {
  const recent = recentScopes.get(queryClient) ?? new Set<string>();
  recentScopes.set(queryClient, recent);
  recent.delete(scope);
  recent.add(scope);
  for (const oldest of recent) {
    if (recent.size <= CACHED_CONVERSATIONS_MAX) break;
    recent.delete(oldest);
    queryClient.removeQueries({ queryKey: timelineQueryKey(oldest), exact: true });
  }
}

// meiva:note
// Whether a tail page cannot extend the cached rows: the host's revision went back (its timeline
// was reset), or more than a page arrived since the last row held when the read began, so merging
// would hide the rows in between.
function supersedes(page: TimelinePageV4, cached: CachedTimeline, atRequest: CachedTimeline): boolean {
  if (BigInt(page.head_rev) < BigInt(cached.headRev)) return true;
  if (page.next_before_seq == null || page.items.length === 0) return false;
  const oldest = BigInt(page.items[0].seq);
  return !Array.from(atRequest.itemsById.values()).some(({ item }) => BigInt(item.seq) >= oldest);
}

export function reconcileTail(
  cached: CachedTimeline | undefined,
  atRequest: CachedTimeline | undefined,
  page: TimelinePageV4,
  serverClockOffsetMs: number | undefined,
): CachedTimeline {
  const tail = {
    headRev: page.head_rev,
    activeTurnId: page.active_turn_id ?? null,
    working: page.working ?? (page.run_status === "running"),
    serverClockOffsetMs,
  };
  if (cached === undefined || supersedes(page, cached, atRequest ?? cached)) {
    return { ...tail, itemsById: createTimelineState(page.items), nextBeforeSeq: page.next_before_seq ?? null };
  }
  return {
    ...tail,
    itemsById: mergeTimelinePage(cached.itemsById, page),
    // Older pages already read stay loaded, so their cursor stands.
    nextBeforeSeq: page.next_before_seq == null ? null : cached.nextBeforeSeq,
  };
}

// meiva:note
// `beforeSeq` is the cursor the page was read at. A tail read that replaced the rows meanwhile
// moved the cursor, and the older page no longer adjoins them.
export function prependOlder(cached: CachedTimeline, beforeSeq: string, page: TimelinePageV4): CachedTimeline {
  if (cached.nextBeforeSeq !== beforeSeq) return cached;
  return {
    ...cached,
    itemsById: mergeTimelinePage(cached.itemsById, page),
    nextBeforeSeq: page.next_before_seq ?? null,
  };
}

export function applyLiveFrame(
  cached: CachedTimeline,
  frame: Extract<LiveChatFrame, { type: "item_upsert" | "item_delta" }>,
): CachedTimeline {
  if (frame.type === "item_delta") {
    return { ...cached, itemsById: applyItemDelta(cached.itemsById, frame) };
  }
  const running = frame.item.status === "streaming" || frame.item.status === "pending";
  return {
    ...cached,
    itemsById: applyItemUpsert(cached.itemsById, frame),
    working: cached.working || running,
  };
}
