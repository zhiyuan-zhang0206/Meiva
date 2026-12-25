"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState, useSyncExternalStore, type RefObject } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isDisplayOnlyItemId } from "@/lib/timeline/timeline";
import type { OlderLoadOrigin } from "@/lib/timeline/timeline-plan";
import { useWallNow } from "@/lib/transport/transport-context";

import {
  RELOAD_RESTORE_MAX_OLDER_ITEMS,
  RELOAD_RESTORE_MAX_OLDER_PAGES,
  RELOAD_RESTORE_SEARCH_TIMEOUT_MS,
  type ReloadRestoreConfig,
} from "../model/reading-position";
import { findRowNode, offsetOf, READING_TOP_PX, readRowAnchor, sameRow, type RowRef, type ViewAnchor } from "./dom";
import { initialGoal, PlacementMachine, type PlacementEffects, type PlacementInputs, type RevealDecision, type SearchBounds } from "./placement";
import { identify, type RowIdentity } from "./rows";
import { readMemoryPlace, writeMemoryPlace, writeSessionPlace, type SavedPlace } from "./saved";
import { tailDeparture } from "./unread";
import type { AnchorChangeCause, ViewportAnchor } from "./use-viewport-anchor";

export type { RevealDecision } from "./placement";

const BOUNDS: SearchBounds = {
  maxPages: RELOAD_RESTORE_MAX_OLDER_PAGES,
  maxItems: RELOAD_RESTORE_MAX_OLDER_ITEMS,
  timeoutMs: RELOAD_RESTORE_SEARCH_TIMEOUT_MS,
};

interface Args {
  threadKey: string | undefined;
  entryKey: string | undefined;
  reloadRestore: ReloadRestoreConfig;
  items: readonly BackendTimelineItem[];
  loading: boolean;
  revalidating: boolean;
  hasMoreOlder: boolean;
  loadingOlder: boolean;
  onLoadOlder?: (origin: OlderLoadOrigin) => void;
  reveal: RevealDecision;
  isMetadataOnly?: PlacementInputs["isMetadataOnly"];
  openingShown: RefObject<boolean>;
  anchor: ViewportAnchor;
  filling: () => boolean;
}

export interface Placement {
  // meiva:note
  // The rows may be seen: the conversation's opening place has been reached.
  visible: boolean;
  // meiva:note
  // The rows are seen at the tail while the opening place is not final.
  provisional: boolean;
  // meiva:note
  // The cold fill may read older pages now.
  canColdFill: () => boolean;
  // meiva:note
  // Older pages are being read to find the opening row.
  searching: boolean;
  // meiva:note
  // A row the window must mount for a placement in flight.
  pin: RowRef | null;
  // meiva:note
  // Take the reader where they asked to go (quote, send, the arrow, closing a turn), whatever opening
  // place is still being resolved.
  request: (anchor: ViewAnchor, options?: { smooth?: boolean }) => void;
  onAnchorChange: (anchor: ViewAnchor, cause: AnchorChangeCause) => void;
  onUnresolved: (row: RowRef) => void;
  onFree: () => void;
}

