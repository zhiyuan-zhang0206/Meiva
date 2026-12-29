"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";

import { BAR_HEIGHT_PX, BAR_STICKY_TOP_GAP_PX } from "@/lib/layout/layout";
import { bottomZone, type StickyThresholds } from "@/lib/layout/sticky";

import { expandedTurnHeader, findRowNode, offsetOf, READING_TOP_PX, readRowAnchor, rowOf, TAIL, type RowRef, type ViewAnchor } from "./dom";
import { rideDuration, rideProgress, useRideClock } from "./ride";

// meiva:note
// The one writer of the timeline's scrollTop. The anchor is the reader's place; after every commit
// and every layout change (ResizeObserver on the viewport and the content) the writer puts the
// anchor row back at its offset, or the viewport on the natural end for the tail. Prepends,
// compaction, width changes, images and late heights therefore need no code of their own. Only the
// reader moves the anchor: a scroll the writer did not cause is read back from the DOM. Placements
// (return, reload, reveal, quote, toggle, the arrow) set it.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md

export type AnchorChangeCause = "reader" | "placement";

// meiva:note
// A row inside a collapsed turn is shown through the block: keep the block below the header bar.
const COLLAPSED_MIN_OFFSET_PX = BAR_HEIGHT_PX + BAR_STICKY_TOP_GAP_PX;
// meiva:note
// CSSOM reports whole-pixel heights even when the scroll offset is fractional at a device scale.
const SCROLL_END_ROUNDING_PX = 1;
// meiva:note
// The integer heights can each round by half a CSS pixel. Snapping the two scroll range edges
// to device pixels can add up to one more CSS pixel at device scales of 1 or higher.
const CLAMP_ROUNDING_PX = 2;
const TOUCH_UPWARD_INTENT_PX = 2;

interface Args {
  wrapperRef: RefObject<HTMLDivElement | null>;
  viewportRef: RefObject<HTMLDivElement | null>;
  contentRef: RefObject<HTMLDivElement | null>;
  overlaySlackRef?: RefObject<HTMLDivElement | null>;
  runwayRef?: RefObject<HTMLDivElement | null>;
  // meiva:note
  // An older page exists: the runway above the log stays open for the reader to scroll into.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  olderAbove?: boolean;
  // meiva:note
  // The reader's own input (a scroll, an upward wheel, a touch move, a released scrollbar) left the
  // runway in view. Positions the writer set never call it.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  onReaderInRunway?: () => void;
  // meiva:note
  // How far the composer dock rises over the timeline's bottom edge. The slack below the log is
  // as tall, so the tail always ends right above the dock.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  overlayHeight?: number;
  thresholds: StickyThresholds;
  onChange: (anchor: ViewAnchor, cause: AnchorChangeCause) => void;
  // meiva:note
  // The anchor row is not mounted after a commit; the caller decides whether data has it.
  onUnresolved: (row: RowRef) => void;
  pinnedHead?: (id: string) => boolean;
  // meiva:note
  // The reader stands in rows that are not mounted: nothing should pin the window elsewhere.
  onFree?: () => void;
  // meiva:note
  // The arrow's ride arrived at the tail.
  onRideEnd?: () => void;
  viewportObserverFactory?: (callback: ResizeObserverCallback) => ResizeObserver;
}

export interface ViewportAnchor {
  // meiva:note
  // The scrolling element, or null before it mounts.
  viewport: () => HTMLElement | null;
  // meiva:note
  // The anchor the writer holds, or null before the first placement.
  current: () => ViewAnchor | null;
  // meiva:note
  // Set the reader's place. `smooth` animates a reader-requested move (the arrow).
  place: (anchor: ViewAnchor, options?: { smooth?: boolean }) => void;
  // meiva:note
  // Apply the anchor: the view calls this after every commit, once placement has run.
  apply: () => void;
  // meiva:note
  // The height of the blank runway above the log; the reader sees it while scrollTop is below it.
  runwayHeight: () => number;
  // meiva:note
  // The arrow's smooth ride to the tail is under way.
  riding: () => boolean;
  // meiva:note
  // The reader follows the tail or has reached the dock-safe end of a bounded return.
  atTail: () => boolean;
}

