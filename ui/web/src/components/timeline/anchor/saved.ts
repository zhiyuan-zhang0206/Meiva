import { readingBookmarks, type ReloadRestoreConfig } from "../model/reading-position";

import type { ViewAnchor } from "./dom";
import type { RowIdentity } from "./rows";

// meiva:note
// A saved place is the anchor itself, kept twice:
// - per history entry in memory, so switching between agents in one page returns exactly;
// - per agent in `sessionStorage`, so a reload in the same tab returns too.
// Leaving the tail keeps a delivery watermark in page memory. A reload from the tail
// keeps no bookmark.
// meiva:link ui/web/src/docs/frontend-state/scroll-memory.md
export interface SavedPlace {
  identity: RowIdentity;
  offset: number;
}

export interface TailDeparture {
  last: RowIdentity | null;
  partialPayload?: string;
}

type MemoryPlace = SavedPlace | TailDeparture;

// meiva:note
// The latest places written. One that has left still has its Agent's bookmark in `sessionStorage`.
const MEMORY_PLACES_MAX = 64;
const memory = new Map<string, { contentKey: string; place: MemoryPlace }>();

export function readMemoryPlace(entryKey: string | undefined, contentKey: string | undefined): MemoryPlace | null {
  if (!entryKey || contentKey === undefined) return null;
  const saved = memory.get(entryKey);
  return saved?.contentKey === contentKey ? saved.place : null;
}

export function writeMemoryPlace(entryKey: string | undefined, contentKey: string | undefined, place: MemoryPlace): void {
  if (!entryKey || contentKey === undefined) return;
  memory.delete(entryKey);
  memory.set(entryKey, { contentKey, place });
  for (const oldest of memory.keys()) {
    if (memory.size <= MEMORY_PLACES_MAX) break;
    memory.delete(oldest);
  }
}

export function readSessionPlace(contentKey: string | undefined, config: ReloadRestoreConfig): SavedPlace | null {
  if (contentKey === undefined || config.state !== "enabled") return null;
  const bookmark = readingBookmarks.read(config.session, contentKey, config.now());
  if (!bookmark) return null;
  return {
    identity: {
      row: { itemId: bookmark.itemId, rank: bookmark.rank, ...(bookmark.turn ? { turn: true as const } : {}) },
      ...(bookmark.readingLocator ? { locator: bookmark.readingLocator } : {}),
      ...(bookmark.seq ? { seq: bookmark.seq } : {}),
    },
    offset: bookmark.viewportTop,
  };
}

export function writeSessionPlace(contentKey: string | undefined, config: ReloadRestoreConfig, place: SavedPlace | null, scrollTop: number): void {
  if (contentKey === undefined || config.state !== "enabled") return;
  const now = config.now();
  if (place === null) {
    readingBookmarks.remove(config.session, contentKey, now);
    return;
  }
  const { row, locator, seq } = place.identity;
  readingBookmarks.save(config.session, contentKey, {
    ...(locator ? { readingLocator: locator } : {}),
    ...(seq ? { seq } : {}),
    itemId: row.itemId,
    rank: row.rank,
    ...(row.turn ? { turn: true as const } : {}),
    viewportTop: place.offset,
    scrollTop: Math.max(0, scrollTop),
    savedAt: now,
  });
}

export function rowAnchor(place: SavedPlace, row = place.identity.row): Extract<ViewAnchor, { kind: "row" }> {
  return { kind: "row", row, offset: place.offset };
}
