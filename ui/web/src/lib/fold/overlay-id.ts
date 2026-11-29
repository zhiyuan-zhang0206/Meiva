import type { BackendTimelineItem } from "../contracts/types";

import { EPOCH_SWITCH_LOCAL, parseEpochItemId } from "./epoch-id";
import { parseItemIdParts, sortByItemId } from "./item-id";

export function isLiveOverlayId(itemId: string): boolean {
  return itemId.startsWith("live.");
}

export function isEphemeralMarkerId(itemId: string): boolean {
  return itemId.startsWith("_marker.");
}

export function isDisplayOnlyItemId(itemId: string): boolean {
  return itemId.startsWith("_") || isLiveOverlayId(itemId);
}

// meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
export function dropLiveOverlays(items: BackendTimelineItem[]): BackendTimelineItem[] {
  if (!items.some((it) => isLiveOverlayId(it.item_id))) return items;
  return items.filter((it) => !isLiveOverlayId(it.item_id));
}

function hasCanonicalOrder(itemId: string): boolean {
  const prefixed = parseEpochItemId(itemId);
  const local = prefixed?.local ?? itemId;
  if (prefixed !== null && local === EPOCH_SWITCH_LOCAL) return true;
  return parseItemIdParts(local) !== null;
}

type EphemeralAnchor =
  | { readonly kind: "after"; readonly target: BackendTimelineItem; readonly prevIdx: number }
  | { readonly kind: "before"; readonly target: BackendTimelineItem; readonly prevIdx: number }
  | { readonly kind: "tail"; readonly prevIdx: number };

// meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
export function sortPreservingEphemeralMarkers(
  items: readonly BackendTimelineItem[],
  prev: readonly BackendTimelineItem[],
): BackendTimelineItem[] {
  if (!items.some((it) => isEphemeralMarkerId(it.item_id))) {
    return sortByItemId([...items]);
  }

  const anchorsByRef = new Map<BackendTimelineItem, EphemeralAnchor>();
  const anchorsById = new Map<string, EphemeralAnchor>();
  let lastOrdered: BackendTimelineItem | null = null;
  const leading: { readonly item: BackendTimelineItem; readonly prevIdx: number }[] = [];

  for (let i = 0; i < prev.length; i++) {
    const it = prev[i];
    if (hasCanonicalOrder(it.item_id)) {
      lastOrdered = it;
      for (const pending of leading) {
        const anchor: EphemeralAnchor = { kind: "before", target: it, prevIdx: pending.prevIdx };
        anchorsByRef.set(pending.item, anchor);
        anchorsById.set(pending.item.item_id, anchor);
      }
      leading.length = 0;
    } else if (isEphemeralMarkerId(it.item_id)) {
      if (lastOrdered !== null) {
        const anchor: EphemeralAnchor = { kind: "after", target: lastOrdered, prevIdx: i };
        anchorsByRef.set(it, anchor);
        anchorsById.set(it.item_id, anchor);
      } else {
        leading.push({ item: it, prevIdx: i });
      }
    }
  }
  for (const pending of leading) {
    const anchor: EphemeralAnchor = { kind: "tail", prevIdx: pending.prevIdx };
    anchorsByRef.set(pending.item, anchor);
    anchorsById.set(pending.item.item_id, anchor);
  }

  const regular: BackendTimelineItem[] = [];
  const markers: BackendTimelineItem[] = [];
  for (const it of items) {
    if (isEphemeralMarkerId(it.item_id)) markers.push(it);
    else regular.push(it);
  }

  const anchorOf = (marker: BackendTimelineItem): EphemeralAnchor | undefined =>
    anchorsByRef.get(marker) ?? anchorsById.get(marker.item_id);
  markers.sort((a, b) => {
    const ia = anchorOf(a)?.prevIdx ?? Number.POSITIVE_INFINITY;
    const ib = anchorOf(b)?.prevIdx ?? Number.POSITIVE_INFINITY;
    return ia - ib;
  });

  const regularIds = new Set(regular.map((it) => it.item_id));
  const beforeById = new Map<string, BackendTimelineItem[]>();
  const afterById = new Map<string, BackendTimelineItem[]>();
  const ghostsById = new Map<string, BackendTimelineItem>();
  const tailMarkers: BackendTimelineItem[] = [];

  const pushBucket = (map: Map<string, BackendTimelineItem[]>, key: string, marker: BackendTimelineItem) => {
    const bucket = map.get(key);
    if (bucket) bucket.push(marker);
    else map.set(key, [marker]);
  };

  for (const marker of markers) {
    const anchor = anchorOf(marker);
    if (anchor?.kind === "after") {
      pushBucket(afterById, anchor.target.item_id, marker);
      if (!regularIds.has(anchor.target.item_id) && !ghostsById.has(anchor.target.item_id)) {
        ghostsById.set(anchor.target.item_id, anchor.target);
      }
    } else if (anchor?.kind === "before") {
      pushBucket(beforeById, anchor.target.item_id, marker);
      if (!regularIds.has(anchor.target.item_id) && !ghostsById.has(anchor.target.item_id)) {
        ghostsById.set(anchor.target.item_id, anchor.target);
      }
    } else {
      tailMarkers.push(marker);
    }
  }

  const ghostSet = new Set(ghostsById.values());
  const sorted = sortByItemId([...regular, ...ghostsById.values()]);
  const result: BackendTimelineItem[] = [];
  let tailEmitted = false;

  for (const it of sorted) {
    if (!tailEmitted && !hasCanonicalOrder(it.item_id)) {
      result.push(...tailMarkers);
      tailEmitted = true;
    }
    const before = beforeById.get(it.item_id);
    if (before) {
      result.push(...before);
      beforeById.delete(it.item_id);
    }
    if (!ghostSet.has(it)) result.push(it);
    const after = afterById.get(it.item_id);
    if (after) {
      result.push(...after);
      afterById.delete(it.item_id);
    }
  }
  if (!tailEmitted) result.push(...tailMarkers);
  return result;
}
