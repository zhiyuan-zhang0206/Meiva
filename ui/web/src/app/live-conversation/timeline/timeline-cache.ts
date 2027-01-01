// meiva:note
// The loaded timeline of each recently visited conversation, held in the TanStack Query cache: a
// switch back renders the retained rows at once while the tail is read again, and a session end
// (`queryClient.clear()`) drops them with the rest of the server data.
// meiva:link ui/web/src/docs/frontend-data-flow/frontend-data-flow.md
import type { QueryClient } from "@tanstack/react-query";

import type { LiveChatFrame } from "@/lib/transport/host/live";
import type { AgentRunState, ItemUpsertFrameWire } from "@/lib/contracts/types";
import type { TimelinePageV4 } from "@/lib/transport/host/live-wire";

import {
  applyItemDelta,
  applyItemUpsert,
  createTimelineState,
  mergeTimelinePage,
  type TimelineStateMap,
} from "./timeline";
import { isTimelinePreview } from "./timeline-view-model";

export interface HistoryCursor {
  readonly beforeSeq: string;
}

export interface CachedTimeline {
  readonly itemsById: TimelineStateMap;
  readonly replayItems?: ReadonlyMap<string, ItemUpsertFrameWire>;
  readonly settledPreviewTurns?: ReadonlySet<string>;
  readonly historyCursor: HistoryCursor | null;
  // Retained rows stay readable until a tail page replaces them after a stream gap.
  readonly resyncRequired?: true;
  // meiva:note
  // The revision of the last tail read: the stream replays every change after it.
  readonly headRev: string;
  // meiva:note
  // Whether the agent runs, and in which turn: the page's only copy of it. The host sends it at
  // the start of every stream and on each change. A page read sets it only when no frame did
  // while that read was in flight, because its answer is then the older one.
  readonly run: AgentRunState;
  readonly serverClockOffsetMs: number | undefined;
  // meiva:note
  // Sends the host had answered for before the last tail read began. Their rows are either in the
  // cache or older than it, so the page's own copy of them is done.
  readonly settledSends?: ReadonlySet<string>;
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
  return !Array.from(atRequest.itemsById.values()).some(({ item }) => !isTimelinePreview(item) && BigInt(item.seq) >= oldest);
}

function runStateOf(
  wire: Pick<TimelinePageV4, "active_turn_id" | "run_status" | "turn_started_at" | "active_turn_inbox_ids">,
): AgentRunState {
  return {
    activeTurnId: wire.active_turn_id ?? null,
    status: wire.run_status,
    turnStartedAt: wire.turn_started_at ?? null,
    activeTurnInboxIds: wire.active_turn_inbox_ids ?? undefined,
  };
}

export function reconcileTail(
  cached: CachedTimeline | undefined,
  atRequest: CachedTimeline | undefined,
  page: TimelinePageV4,
  serverClockOffsetMs: number | undefined,
): CachedTimeline {
  const tail = {
    headRev: page.head_rev,
    run: cached === undefined || cached.run === atRequest?.run ? runStateOf(page) : cached.run,
    serverClockOffsetMs,
  };
  if (cached === undefined || cached.resyncRequired || supersedes(page, cached, atRequest ?? cached)) {
    return { ...tail, itemsById: createTimelineState(page.items), historyCursor: historyCursorOf(page) };
  }
  return {
    ...tail,
    ...settlePreviews(mergeTimelinePage(cached.itemsById, page), cached.settledPreviewTurns),
    replayItems: cached.replayItems,
    // Older pages already read stay loaded, so their cursor stands.
    historyCursor: page.next_before_seq == null ? null : cached.historyCursor,
  };
}

function historyCursorOf(page: TimelinePageV4): HistoryCursor | null {
  return page.next_before_seq == null ? null : { beforeSeq: page.next_before_seq };
}

// meiva:note
// A cursor belongs to a retained set of pages. A replacement snapshot can give the same
// sequence number a different meaning while an older page is in flight.
export function prependOlder(cached: CachedTimeline, cursor: HistoryCursor, page: TimelinePageV4): CachedTimeline {
  if (cached.resyncRequired || cached.historyCursor !== cursor) return cached;
  return {
    ...cached,
    itemsById: mergeTimelinePage(cached.itemsById, page),
    historyCursor: historyCursorOf(page),
  };
}

export function applyLiveFrame(
  cached: CachedTimeline,
  frame: Exclude<LiveChatFrame, { type: "resync" | "questions_steps" | "file_changed" }>,
): CachedTimeline {
  if (frame.type === "item_delta") {
    return { ...cached, itemsById: applyItemDelta(cached.itemsById, frame) };
  }
  if (frame.type === "run_state") {
    const run = runStateOf(frame);
    let items = cached.itemsById;
    for (const upsert of cached.replayItems?.values() ?? []) items = applyItemUpsert(items, upsert);
    return {
      ...cached,
      run,
      replayItems: undefined,
      ...settlePreviews(items, cached.settledPreviewTurns, frame.preview_turn_ids ?? undefined),
    };
  }
  if (isTimelinePreview(frame.item) && (
    frame.item.body_state === "unavailable" ||
    (frame.item.turn_id != null && cached.settledPreviewTurns?.has(frame.item.turn_id))
  )) {
    // The replay retires the preview together with the committed rows. An adapter can still
    // report a preview step after its record closed, until the lane sees the terminal event.
    return cached;
  }
  if (frame.replay) {
    const replayItems = new Map(cached.replayItems);
    const previous = replayItems.get(frame.item.item_id);
    if (!previous || BigInt(previous.rev) <= BigInt(frame.rev)) replayItems.set(frame.item.item_id, frame);
    return { ...cached, replayItems };
  }
  return { ...cached, itemsById: applyItemUpsert(cached.itemsById, frame) };
}

function settlePreviews(
  items: TimelineStateMap,
  alreadySettled?: ReadonlySet<string>,
  liveTurns?: readonly string[],
): Pick<CachedTimeline, "itemsById" | "settledPreviewTurns"> {
  const retained = liveTurns === undefined ? undefined : new Set(liveTurns);
  const settled = new Set(alreadySettled);
  for (const { item } of items.values()) {
    if (!isTimelinePreview(item) || item.inbox_id == null || item.turn_id == null) continue;
    const input = items.get(`inbox:${item.inbox_id}`)?.item;
    if (input?.turn_id != null && input.status !== "pending") settled.add(item.turn_id);
  }
  return {
    itemsById: withoutPreviews(items, (item) => item.turn_id == null ||
      settled.has(item.turn_id) || (retained !== undefined && !retained.has(item.turn_id))),
    settledPreviewTurns: retained === undefined ? settled : new Set([...settled].filter((turn) => retained.has(turn))),
  };
}

function withoutPreviews(
  items: TimelineStateMap,
  discard: (item: TimelinePageV4["items"][number]) => boolean,
): TimelineStateMap {
  const obsolete = [...items].filter(([, { item }]) => isTimelinePreview(item) && discard(item));
  if (obsolete.length === 0) return items;
  const retained = new Map(items);
  for (const [id] of obsolete) retained.delete(id);
  return retained;
}
