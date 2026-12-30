"use client";

import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import type { ChatQuote } from "@/lib/contracts/types";

export const QUOTE_POPOVER_ESTIMATED_WIDTH = 148;
export const QUOTE_POPOVER_ESTIMATED_HEIGHT = 40;
export const HTML_SELECTION_MESSAGE_TYPE = "meiva:html-selection";
export const HTML_SELECTION_CLEAR_TYPE = "meiva:html-selection-clear";
const MAX_HTML_SELECTION_IPC_CHARS = 8192;

export type MeasurableRange = Pick<Range, "getBoundingClientRect"> &
  Partial<Pick<Range, "getClientRects">>;

export interface QuoteRect {
  readonly left: number;
  readonly top: number;
  readonly right: number;
  readonly bottom: number;
  readonly width: number;
  readonly height: number;
}

// meiva:note
// The visible band of a quoting surface: its box minus any floating header bar over its top and
// composer dock risen over its bottom.
export interface QuoteViewport {
  frame: DOMRect;
  topInset: number;
  bottomInset: number;
}

function selectedLineRects(range: MeasurableRange): DOMRect[] {
  const rects = range.getClientRects
    ? Array.from(range.getClientRects()).filter((rect) => rect.width > 0 || rect.height > 0)
    : [];
  return rects.length > 0 ? rects : [range.getBoundingClientRect()];
}

export function quotePopoverPlacementForRect(
  anchor: QuoteRect,
  { frame, topInset, bottomInset }: QuoteViewport,
  popover: { width: number; height: number } = {
    width: QUOTE_POPOVER_ESTIMATED_WIDTH,
    height: QUOTE_POPOVER_ESTIMATED_HEIGHT,
  },
): { left: number; top: number } | null {
  const bandTop = frame.top + topInset;
  const bandBottom = frame.bottom - bottomInset;
  const visible =
    (anchor.width > 0 || anchor.height > 0) &&
    anchor.bottom > bandTop &&
    anchor.top < bandBottom &&
    anchor.right > frame.left &&
    anchor.left < frame.right;
  if (!visible) return null;
  return {
    left: Math.max(8, Math.min(anchor.right - frame.left + 4, frame.width - popover.width - 8)),
    top: Math.max(
      topInset + 4,
      Math.min(anchor.bottom - frame.top + 6, frame.height - bottomInset - popover.height - 6),
    ),
  };
}

// meiva:note
// Where the Quote menu sits for a selection, relative to the surface's box, or null when no
// selected line is in view. Recomputed from the live range on every scroll and resize: a selection
// that leaves view keeps its menu hidden, not dismissed, and returns once scrolled back.
export function quotePopoverPlacement(
  range: MeasurableRange,
  viewport: QuoteViewport,
  popover: { width: number; height: number } = {
    width: QUOTE_POPOVER_ESTIMATED_WIDTH,
    height: QUOTE_POPOVER_ESTIMATED_HEIGHT,
  },
): { left: number; top: number } | null {
  const bandTop = viewport.frame.top + viewport.topInset;
  const bandBottom = viewport.frame.bottom - viewport.bottomInset;
  const anchor = selectedLineRects(range)
    .filter(
      (rect) =>
        rect.bottom > bandTop &&
        rect.top < bandBottom &&
        rect.right > viewport.frame.left &&
        rect.left < viewport.frame.right,
    )
    .at(-1);
  if (!anchor) return null;
  return quotePopoverPlacementForRect(anchor, viewport, popover);
}

function measurePopover(popover: HTMLDivElement): { width: number; height: number } {
  return {
    width: popover.offsetWidth > 0 ? popover.offsetWidth : QUOTE_POPOVER_ESTIMATED_WIDTH,
    height: popover.offsetHeight > 0 ? popover.offsetHeight : QUOTE_POPOVER_ESTIMATED_HEIGHT,
  };
}

function QuotePopoverView({
  popoverRef,
  text,
  onAccept,
}: {
  popoverRef: RefObject<HTMLDivElement | null>;
  text: string;
  onAccept: () => void;
}) {
  const tooLong = Array.from(text).length > 4000;
  return (
    <div
      ref={popoverRef}
      data-testid="quote-selection-popover"
      className="absolute z-40 rounded-md border border-border bg-background px-3 py-2 text-sm shadow-md"
    >
      {tooLong ? (
        <span role="status">Select less text. Quotes can contain up to 4,000 Markdown characters.</span>
      ) : (
        <button
          type="button"
          onPointerDown={(event) => event.preventDefault()}
          onClick={onAccept}
        >
          Quote selection
        </button>
      )}
    </div>
  );
}

interface RangeCandidate<TQuote extends ChatQuote> {
  readonly quote: TQuote;
  readonly range: Range;
}