export function useViewportAnchor({
  wrapperRef, viewportRef, contentRef, overlaySlackRef, runwayRef, olderAbove = false, onReaderInRunway, overlayHeight = 0,
  thresholds, onChange, onUnresolved, pinnedHead, onFree, onRideEnd, viewportObserverFactory,
}: Args): { controls: ViewportAnchor; atEnd: boolean; dragging: boolean } {
  const rideClock = useRideClock();
  const rideClockRef = useRef(rideClock);
  useLayoutEffect(() => {
    rideClockRef.current = rideClock;
  });
  const anchorRef = useRef<ViewAnchor | null>(null);
  const lastWrittenRef = useRef<number | null>(null);
  const scrollbarDraggingRef = useRef(false);
  const [scrollbarDragging, setScrollbarDragging] = useState(false);
  const touchingRef = useRef(false);
  const touchRef = useRef<{
    x: number | null;
    y: number | null;
    up: number;
    minTop: number;
    maxTop: number;
  } | null>(null);
  const rideRef = useRef<{ frame: number; from: number; start: number; duration: number } | null>(null);
  const [atEnd, setAtEnd] = useState(true);
  // meiva:note
  // The reader is in rows that are not mounted (a scrollbar or Home jump into a virtual spacer):
  // nothing is written until rows mount there and the place can be read.
  const freeRef = useRef(false);
  const latest = useRef({ olderAbove, onReaderInRunway, overlayHeight, thresholds, onChange, onUnresolved, pinnedHead, onFree, onRideEnd });
  useLayoutEffect(() => {
    latest.current = { olderAbove, onReaderInRunway, overlayHeight, thresholds, onChange, onUnresolved, pinnedHead, onFree, onRideEnd };
  });
  const readRow = useCallback((vp: HTMLElement) => readRowAnchor(vp, latest.current.pinnedHead), []);

  const viewport = useCallback(
    () => viewportRef.current ?? wrapperRef.current?.querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]') ?? null,
    [viewportRef, wrapperRef],
  );
  const overlaySlackHeight = useCallback(() => overlaySlackRef?.current?.offsetHeight ?? 0, [overlaySlackRef]);
  const contentEnd = useCallback((vp: HTMLElement) => {
    const content = contentRef.current;
    return content
      ? vp.scrollTop + content.getBoundingClientRect().bottom - vp.getBoundingClientRect().top
      : vp.scrollHeight - overlaySlackHeight();
  }, [contentRef, overlaySlackHeight]);
  // meiva:note
  // The scroll offset at which the content's last row clears the slack below the log, and so the
  // dock: the tail, and the end of the scroll range.
  const naturalEnd = useCallback((vp: HTMLElement) =>
    Math.max(0, contentEnd(vp) + overlaySlackHeight() - vp.clientHeight), [contentEnd, overlaySlackHeight]);

  const runwayHeight = useCallback(() => runwayRef?.current?.offsetHeight ?? 0, [runwayRef]);
  // meiva:note
  // The blank runway above the log. While an older page exists it is half a viewport tall: the
  // reader scrolls on into it past the first loaded row instead of stopping there, and the page
  // lands in it while the writer holds the reader's row (half a viewport keeps a loaded row in view
  // to hold). Once no older page exists it stays only while the reader can see it, so the rows they
  // look at never move, and goes in one held step once it is out of view.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  const runwayFor = useCallback((vp: HTMLElement) => {
    if (latest.current.olderAbove) return Math.ceil(vp.clientHeight / 2);
    const current = runwayHeight();
    return vp.scrollTop < current ? current : 0;
  }, [runwayHeight]);
  // meiva:note
  // The writer holds a place in this pass: an anchor it writes, no scrollbar drag or arrow ride, and
  // no finger on a tail. Only then does the runway change, so its change never moves the rows; it
  // waits for the next held pass otherwise.
  const holds = useCallback(() => {
    const anchor = anchorRef.current;
    return anchor !== null && !scrollbarDraggingRef.current && rideRef.current === null &&
      !(touchingRef.current && anchor.kind !== "row");
  }, []);
  const runwayDue = useCallback((vp: HTMLElement) => holds() && runwayFor(vp) !== runwayHeight(), [holds, runwayFor, runwayHeight]);
  const noteReader = useCallback((vp: HTMLElement) => {
    if (vp.scrollTop < runwayHeight()) latest.current.onReaderInRunway?.();
  }, [runwayHeight]);

  // meiva:note
  // The slack below the log is as tall as the dock's rise, so the tail moves with the dock both ways:
  // up as it grows and back down as it shrinks. Under an open runway the log and its slack fill at
  // least the viewport, so the tail of a short log never shows the runway.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  const sizeSlack = useCallback((vp: HTMLElement, underRunway: boolean) => {
    const slack = overlaySlackRef?.current;
    if (!slack) return;
    const fill = underRunway ? Math.ceil(vp.clientHeight - (contentRef.current?.getBoundingClientRect().height ?? 0)) : 0;
    const next = Math.max(fill, latest.current.overlayHeight);
    if (Math.abs(next - slack.offsetHeight) >= 0.5) slack.style.setProperty("height", `${next}px`);
  }, [contentRef, overlaySlackRef]);

  // meiva:note
  // Both bands around the log take their size before the writer holds the anchor, so the hold
  // covers their change.
  const sizeBands = useCallback((vp: HTMLElement) => {
    const runway = holds() ? runwayFor(vp) : runwayHeight();
    sizeSlack(vp, runway > 0);
    const node = runwayRef?.current;
    if (node && Math.abs(runway - node.offsetHeight) >= 0.5) node.style.setProperty("height", `${runway}px`);
  }, [holds, runwayFor, runwayHeight, runwayRef, sizeSlack]);

  // meiva:note
  // The arrow hides at the scrollable end and inside the bottom zone of the natural end.
  const refreshEnd = useCallback((vp: HTMLElement) => {
    const distance = vp.scrollHeight - vp.scrollTop - vp.clientHeight;
    const natural = naturalEnd(vp) - vp.scrollTop;
    const anchor = anchorRef.current;
    const next = anchor?.kind === "bounded-tail" ? natural <= SCROLL_END_ROUNDING_PX :
      rideRef.current !== null || distance <= SCROLL_END_ROUNDING_PX || natural <= bottomZone(vp.clientHeight, latest.current.thresholds);
    setAtEnd((previous) => (previous === next ? previous : next));
  }, [naturalEnd]);

  const write = useCallback((vp: HTMLElement, top: number) => {
    const before = vp.scrollTop;
    const max = Math.max(0, vp.scrollHeight - vp.clientHeight);
    const target = Math.min(Math.max(0, top), max);
    if (Math.abs(before - target) >= 0.5) vp.scrollTop = target;
    const after = vp.scrollTop;
    const shift = after - before;
    if (shift !== 0 && touchRef.current) {
      touchRef.current.minTop += shift;
      touchRef.current.maxTop += shift;
    }
    lastWrittenRef.current = after;
  }, []);

  const setAnchor = useCallback((anchor: ViewAnchor, cause: AnchorChangeCause) => {
    const previous = anchorRef.current;
    anchorRef.current = anchor;
    const same = previous?.kind === anchor.kind && (anchor.kind === "tail" ||
      (previous.kind !== "tail" && previous.row === anchor.row &&
        (anchor.kind === "bounded-tail" || (previous.kind === "row" && Math.abs(previous.offset - anchor.offset) < 0.5 && previous.clearTurnHeader === anchor.clearTurnHeader))));
    if (!same) latest.current.onChange(anchor, cause);
  }, []);

  // meiva:note
  // The reader reaches the tail only at the natural end, within rounding error. The arrow's
  // visibility zone is independent.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  const markFree = useCallback(() => {
    if (freeRef.current) return;
    freeRef.current = true;
    anchorRef.current = null;
    latest.current.onFree?.();
  }, []);

  const derive = useCallback((vp: HTMLElement) => {
    if (naturalEnd(vp) - vp.scrollTop <= SCROLL_END_ROUNDING_PX) {
      freeRef.current = false;
      setAnchor(TAIL, "reader");
      return;
    }
    const row = readRow(vp);
    if (row) {
      freeRef.current = false;
      setAnchor(row, "reader");
    } else {
      // meiva:note
      // A jump into rows that are not mounted: hold no place (nothing to write, no tail to follow)
      // until rows mount there and can be read.
      markFree();
    }
  }, [markFree, naturalEnd, readRow, setAnchor]);

  // meiva:note
  // How far the reader moved since the last write. A browser clamp (content shrank, or the viewport
  // grew, under the last position) is not the reader's: the writer keeps the anchor's offset for when
  // it can restore it. Only the scroll range the browser clamped against tells the two apart, so this
  // is read before the bands around the log are sized: a closing phone keyboard grows the viewport,
  // which clamps a tail and then grows the runway in the same pass.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  const readerDrift = useCallback((vp: HTMLElement) => {
    const last = lastWrittenRef.current;
    if (last === null) return 0;
    const max = Math.max(0, vp.scrollHeight - vp.clientHeight);
    const top = vp.scrollTop;
    const clamped = last > max + 0.5 && Math.abs(top - max) <= CLAMP_ROUNDING_PX;
    return clamped ? 0 : top - last;
  }, []);

  const applyOnce = useCallback(() => {
    const vp = viewport();
    if (!vp) return;
    const drift = readerDrift(vp);
    sizeBands(vp);
    if (scrollbarDraggingRef.current) {
      refreshEnd(vp);
      return;
    }
    if (freeRef.current && !touchingRef.current) {
      derive(vp);
      lastWrittenRef.current = vp.scrollTop;
      refreshEnd(vp);
      return;
    }
    const anchor = anchorRef.current;
    // meiva:note
    // While a finger is down it owns the position: the tail is not pinned under it. A row anchor still
    // takes the finger's movement as the reader's and compensates only rows changing above it (an
    // older page landing mid-drag), so content never jumps under the finger.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
    if (!anchor || rideRef.current || (touchingRef.current && anchor.kind !== "row")) {
      refreshEnd(vp);
      return;
    }
    // meiva:note
    // A position the writer did not leave is the reader's, even before its scroll event arrives (a
    // smooth wheel animation advances between events): compensate any rows changing above it in
    // this commit, then derive the reader's live anchor so `onScroll` does not skip `derive` and
    // leave `anchor.row` / `pin` stale.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
    const hasDrift = Math.abs(drift) >= 0.5;
    const syncReaderAfterDrift = () => {
      if (touchingRef.current) {
        const row = readRow(vp);
        if (row) setAnchor(row, "reader");
        else markFree();
      } else {
        derive(vp);
      }
      lastWrittenRef.current = vp.scrollTop;
    };
    if (hasDrift && anchor.kind === "tail") {
      derive(vp);
      lastWrittenRef.current = vp.scrollTop;
      if (anchorRef.current?.kind === "tail") {
        write(vp, naturalEnd(vp));
      }
      refreshEnd(vp);
      return;
    }
    if ((anchor.kind === "bounded-tail" || (anchor.kind === "row" && anchor.clearTurnHeader)) && hasDrift) {
      syncReaderAfterDrift();
      refreshEnd(vp);
      return;
    }
    if (anchor.kind === "row" && hasDrift) {
      const hit = findRowNode(vp, anchor.row);
      if (hit) {
        write(vp, vp.scrollTop + offsetOf(vp, hit.node) - (anchor.offset - drift));
      }
      syncReaderAfterDrift();
      refreshEnd(vp);
      return;
    }
    if (anchor.kind === "tail") {
      write(vp, naturalEnd(vp));
    } else {
      const hit = findRowNode(vp, anchor.row);
      if (!hit) {
        latest.current.onUnresolved(anchor.row);
        refreshEnd(vp);
        return;
      }
      // meiva:note
      // Found under another identity (a compact re-ranked it, older rows merged into its turn): the
      // anchor takes the identity the row has now, so the next re-key can still trace it.
      const current = rowOf(hit.node, anchor.row, hit.collapsed);
      const clearTurn = anchor.kind === "bounded-tail" || anchor.clearTurnHeader;
      const headerRect = clearTurn ? expandedTurnHeader(hit.node)?.getBoundingClientRect() : null;
      const headerHeight = headerRect && headerRect.height > 0 ? headerRect.height + BAR_STICKY_TOP_GAP_PX : 0;
      const preferredOffset = (anchor.kind === "bounded-tail" ? READING_TOP_PX : anchor.offset) + headerHeight;
      const offset = hit.collapsed ? Math.max(COLLAPSED_MIN_OFFSET_PX, preferredOffset) : preferredOffset;
      const rowTop = vp.scrollTop + offsetOf(vp, hit.node) - offset;
      if (anchor.kind === "row" && anchor.clampToTail) {
        const natural = naturalEnd(vp);
        if (rowTop >= natural - SCROLL_END_ROUNDING_PX) {
          write(vp, natural);
          setAnchor(TAIL, "reader");
        } else {
          write(vp, rowTop);
          setAnchor({ kind: "row", row: current, offset: anchor.offset }, "reader");
        }
      } else {
        if (current !== anchor.row) setAnchor({ ...anchor, row: current }, "reader");
        const target = anchor.kind === "bounded-tail" ? Math.min(naturalEnd(vp), rowTop) : rowTop;
        write(vp, target);
      }
    }
    refreshEnd(vp);
  }, [derive, markFree, naturalEnd, readerDrift, readRow, refreshEnd, setAnchor, sizeBands, viewport, write]);

  // meiva:note
  // The held position can carry a closing runway out of view (the last page landed above the
  // reader): it goes in a second held pass of the same commit.
  const apply = useCallback(() => {
    applyOnce();
    const vp = viewport();
    if (vp && runwayDue(vp)) applyOnce();
  }, [applyOnce, runwayDue, viewport]);

  const finishRide = useCallback(() => {
    const ride = rideRef.current;
    if (!ride) return;
    rideClockRef.current.cancel(ride.frame);
    rideRef.current = null;
    apply();
    latest.current.onRideEnd?.();
  }, [apply]);

  const cancelRide = useCallback(() => {
    const ride = rideRef.current;
    if (!ride) return;
    rideClockRef.current.cancel(ride.frame);
    rideRef.current = null;
  }, []);

  const releaseTailAt = useCallback((vp: HTMLElement) => {
    const current = anchorRef.current;
    if (!current || current.kind === "row" || (current.kind === "bounded-tail" && vp.scrollTop <= 0.5)) return;
    const row = readRow(vp);
    if (!row) return;
    lastWrittenRef.current = vp.scrollTop;
    setAnchor(row, "reader");
  }, [readRow, setAnchor]);

  const place = useCallback((anchor: ViewAnchor, options: { smooth?: boolean } = {}) => {
    const vp = viewport();
    cancelRide();
    freeRef.current = false;
    setAnchor(anchor, "placement");
    if (!vp) return;
    // meiva:note
    // A placement replaces the reader's place outright: no movement since the last write is theirs.
    lastWrittenRef.current = vp.scrollTop;
    // meiva:note
    // The ride steers toward the live natural end every frame, so rows that mount or re-measure on
    // the way (virtual spacers) move the goal, never the deadline.
    if (!scrollbarDraggingRef.current && options.smooth && anchor.kind === "tail") {
      const target = naturalEnd(vp);
      if (Math.abs(vp.scrollTop - target) > 1) {
        const ride = { frame: 0, from: vp.scrollTop, start: rideClockRef.current.now(), duration: rideDuration(target - vp.scrollTop) };
        const tick = () => {
          if (rideRef.current !== ride) return;
          const progress = rideProgress(rideClockRef.current.now() - ride.start, ride.duration);
          write(vp, ride.from + (naturalEnd(vp) - ride.from) * progress);
          if (progress >= 1) finishRide();
          else ride.frame = rideClockRef.current.frame(tick);
        };
        rideRef.current = ride;
        ride.frame = rideClockRef.current.frame(tick);
        refreshEnd(vp);
        return;
      }
    }
    apply();
  }, [apply, cancelRide, finishRide, naturalEnd, refreshEnd, setAnchor, viewport, write]);

  useEffect(() => {
    const vp = viewport();
    if (!vp) return;
    const onScroll = () => {
      const top = vp.scrollTop;
      if (rideRef.current) return;
      if (scrollbarDraggingRef.current || (lastWrittenRef.current !== null && Math.abs(readerDrift(vp)) < 1)) {
        refreshEnd(vp);
        return;
      }
      noteReader(vp);
      const gesture = touchRef.current;
      if (gesture) {
        if (top < gesture.minTop) gesture.minTop = top;
        if (top > gesture.maxTop) gesture.maxTop = top;
      }
      // meiva:note
      // Under a finger the movement stays unattributed: the writer folds it into the row anchor's
      // offset (keeping rows that change above in place) and the release reads the place back.
      if (touchingRef.current) {
        refreshEnd(vp);
        return;
      }
      derive(vp);
      lastWrittenRef.current = vp.scrollTop;
      if (runwayDue(vp)) apply();
      refreshEnd(vp);
    };
    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.deltaY === 0 || Math.abs(event.deltaY) < Math.abs(event.deltaX)) return;
      cancelRide();
      // meiva:note
      // An upward notch leaves the tail before its scroll event: a chunk landing first must not pin.
      if (event.deltaY < -2) {
        releaseTailAt(vp);
        // meiva:note
        // At the runway's top an upward wheel moves nothing and sends no scroll event: it still asks.
        noteReader(vp);
      }
    };
    const onKey = (event: KeyboardEvent) => {
      if (!["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) return;
      cancelRide();
    };
    const onTouchStart = (event: TouchEvent) => {
      touchingRef.current = true;
      cancelRide();
      const top = vp.scrollTop;
      const finger = event.touches.length === 1 ? event.touches[0] : null;
      touchRef.current = {
        x: finger && Number.isFinite(finger.clientX) ? finger.clientX : null,
        y: finger && Number.isFinite(finger.clientY) ? finger.clientY : null,
        up: 0,
        minTop: top,
        maxTop: top,
      };
    };
    const onTouchMove = (event: TouchEvent) => {
      noteReader(vp);
      const gesture = touchRef.current;
      if (!gesture || event.touches.length !== 1 || gesture.y === null) {
        if (gesture) {
          gesture.x = null;
          gesture.y = null;
          gesture.up = 0;
        }
        return;
      }
      const finger = event.touches[0];
      if (!Number.isFinite(finger.clientY)) return;
      const nextX = Number.isFinite(finger.clientX) ? finger.clientX : (gesture.x ?? 0);
      const nextY = finger.clientY;
      const stepX = gesture.x === null ? 0 : nextX - gesture.x;
      const stepY = nextY - gesture.y;
      gesture.x = nextX;
      gesture.y = nextY;
      if (stepY > 0 && Math.abs(stepY) >= Math.abs(stepX)) {
        gesture.up += stepY;
      } else if (stepY < 0) {
        gesture.up = 0;
      }
      if (gesture.up > TOUCH_UPWARD_INTENT_PX && vp.scrollTop <= naturalEnd(vp) + 0.5) {
        releaseTailAt(vp);
      }
    };
    const onTouchEnd = () => {
      touchingRef.current = false;
      const gesture = touchRef.current;
      touchRef.current = null;
      const top = vp.scrollTop;
      if (anchorRef.current?.kind === "bounded-tail" && gesture &&
          Math.max(gesture.maxTop, top) - Math.min(gesture.minTop, top) <= 0.5) {
        apply();
        return;
      }
      derive(vp);
      lastWrittenRef.current = vp.scrollTop;
      refreshEnd(vp);
    };
    vp.addEventListener("scroll", onScroll, { passive: true });
    vp.addEventListener("wheel", onWheel, { passive: true });
    vp.addEventListener("keydown", onKey);
    vp.addEventListener("pointerdown", cancelRide);
    vp.addEventListener("touchstart", onTouchStart, { passive: true });
    vp.addEventListener("touchmove", onTouchMove, { passive: true });
    vp.addEventListener("touchend", onTouchEnd, { passive: true });
    vp.addEventListener("touchcancel", onTouchEnd, { passive: true });
    const scrollbar = wrapperRef.current;
    const clearScrollbarDrag = () => {
      scrollbarDraggingRef.current = false;
      window.removeEventListener("pointerup", onScrollbarEnd, true);
      window.removeEventListener("pointercancel", onScrollbarEnd, true);
      window.removeEventListener("blur", onScrollbarEnd);
    };
    const onScrollbarEnd = () => {
      clearScrollbarDrag();
      setScrollbarDragging(false);
      derive(vp);
      lastWrittenRef.current = vp.scrollTop;
      if (runwayDue(vp)) apply();
      // meiva:note
      // A page never lands under a dragged thumb, where the writer does not hold: the drag asks on release.
      noteReader(vp);
      refreshEnd(vp);
    };
    const onScrollbar = (event: PointerEvent) => {
      if (event.button !== 0 || !(event.target instanceof Element) || !event.target.closest('[data-slot="scroll-area-scrollbar"]')) return;
      cancelRide();
      scrollbarDraggingRef.current = true;
      setScrollbarDragging(true);
      window.addEventListener("pointerup", onScrollbarEnd, true);
      window.addEventListener("pointercancel", onScrollbarEnd, true);
      window.addEventListener("blur", onScrollbarEnd);
    };
    scrollbar?.addEventListener("pointerdown", onScrollbar, { capture: true });
    const observer = viewportObserverFactory ? viewportObserverFactory(() => apply()) : new ResizeObserver(() => apply());
    observer.observe(vp);
    if (contentRef.current) observer.observe(contentRef.current);
    return () => {
      vp.removeEventListener("scroll", onScroll);
      vp.removeEventListener("wheel", onWheel);
      vp.removeEventListener("keydown", onKey);
      vp.removeEventListener("pointerdown", cancelRide);
      vp.removeEventListener("touchstart", onTouchStart);
      vp.removeEventListener("touchmove", onTouchMove);
      vp.removeEventListener("touchend", onTouchEnd);
      vp.removeEventListener("touchcancel", onTouchEnd);
      scrollbar?.removeEventListener("pointerdown", onScrollbar, { capture: true });
      clearScrollbarDrag();
      observer.disconnect();
      cancelRide();
    };
  }, [apply, cancelRide, contentRef, derive, naturalEnd, noteReader, readerDrift, refreshEnd, releaseTailAt, runwayDue, viewport, viewportObserverFactory, wrapperRef]);

  const current = useCallback(() => anchorRef.current, []);
  const riding = useCallback(() => rideRef.current !== null, []);
  const atTail = useCallback(() => {
    const vp = viewport();
    return anchorRef.current?.kind === "tail" ||
      (anchorRef.current?.kind === "bounded-tail" && vp !== null && naturalEnd(vp) - vp.scrollTop <= SCROLL_END_ROUNDING_PX);
  }, [naturalEnd, viewport]);
  const controls = useMemo<ViewportAnchor>(() => ({
    viewport, current, place, apply, runwayHeight, riding, atTail,
  }), [apply, atTail, current, place, riding, runwayHeight, viewport]);
  return { controls, atEnd, dragging: scrollbarDragging };
}
