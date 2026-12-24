import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isDisplayOnlyItemId, parseItemIdParts } from "@/lib/timeline/timeline";

import type { RowRef } from "./dom";

export interface RowCoordinate {
  rank: number;
  msg: number;
  block: number;
}

// meiva:note
// A saved row outlives its id: a reload reads the rows from another window. The identity a row
// carries is its id and rank, then its source `reading_locator`, then its content (kind and text;
// ties go to the nearest coordinate), then the coordinate alone. An id is never matched across
// ranks: each compact segment restarts message numbers, so a row of another rank can share the id.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
export interface RowIdentity {
  row: RowRef;
  locator?: string;
  // meiva:note
  // The row's place in the Host's order: how far back a search for it has to read.
  seq?: string;
  coordinate?: RowCoordinate;
  content?: { kind: string; payload: string };
}

interface Candidate {
  item: BackendTimelineItem;
  rank: number;
  coordinate: RowCoordinate | null;
}

function canonicalCandidate(item: BackendTimelineItem): Candidate {
  const parts = parseItemIdParts(item.item_id);
  return { item, rank: parts?.rank ?? 0, coordinate: parts ? { rank: parts.rank, msg: parts.msg, block: parts.block } : null };
}

function candidates(items: readonly BackendTimelineItem[]): Candidate[] {
  return items.map(canonicalCandidate);
}

const real = (candidate: Candidate) => !isDisplayOnlyItemId(candidate.item.item_id);

// meiva:note
// The loaded row a ref names. Identify runs on every reader scroll that moves the anchor, so it
// compares ids and parses only the rows that match.
function find(row: RowRef, items: readonly BackendTimelineItem[]): Candidate | undefined {
  for (const item of items) {
    if (item.item_id !== row.itemId) continue;
    const candidate = canonicalCandidate(item);
    if (candidate.rank === row.rank) return candidate;
  }
  return undefined;
}

export function identify(row: RowRef, items: readonly BackendTimelineItem[]): RowIdentity {
  const hit = find(row, items);
  const locator = hit?.item.reading_locator;
  return {
    row,
    ...(typeof locator === "string" && locator.length > 0 ? { locator } : {}),
    ...(hit?.item.runtimeSeq ? { seq: hit.item.runtimeSeq } : {}),
    ...(hit?.coordinate ? { coordinate: hit.coordinate } : {}),
    ...(hit ? { content: { kind: hit.item.kind, payload: hit.item.payload } } : {}),
  };
}

// meiva:note
// The row this identity names in the loaded rows, or null when they do not hold it.
export function locate(identity: RowIdentity, items: readonly BackendTimelineItem[]): RowRef | null {
  const rows = candidates(items).filter(real);
  const as = (candidate: Candidate): RowRef => ({ itemId: candidate.item.item_id, rank: candidate.rank, ...(identity.row.turn ? { turn: true as const } : {}) });
  const exact = rows.find((candidate) => candidate.item.item_id === identity.row.itemId && candidate.rank === identity.row.rank);
  if (exact) return identity.row;
  if (identity.locator) {
    const byLocator = rows.find((candidate) => candidate.item.reading_locator === identity.locator);
    if (byLocator) return as(byLocator);
  }
  const coordinate = identity.coordinate;
  const distance = (candidate: Candidate) => coordinate && candidate.coordinate
    ? Math.abs(candidate.coordinate.rank - coordinate.rank) * 1e6 + Math.abs(candidate.coordinate.msg - coordinate.msg) * 1e3 + Math.abs(candidate.coordinate.block - coordinate.block)
    : 0;
  const content = identity.content;
  if (content && content.payload.length > 0) {
    const same = rows.filter((candidate) => candidate.item.kind === content.kind && candidate.item.payload === content.payload);
    // meiva:note
    // A repeated text ("continue") names its row only with a coordinate to choose by.
    if (same.length === 1) return as(same[0]);
    if (same.length > 1 && coordinate) return as(same.reduce((best, candidate) => (distance(candidate) < distance(best) ? candidate : best)));
  }
  if (coordinate) {
    const byCoordinate = rows.find((candidate) => candidate.coordinate !== null &&
      candidate.coordinate.rank === coordinate.rank && candidate.coordinate.msg === coordinate.msg && candidate.coordinate.block === coordinate.block);
    if (byCoordinate) return as(byCoordinate);
  }
  return null;
}

export function rankOf(item: BackendTimelineItem): number {
  return parseItemIdParts(item.item_id)?.rank ?? 0;
}