export function RangeQuotePopover<TQuote extends ChatQuote>({
  scope,
  resolve,
  onQuote,
  topInset = 0,
  bottomInset = 0,
}: {
  scope: RefObject<HTMLElement | null>;
  resolve: (range: Range, root: HTMLElement) => TQuote | null;
  onQuote?: (quote: TQuote) => void;
  topInset?: number;
  bottomInset?: number;
}) {
  const browser = useBrowser();
  const popoverRef = useRef<HTMLDivElement>(null);
  const [candidate, setCandidate] = useState<RangeCandidate<TQuote> | null>(null);
  useEffect(() => {
    const root = scope.current;
    if (!root || !onQuote) return;
    const changed = () => {
      const range = browser.selection.read(root);
      const quote = range ? resolve(range, root) : null;
      setCandidate(range && quote ? { quote, range } : null);
    };
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || !popoverRef.current) return;
      browser.selection.clear(root);
      setCandidate(null);
    };
    const doc = root.ownerDocument;
    doc.addEventListener("keydown", dismissOnEscape);
    const stopSelection = browser.selection.subscribe(root, changed);
    return () => {
      doc.removeEventListener("keydown", dismissOnEscape);
      stopSelection();
    };
  }, [browser, scope, resolve, onQuote]);
  useLayoutEffect(() => {
    const popover = popoverRef.current;
    const root = scope.current;
    if (!candidate || !popover || !root) return;
    const place = () => {
      popover.hidden = false;
      const spot = quotePopoverPlacement(
        candidate.range,
        { frame: root.getBoundingClientRect(), topInset, bottomInset },
        measurePopover(popover),
      );
      popover.hidden = spot === null;
      if (!spot) return;
      popover.style.left = `${spot.left}px`;
      popover.style.top = `${spot.top}px`;
    };
    place();
    root.addEventListener("scroll", place, { capture: true, passive: true });
    const stopSize = browser.size.observe(root, place);
    return () => {
      root.removeEventListener("scroll", place, { capture: true });
      stopSize();
    };
  }, [browser, candidate, scope, topInset, bottomInset]);
  if (!candidate || !onQuote) return null;
  return (
    <QuotePopoverView
      popoverRef={popoverRef}
      text={candidate.quote.text}
      onAccept={() => {
        const root = scope.current;
        if (root) browser.selection.clear(root);
        onQuote(candidate.quote);
        setCandidate(null);
      }}
    />
  );
}

export type HtmlSelectionEvent =
  | { readonly kind: "clear" }
  | { readonly kind: "selection"; readonly text: string; readonly rect: QuoteRect };

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readRect(value: unknown): QuoteRect | null {
  if (!isPlainRecord(value)) return null;
  const { left, top, right, bottom, width, height } = value;
  if (
    !isFiniteNumber(left) ||
    !isFiniteNumber(top) ||
    !isFiniteNumber(right) ||
    !isFiniteNumber(bottom) ||
    !isFiniteNumber(width) ||
    !isFiniteNumber(height)
  ) {
    return null;
  }
  if (width < 0 || height < 0 || (width === 0 && height === 0)) return null;
  return { left, top, right, bottom, width, height };
}

/** Validate a `postMessage` selection payload strictly bound to the preview iframe window. */
export function readHtmlSelectionMessage(
  event: MessageEvent,
  expectedSource: Window | null | undefined,
): HtmlSelectionEvent | null {
  if (!expectedSource || event.source !== expectedSource) return null;
  const data: unknown = event.data;
  if (!isPlainRecord(data) || data.type !== HTML_SELECTION_MESSAGE_TYPE) return null;
  if (typeof data.text !== "string" || data.text.length > MAX_HTML_SELECTION_IPC_CHARS) {
    return null;
  }
  const text = data.text.trim();
  if (!text || data.rect === null) return { kind: "clear" };
  const rect = readRect(data.rect);
  if (!rect) return null;
  return { kind: "selection", text, rect };
}

export function HtmlQuotePopover({
  scope,
  iframeRef,
  resetKey,
  onSelectText,
}: {
  scope: RefObject<HTMLElement | null>;
  iframeRef: RefObject<HTMLIFrameElement | null>;
  resetKey: string;
  onSelectText?: (text: string) => void;
}) {
  const browser = useBrowser();
  const popoverRef = useRef<HTMLDivElement>(null);
  const [selection, setSelection] = useState<{
    readonly key: string;
    readonly text: string;
    readonly rect: QuoteRect;
  } | null>(null);
  useEffect(() => {
    const root = scope.current;
    const view = root?.ownerDocument.defaultView;
    if (!root || !view || !onSelectText) return;
    const handleMessage = (event: MessageEvent) => {
      const parsed = readHtmlSelectionMessage(event, iframeRef.current?.contentWindow);
      if (!parsed) return;
      if (parsed.kind === "clear") setSelection(null);
      else setSelection({ key: resetKey, text: parsed.text, rect: parsed.rect });
    };
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setSelection(null);
    };
    view.addEventListener("message", handleMessage);
    root.ownerDocument.addEventListener("keydown", dismissOnEscape);
    return () => {
      view.removeEventListener("message", handleMessage);
      root.ownerDocument.removeEventListener("keydown", dismissOnEscape);
    };
  }, [scope, iframeRef, resetKey, onSelectText]);

  const active = selection?.key === resetKey ? selection : null;
  useLayoutEffect(() => {
    const popover = popoverRef.current;
    const root = scope.current;
    const iframe = iframeRef.current;
    if (!active || !popover || !root || !iframe) return;
    const place = () => {
      popover.hidden = false;
      const frame = root.getBoundingClientRect();
      const iframeBox = iframe.getBoundingClientRect();
      const translated: QuoteRect = {
        left: iframeBox.left + active.rect.left,
        top: iframeBox.top + active.rect.top,
        right: iframeBox.left + active.rect.right,
        bottom: iframeBox.top + active.rect.bottom,
        width: active.rect.width,
        height: active.rect.height,
      };
      const spot = quotePopoverPlacementForRect(
        translated,
        { frame, topInset: 0, bottomInset: 0 },
        measurePopover(popover),
      );
      popover.hidden = spot === null;
      if (!spot) return;
      popover.style.left = `${spot.left}px`;
      popover.style.top = `${spot.top}px`;
    };
    place();
    const stopSize = browser.size.observe(root, place);
    return stopSize;
  }, [browser, active, scope, iframeRef]);

  if (!active || !onSelectText) return null;
  return (
    <QuotePopoverView
      popoverRef={popoverRef}
      text={active.text}
      onAccept={() => {
        onSelectText(active.text);
        setSelection(null);
        iframeRef.current?.contentWindow?.postMessage({ type: HTML_SELECTION_CLEAR_TYPE }, "*");
      }}
    />
  );
}