// meiva:note
// Binds the placement machine (placement.ts) to the view. Every layout pass feeds it the loaded rows
// and the loading state; it then places the anchor, reads older pages, or drops an unreachable reload
// bookmark. Leaving saves a reading row or, at the tail, the last conversation row as a watermark.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
export function usePlacement({
  threadKey, entryKey, reloadRestore, items, loading, revalidating, hasMoreOlder, loadingOlder,
  onLoadOlder, reveal, isMetadataOnly, openingShown, anchor, filling,
}: Args): Placement {
  const wallNow = useWallNow();
  const [machine] = useState(() => new PlacementMachine(initialGoal(readMemoryPlace(entryKey, threadKey), threadKey, reloadRestore), BOUNDS));
  const snapshot = useSyncExternalStore(machine.subscribe, machine.snapshot, machine.snapshot);

  const inputs: PlacementInputs = {
    threadKey, reloadRestore, items, loading, revalidating, hasMoreOlder, loadingOlder,
    canLoadOlder: Boolean(onLoadOlder), reveal, isMetadataOnly, now: 0, filling,
  };
  const live = useRef({ inputs, onLoadOlder, wallNow });
  useLayoutEffect(() => {
    live.current = { inputs, onLoadOlder, wallNow };
  });
  const current = useCallback((): PlacementInputs => ({ ...live.current.inputs, now: live.current.wallNow() }), []);

  const effects = useMemo<PlacementEffects>(() => ({
    place: anchor.place,
    loadOlder: () => live.current.onLoadOlder?.("background"),
    dropSessionPlace: () => writeSessionPlace(threadKey, live.current.inputs.reloadRestore, null, 0),
  }), [anchor, threadKey]);

  useLayoutEffect(() => {
    machine.step(current(), effects);
  });

  // meiva:note
  // A search whose page never answers ends at its time bound even without another commit.
  useEffect(() => {
    if (!snapshot.waiting) return;
    const timer = setTimeout(() => machine.step(current(), effects), BOUNDS.timeoutMs);
    return () => clearTimeout(timer);
  }, [current, effects, machine, snapshot.waiting]);

  // meiva:note
  // The anchor row's identity is captured while the row is loaded: a snapshot gap can remove it, and
  // its locator and coordinate are what find it again.
  const identityRef = useRef<RowIdentity | null>(null);

  const placeOf = useCallback((row: Extract<ViewAnchor, { kind: "row" }>, identity: RowIdentity): SavedPlace => {
    const vp = row.clearTurnHeader ? anchor.viewport() : null;
    const hit = vp ? findRowNode(vp, row.row) : null;
    return { identity, offset: hit && vp ? offsetOf(vp, hit.node) : row.offset };
  }, [anchor]);

  const bookmarkRow = useCallback((now: ViewAnchor | null, vp: HTMLElement | null) => {
    if (now?.kind === "row" && !isDisplayOnlyItemId(now.row.itemId)) return now;
    return vp ? readRowAnchor(vp) : null;
  }, []);

  const isTailLikeAnchor = useCallback(
    (now: ViewAnchor | null) =>
      now?.kind === "tail"
      || (now?.kind === "bounded-tail" && anchor.atTail()),
    [anchor],
  );

  const saveFrame = useRef(0);
  const onAnchorChange = useCallback((next: ViewAnchor, cause: AnchorChangeCause) => {
    const rows = live.current.inputs.items;
    if (next.kind !== "tail") identityRef.current = identify(next.row, rows);
    if (cause === "reader") machine.readerMoved(current(), next.kind !== "tail" ? next.row : null);
    cancelAnimationFrame(saveFrame.current);
    saveFrame.current = requestAnimationFrame(() => {
      if (!machine.isPlaced() || !openingShown.current) return;
      const config = live.current.inputs.reloadRestore;
      const now = anchor.current();
      const vp = anchor.viewport();
      if (isTailLikeAnchor(now)) {
        writeSessionPlace(threadKey, config, null, 0);
        return;
      }
      const row = bookmarkRow(now, vp);
      if (!row) return;
      const identity = identityRef.current && sameRow(identityRef.current.row, row.row)
        ? identityRef.current : identify(row.row, rows);
      const place = placeOf(row, identity);
      writeMemoryPlace(entryKey, threadKey, place);
      writeSessionPlace(threadKey, config, place, vp?.scrollTop ?? 0);
    });
  }, [anchor, bookmarkRow, current, entryKey, isTailLikeAnchor, machine, openingShown, placeOf, threadKey]);

  const onUnresolved = useCallback((row: RowRef) => {
    const now = anchor.current();
    const identity = identityRef.current && sameRow(identityRef.current.row, row) ? identityRef.current : { row };
    const offset = now?.kind === "row" ? now.offset : READING_TOP_PX;
    machine.lost({ identity, offset }, current(), effects, now?.kind === "bounded-tail");
  }, [anchor, current, effects, machine]);

  useLayoutEffect(() => () => {
    cancelAnimationFrame(saveFrame.current);
    if (!machine.isPlaced() || !openingShown.current) return;
    const vp = anchor.viewport();
    const now = anchor.current();
    const { items: rows, reloadRestore: config } = live.current.inputs;
    if (isTailLikeAnchor(now)) {
      writeMemoryPlace(entryKey, threadKey, tailDeparture(rows, live.current.inputs.isMetadataOnly));
      writeSessionPlace(threadKey, config, null, 0);
      return;
    }
    const row = bookmarkRow(now, vp);
    if (!row) return;
    const identity = identityRef.current && sameRow(identityRef.current.row, row.row)
      ? identityRef.current
      : identify(row.row, rows);
    const place = placeOf(row, identity);
    writeMemoryPlace(entryKey, threadKey, place);
    writeSessionPlace(threadKey, config, place, vp?.scrollTop ?? 0);
  }, [anchor, bookmarkRow, entryKey, isTailLikeAnchor, machine, openingShown, placeOf, threadKey]);

  const onFree = useCallback(() => machine.readerMoved(current(), null), [current, machine]);

  // meiva:note
  // A request lands in the layout pass of the commit it causes.
  const [, commit] = useReducer((count: number) => count + 1, 0);
  const request = useCallback((target: ViewAnchor, options: { smooth?: boolean } = {}) => {
    machine.request(target, current(), options);
    commit();
  }, [current, machine]);

  return {
    visible: snapshot.visible,
    provisional: snapshot.provisional,
    canColdFill: () => machine.snapshot().fillAllowed,
    searching: snapshot.searching,
    // meiva:note
    // Before the first pass the machine has published nothing: the opening row is pinned from the start.
    pin: snapshot.pin ?? (snapshot.visible ? null : machine.goalRow(inputs)),
    request,
    onAnchorChange,
    onUnresolved,
    onFree,
  };
}
