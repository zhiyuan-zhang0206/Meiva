import type {
  ItemDeltaFrameWire,
  ItemUpsertFrameWire,
  TimelineItemV4Wire,
  TimelinePageV4Wire,
} from "@/lib/contracts/types";

export interface LocalTimelineItem {
  readonly item: TimelineItemV4Wire;
  readonly deltaSeq: number | null;
  readonly deltaGap: boolean;
}

export type TimelineStateMap = ReadonlyMap<string, LocalTimelineItem>;

export function createTimelineState(items: readonly TimelineItemV4Wire[] = []): Map<string, LocalTimelineItem> {
  const map = new Map<string, LocalTimelineItem>();
  for (const item of items) {
    map.set(item.item_id, {
      item,
      deltaSeq: item.status === "streaming" ? 0 : null,
      deltaGap: false,
    });
  }
  return map;
}

export function mergeTimelinePage(
  current: TimelineStateMap,
  page: TimelinePageV4Wire,
): Map<string, LocalTimelineItem> {
  const next = new Map(current);
  for (const item of page.items) {
    const existing = next.get(item.item_id);
    // At the same rev a held streaming row already carries the deltas applied to it; the page's
    // copy would drop that text while later deltas keep appending.
    if (!existing || BigInt(item.rev) > BigInt(existing.item.rev) ||
        (item.rev === existing.item.rev && existing.item.status !== "streaming")) {
      next.set(item.item_id, {
        item,
        deltaSeq: item.status === "streaming" ? 0 : null,
        deltaGap: false,
      });
    }
  }
  return next;
}

export function applyItemUpsert(
  current: TimelineStateMap,
  frame: ItemUpsertFrameWire,
): TimelineStateMap {
  const existing = current.get(frame.item.item_id);
  if (existing && BigInt(frame.item.rev) < BigInt(existing.item.rev)) {
    return current;
  }
  const next = new Map(current);
  next.set(frame.item.item_id, {
    item: frame.item,
    deltaSeq: frame.item.status === "streaming" ? (frame.delta_seq ?? 0) : null,
    deltaGap: false,
  });
  return next;
}

export function applyItemDelta(
  current: TimelineStateMap,
  frame: ItemDeltaFrameWire,
): TimelineStateMap {
  const existing = current.get(frame.item_id);
  if (existing?.item.status !== "streaming" || existing.item.rev !== frame.base_rev) {
    return current;
  }
  const currentSeq = existing.deltaSeq ?? 0;
  if (frame.delta_seq <= currentSeq) {
    return current;
  }
  const next = new Map(current);
  if (frame.delta_seq > currentSeq + 1) {
    next.set(frame.item_id, { ...existing, deltaGap: true });
    return next;
  }
  next.set(frame.item_id, {
    item: { ...existing.item, payload: existing.item.payload + frame.delta },
    deltaSeq: frame.delta_seq,
    deltaGap: false,
  });
  return next;
}

export function orderedTimelineItems(state: TimelineStateMap): LocalTimelineItem[] {
  const list = Array.from(state.values());
  list.sort((left, right) => {
    const a = BigInt(left.item.seq);
    const b = BigInt(right.item.seq);
    return a < b ? -1 : a > b ? 1 : 0;
  });
  return list;
}
