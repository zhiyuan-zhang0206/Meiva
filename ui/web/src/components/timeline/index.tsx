"use client";

import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import type { BackendTimelineItem, ChatQuote, ConversationAddress, HostFileQuote } from "@/lib/contracts/types";
import { useBrowser } from "@/lib/browser/browser-provider";
import { ScrollArea } from "@/components/ui/scroll-area";
import { findOldestTimelineCursor, isReattachedTimelineContext, standingHeadNoteIds } from "@/lib/timeline/timeline";
import type { OlderLoadOrigin } from "@/lib/timeline/timeline-plan";
import { BAR_CLEAR_TOP_PADDING_CLASS, BAR_HEIGHT_PX, FLEX_1, MIN_H_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

import { mayBeMarkdownMetadata, useMarkdownMetadataClassifier } from "@/components/content/chat-markdown/markdown-source";
import { QuoteNavigation, QuoteSelection } from "./quote/quote";
import { findQuoteRanges, quoteStartInViewport } from "./quote/quote-range";
import { TimelineGroupList, useTimelineGroupWindow } from "./view/group-list";
import { ServerClockOffset } from "./model/reasoning-clock";
import type { ReloadRestoreConfig } from "./model/reading-position";
import { useTimelineExpansion } from "./view/use-timeline-expansion";
import { useStickyThresholds } from "./model/sticky-thresholds";
import { findRowNode, READING_TOP_PX, readTurnAnchor, TAIL, turnHeaderInset, type RowRef, type ViewAnchor } from "./anchor/dom";
import { rankOf } from "./anchor/rows";
import { usePlacement, type RevealDecision } from "./anchor/use-placement";
import { useViewportAnchor, type AnchorChangeCause } from "./anchor/use-viewport-anchor";
import { LoadOlderSpinner, LoadOlderKeyboardButton, ColdLoadSpinner, FOOTER_HEIGHT_VAR, ScrollToBottomButton } from "./overlays";
import { TimelineImageScope, useTimelineInitialImageGate } from "./model/image-loading";

export type { ReloadRestoreConfig } from "./model/reading-position";
export type { RevealDecision } from "./anchor/use-placement";

// meiva:note
// Cold fill: a conversation whose first page does not fill the viewport reads at most this many
// older pages in the background, so a short tail opens with history above it.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
const COLD_FILL_MAX_PAGES = 2;

interface Props {
  onQuote?: (quote: ChatQuote) => void;
  onOpenFileQuote?: (quote: HostFileQuote) => void;
  quoteAgent?: ConversationAddress;
  // meiva:note
  // How far the composer dock rises above its resting band over the bottom of the timeline. It
  // lifts the down arrow and sizes the slack below the log, so the tail always clears the dock.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  bottomOverlayHeight?: number;
  items: readonly BackendTimelineItem[];
  threadKey?: string;
  scrollMemoryKey?: string;
  reloadRestore?: ReloadRestoreConfig;
  viewportObserverFactory?: (callback: ResizeObserverCallback) => ResizeObserver;

  turnActive?: boolean;
  // Since when the agent has been at it: the start of its turn, or of the wait for one.
  activeTurnStartedAt?: string | null;
  serverClockOffsetMs?: number;

  hasMoreOlder?: boolean;
  // meiva:note
  // An older page in flight is not a display state. `loadingOlder` is the
  // concurrency guard that the runway, the keyboard control, the cold
  // first-viewport fill and the placement search all hold;
  // `readerLoadingOlder` says the reader asked for it, and only that presents
  // the loading strip above the messages.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  loadingOlder?: boolean;
  readerLoadingOlder?: boolean;
  onLoadOlder?: (origin: OlderLoadOrigin) => void;

  loading?: boolean;
  // meiva:note
  // The rows are retained from an earlier visit and are being read again.
  revalidating?: boolean;
  maxWidthCss?: string;
  // meiva:note
  // Where a first visit opens: the first delivery past the reader's seen position once that is
  // decided. A saved place always wins over it.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  reveal?: RevealDecision;
  onReadingTail?: (reading: boolean) => void;
  scrollToBottomSignal?: number;
}

const DEFAULT_RELOAD_RESTORE: ReloadRestoreConfig = { state: "disabled" };
const DECIDED_NO_REVEAL: RevealDecision = { decided: true, itemId: null };

export const TimelineView = memo(function TimelineView({
  items,
  threadKey,
  scrollMemoryKey,
  reloadRestore = DEFAULT_RELOAD_RESTORE,
  viewportObserverFactory,
  turnActive = false,
  activeTurnStartedAt = null,
  serverClockOffsetMs = 0,
  hasMoreOlder = false,
  loadingOlder = false,
  readerLoadingOlder = false,
  onLoadOlder,
  loading = false,
  revalidating = false,
  maxWidthCss,
  reveal = DECIDED_NO_REVEAL,
  onReadingTail,
  scrollToBottomSignal,
  onQuote,
  onOpenFileQuote,
  quoteAgent,
  bottomOverlayHeight = 0,
}: Props) {
  const markdownClassifier = useMarkdownMetadataClassifier();
  const isMetadataOnly = markdownClassifier ?? undefined;
  const browser = useBrowser();
  const [quoteRequest, setQuoteRequest] = useState<{ quote: Exclude<ChatQuote, HostFileQuote>; excerpt: string; pages: number } | null>(null);
  const [quoteStatus, setQuoteStatus] = useState<string | null>(null);
  const quoteDestination = useRef<{ row: RowRef; excerpt: string } | null>(null);
  const clearQuoteHighlight = useRef<(() => void) | null>(null);
  const resolvingMarkdown = markdownClassifier === undefined &&
    items.some((item) => item.kind === "assistant_message" && mayBeMarkdownMetadata(item.payload));

  // meiva:note
  // The `<div>` at the end of the log also marks the last content box. It
  // keeps the log's bottom padding inside the scroll range. Without that element
  // the last row overflows the log by exactly that padding and the gap above the
  // composer's rule silently falls to the composer's share alone (measured
  // 10px → 4px at 1440x900 with it removed). Delete it only together with a
  // replacement that keeps the padding.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  const endRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const overlaySlackRef = useRef<HTMLDivElement>(null);
  const runwayRef = useRef<HTMLDivElement>(null);

  const { turnOverrides, toggleTurn, overrides, toggleExpanded } = useTimelineExpansion({ threadKey, reloadRestore });
  const thresholds = useStickyThresholds();

  const handlers = useRef<{
    onChange: (anchor: ViewAnchor, cause: AnchorChangeCause) => void;
    onUnresolved: (row: RowRef) => void;
    onFree: () => void;
    onRideEnd: () => void;
  }>({ onChange: () => undefined, onUnresolved: () => undefined, onFree: () => undefined, onRideEnd: () => undefined });
  const onAnchorChange = useCallback((anchor: ViewAnchor, cause: AnchorChangeCause) => handlers.current.onChange(anchor, cause), []);
  const onUnresolved = useCallback((row: RowRef) => handlers.current.onUnresolved(row), []);
  const onFree = useCallback(() => handlers.current.onFree(), []);
  const onRideEnd = useCallback(() => handlers.current.onRideEnd(), []);
  const pinnedHeadIds = useMemo(() => {
    const notes = standingHeadNoteIds(items);
    return new Set(items.filter((item) => isReattachedTimelineContext(item) || notes.has(item.item_id)).map((item) => item.item_id));
  }, [items]);
  const pinnedHeadRef = useRef(pinnedHeadIds);
  useLayoutEffect(() => { pinnedHeadRef.current = pinnedHeadIds; });
  const pinnedHead = useCallback((id: string) => pinnedHeadRef.current.has(id), []);
  // meiva:note
  // The arrow sits above the dock; the slack below the log is sized by the anchor's writer.
  const normalizedOverlayHeight = Math.max(0, Math.ceil(bottomOverlayHeight));
  useLayoutEffect(() => {
    const wrapper = wrapperRef.current;
    if (!wrapper) return;
    wrapper.style.setProperty(FOOTER_HEIGHT_VAR, `${normalizedOverlayHeight}px`);
    return () => {
      if (normalizedOverlayHeight === 0) wrapper.style.removeProperty(FOOTER_HEIGHT_VAR);
    };
  }, [normalizedOverlayHeight]);
  // meiva:note
  // The runway request reads the latest paging state (`pullOlderPage` below) through this ref.
  const pullOlderRef = useRef<() => boolean>(() => false);
  const onReaderInRunway = useCallback(() => {
    if (pullOlderRef.current()) pullOlderRef.current = () => false;
  }, []);
  const { controls, atEnd, dragging } = useViewportAnchor({
    wrapperRef, viewportRef, contentRef, overlaySlackRef, runwayRef, olderAbove: hasMoreOlder && !!onLoadOlder, onReaderInRunway,
    overlayHeight: normalizedOverlayHeight, thresholds,
    onChange: onAnchorChange, onUnresolved, pinnedHead, onFree, onRideEnd, viewportObserverFactory,
  });

  // meiva:note
  // A first page that does not fill the viewport reads up to COLD_FILL_MAX_PAGES older pages before a
  // first visit opens, so history never lands above rows the reader is already looking at.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  const logFills = useCallback((viewport: HTMLElement) =>
    (contentRef.current?.getBoundingClientRect().height ?? 0) > viewport.clientHeight, []);
  const coldFill = useRef<{ pages: number; open: boolean; requested: string | null; sawLoading: boolean }>({
    pages: 0, open: true, requested: null, sawLoading: false,
  });
  const filling = useCallback(() => {
    const fill = coldFill.current;
    const viewport = controls.viewport();
    if (!fill.open || loading || !viewport || viewport.clientHeight <= 0 || !hasMoreOlder || !onLoadOlder) return false;
    if (logFills(viewport)) return false;
    const inFlight = loadingOlder || (fill.requested !== null && fill.requested === (findOldestTimelineCursor(items)?.item_id ?? null));
    return fill.pages < COLD_FILL_MAX_PAGES || inFlight;
  }, [items, controls, hasMoreOlder, loading, loadingOlder, logFills, onLoadOlder]);
  const openingShown = useRef(false);
  const placement = usePlacement({
    threadKey,
    entryKey: scrollMemoryKey,
    reloadRestore,
    items,
    loading,
    revalidating,
    hasMoreOlder,
    loadingOlder,
    onLoadOlder,
    reveal: resolvingMarkdown ? { ...reveal, decided: false } : reveal,
    isMetadataOnly,
    openingShown,
    anchor: controls,
    filling,
  });
  handlers.current = { onChange: placement.onAnchorChange, onUnresolved: placement.onUnresolved, onFree: placement.onFree, onRideEnd: () => undefined };
  const { visible, scopeValue: imageScope } = useTimelineInitialImageGate(threadKey, placement.visible);
  useEffect(() => {
    onReadingTail?.(visible && !loading && !placement.provisional && atEnd);
    return () => onReadingTail?.(false);
  }, [atEnd, loading, onReadingTail, placement.provisional, visible]);
  // meiva:note
  // The writer applies after placement has seen this commit's rows and before the window measures it.
  useLayoutEffect(() => {
    controls.apply();
    if (!visible || loading || openingShown.current) return;
    const viewport = controls.viewport();
    const current = controls.current();
    if (!viewport || !current || (current.kind !== "tail" && !findRowNode(viewport, current.row))) return;
    openingShown.current = true;
  });

  const isFollowing = useCallback(() => !dragging && controls.current()?.kind === "tail", [controls, dragging]);
  const { groupEntries, virtualEnabled, virtualRange, rowRange } = useTimelineGroupWindow({
    items,
    threadKey,
    turnOverrides,
    turnActive,
    viewportRef,
    contentRef,
    isFollowing,
    pin: dragging ? null : placement.pin,
    isMetadataOnly,
  });


  // meiva:note
  // History paging: the reader's own input that leaves the runway above the log in view, or the
  // keyboard control, requests the next older page; a cold fill reads ahead for a short first page.
  // Input requests, never a commit or a position the writer set: a page that lands empty or fails
  // moves nothing, so the next input is its retry. A request disarms the input until the next commit
  // brings its in-flight flag.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  const pullOlderPage = useCallback(() => {
    if (!visible || !hasMoreOlder || loadingOlder || !onLoadOlder) return false;
    coldFill.current.open = false;
    onLoadOlder("reader");
    return true;
  }, [hasMoreOlder, loadingOlder, onLoadOlder, visible]);
  useLayoutEffect(() => { pullOlderRef.current = pullOlderPage; });
  useLayoutEffect(() => {
    const fill = coldFill.current;
    const viewport = controls.viewport();
    if (!fill.open || !placement.canColdFill() || loading || !viewport || viewport.clientHeight <= 0 || items.length === 0) return;
    if (loadingOlder) {
      if (fill.requested !== null) fill.sawLoading = true;
      return;
    }
    const oldest = findOldestTimelineCursor(items)?.item_id ?? null;
    // meiva:note
    // One page at a time: the next waits until the last one has landed (the oldest row moved); a
    // page that ended without reaching further back ends the fill.
    if (fill.requested !== null && fill.requested === oldest) {
      if (fill.sawLoading) fill.open = false;
      return;
    }
    fill.sawLoading = false;
    if (logFills(viewport) || fill.pages >= COLD_FILL_MAX_PAGES || !hasMoreOlder || !onLoadOlder) {
      fill.open = false;
      return;
    }
    fill.pages += 1;
    fill.requested = oldest;
    onLoadOlder("background");
  });

  // meiva:note
  // Manual expansion keeps the clicked header where it is and releases tail following, including
  // for active work. Collapsing follows the tail if the shortened
  // content ends before the clicked offset can be restored.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/live-block.md
  const handleToggleTurn = useCallback(
    (id: string, currentlyExpanded: boolean, button: HTMLButtonElement) => {
      const viewport = controls.viewport();
      const header = viewport ? readTurnAnchor(viewport, button) : null;
      if (header) {
        if (currentlyExpanded) placement.request({ ...header, clampToTail: true });
        else controls.place(header);
      }
      toggleTurn(id, currentlyExpanded);
    },
    [controls, placement, toggleTurn],
  );

  // meiva:note
  // The arrow and a send ride to the tail and follow it.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  const { request } = placement;
  const handleScrollToBottom = useCallback(() => {
    request(TAIL, { smooth: true });
  }, [request]);

  const lastScrollSignalRef = useRef(scrollToBottomSignal ?? 0);
  useLayoutEffect(() => {
    if (scrollToBottomSignal === undefined || scrollToBottomSignal <= lastScrollSignalRef.current) return;
    lastScrollSignalRef.current = scrollToBottomSignal;
    request(TAIL, { smooth: true });
  }, [request, scrollToBottomSignal]);

  const openMessageQuote = useCallback((quote: Exclude<ChatQuote, HostFileQuote>, excerpt: string) => {
    if (typeof quote.source_agent_id === "number" && !quote.source_seq && quote.source_inbound_id == null) {
      setQuoteStatus("Original message is currently unavailable.");
      return;
    }
    setQuoteStatus(null);
    setQuoteRequest({ quote, excerpt, pages: 0 });
  }, []);
  const quoteNavigation = useMemo(() => ({ openMessage: openMessageQuote, openFile: onOpenFileQuote }), [openMessageQuote, onOpenFileQuote]);
  useEffect(() => {
    if (!quoteRequest) return;
    const { quote, excerpt, pages } = quoteRequest;
    const item = items.find((candidate) =>
      quote.source_agent_id === (quoteAgent ?? Number(threadKey)) &&
      (typeof quote.source_agent_id === "string" ? candidate.item_id === quote.source_item_id :
        quote.source_seq ? candidate.runtimeSeq === quote.source_seq && candidate.item_id === quote.source_item_id :
        quote.source_inbound_id != null && candidate.inbound_id === quote.source_inbound_id));
    if (item) {
      const entry = groupEntries.find(({ group }) => group.kind === "single" ? group.member.item === item : group.members.some((member) => member.item === item));
      if (entry && !entry.runExpanded) toggleTurn(entry.groupKey, false);
      toggleExpanded(item.item_id, false);
      const row = { itemId: item.item_id, rank: rankOf(item) };
      quoteDestination.current = { row, excerpt };
      placement.request({ kind: "row", row, offset: READING_TOP_PX, clearTurnHeader: true });
      setQuoteRequest(null);
    } else if (!loadingOlder && hasMoreOlder && onLoadOlder && pages < 3) {
      setQuoteRequest({ quote, excerpt, pages: pages + 1 });
      onLoadOlder("reader");
    } else if (!loadingOlder) {
      setQuoteStatus("Original message is currently unavailable.");
      setQuoteRequest(null);
    }
  }, [quoteRequest, items, threadKey, quoteAgent, groupEntries, placement, toggleTurn, toggleExpanded, loadingOlder, hasMoreOlder, onLoadOlder]);

  useLayoutEffect(() => () => {
    quoteDestination.current = null;
    clearQuoteHighlight.current?.();
    clearQuoteHighlight.current = null;
  }, [threadKey]);

  useLayoutEffect(() => {
    const destination = quoteDestination.current;
    const viewport = controls.viewport();
    if (!destination || !viewport) return;
    const hit = findRowNode(viewport, destination.row);
    if (!hit || hit.collapsed) return;
    quoteDestination.current = null;

    // Placement first opens and pins the row. With the DOM mounted we can keep the
    // usual timeline anchor, with an offset into the row instead of its top edge.
    const ranges = findQuoteRanges(hit.node, destination.excerpt);
    const bounds = ranges.map((range) => range.getBoundingClientRect()).filter((rect) => rect.height > 0);
    if (bounds.length) {
      const top = Math.min(...bounds.map((rect) => rect.top));
      const bottom = Math.max(...bounds.map((rect) => rect.bottom));
      const header = turnHeaderInset(hit.node);
      const visibleTop = READING_TOP_PX + header;
      const visibleBottom = viewport.clientHeight - normalizedOverlayHeight;
      const start = quoteStartInViewport(visibleTop, visibleBottom, bottom - top);
      controls.place({
        kind: "row", row: destination.row, clearTurnHeader: true,
        offset: start - header - (top - hit.node.getBoundingClientRect().top),
      });
    }
    clearQuoteHighlight.current?.();
    clearQuoteHighlight.current = browser.view.highlight(hit.node, ranges);
  });

  const [announcedTurnActive, setAnnouncedTurnActive] = useState(turnActive);
  const [turnAnnouncement, setTurnAnnouncement] = useState<string | null>(null);
  if (announcedTurnActive !== turnActive) {
    setAnnouncedTurnActive(turnActive);
    setTurnAnnouncement(turnActive ? "Agent is responding." : "Agent response complete.");
  }

  const showRing = loading || !visible;
  return (
    <TimelineImageScope value={imageScope}>
    <QuoteNavigation.Provider value={quoteNavigation}>
    <div ref={wrapperRef} className={cn("relative z-0", FLEX_1, MIN_H_0, OVERFLOW_HIDDEN)}>
      {onQuote ? <QuoteSelection scope={wrapperRef} items={items} agentId={quoteAgent ?? Number(threadKey)} onQuote={onQuote}
        topInset={BAR_HEIGHT_PX} bottomInset={normalizedOverlayHeight} /> : null}
      {quoteStatus ? <div role="status" className="absolute bottom-12 left-4 z-40 rounded border border-border bg-background px-3 py-2 text-sm">{quoteStatus}</div> : null}
      <LoadOlderSpinner loadingOlder={readerLoadingOlder && !showRing} />
      {hasMoreOlder && onLoadOlder ? <LoadOlderKeyboardButton loading={loadingOlder} onClick={pullOlderPage} /> : null}
      <ColdLoadSpinner show={showRing} />
      <ScrollArea
        className="h-full text-[13px] leading-relaxed"
        viewportRef={viewportRef}
        viewportClassName="[overflow-anchor:none] overscroll-y-contain"
        scrollbarClassName="z-30"
        scrollbarActivity="input"
      >
        <div
          // meiva:note
          // Rows are hidden (not unmounted) until their place is resolved: the first painted frame is
          // the destination.
          // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
          className="w-full"
          style={visible ? undefined : { visibility: "hidden" }}
          data-timeline-column
          data-thread-key={threadKey}
        >
          <div ref={runwayRef} data-timeline-runway aria-hidden="true" />
          <div
            ref={contentRef}
            role="log"
            data-timeline-item-count={items.length}
            aria-live="polite"
            aria-relevant="additions"
            aria-busy={!visible}
            style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
            // meiva:note
            // `timeline-log` holds the bottom padding: the breathing room between the last message /
            // Live Activity Window and the composer's top rule; endRef below keeps the padding inside
            // the log.
            // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
            className={cn("timeline-log mx-auto w-full px-2 space-y-3 sm:px-4", BAR_CLEAR_TOP_PADDING_CLASS, virtualEnabled && "timeline-virtual")}
          >
            {turnAnnouncement ? (
              <span key={turnAnnouncement} className="sr-only" data-testid="timeline-turn-announcement">
                {turnAnnouncement}
              </span>
            ) : null}
            <ServerClockOffset.Provider value={serverClockOffsetMs}>
              <TimelineGroupList
                items={items}
                hasMoreOlder={hasMoreOlder}
                turnActive={turnActive}
                loading={showRing || readerLoadingOlder}
                activeTurnStartedAt={activeTurnStartedAt}
                overrides={overrides}
                toggleExpanded={toggleExpanded}
                toggleTurn={handleToggleTurn}
                groupEntries={groupEntries}
                virtualEnabled={virtualEnabled}
                virtualRange={virtualRange}
                rowRange={rowRange}
              />
            </ServerClockOffset.Provider>
            <div ref={endRef} />
          </div>
          <div ref={overlaySlackRef} data-timeline-overlay-slack aria-hidden="true" />
        </div>
      </ScrollArea>
      <ScrollToBottomButton atBottom={visible ? atEnd : !placement.searching} onClick={handleScrollToBottom} />
    </div>
    </QuoteNavigation.Provider>
    </TimelineImageScope>
  );
});
