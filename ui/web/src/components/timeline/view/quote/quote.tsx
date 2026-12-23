"use client";

import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { ChatMarkdown } from "@/components/content/markdown";
import { OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { quoteExcluded, selectionMarkdown } from "./selection-markdown";
import { inboundChatAuthor, messageCardConfig } from "../../card";
import { useSenderRoster } from "../../sender-roster";
import type { SenderRoster } from "@/lib/format/inbound-source";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { BackendTimelineItem, ChatQuote, ConversationAddress } from "@/lib/contracts/types";

export const QuoteTarget = createContext<{ itemId: string; token: number } | null>(null);
export const QuoteNavigation = createContext<((quote: ChatQuote) => void) | null>(null);

export const QUOTE_POPOVER_ESTIMATED_WIDTH = 148;
export const QUOTE_POPOVER_ESTIMATED_HEIGHT = 40;

export function QuoteCard({ quote }: { quote: ChatQuote }) {
  const navigate = useContext(QuoteNavigation);
  const browser = useBrowser();
  const viewport = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflow, setOverflow] = useState(false);
  useLayoutEffect(() => {
    const box = viewport.current;
    const content = box?.firstElementChild;
    if (!box || !content || expanded) return;
    const measure = () => setOverflow(box.scrollHeight > box.clientHeight + 1);
    measure();
    const stopBox = browser.size.observe(box, measure);
    const stopContent = browser.size.observe(content, measure);
    return () => {
      stopBox();
      stopContent();
    };
  }, [browser, expanded, quote.text]);
  return (
    <div data-quote-exclude data-testid="quote-card" className="mb-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-sm text-muted-foreground">
      <button type="button" className="text-left text-xs underline-offset-2 hover:underline" onClick={() => navigate?.(quote)}>{`Quoted · ${quote.author}`}</button>
      <div
        ref={viewport}
        data-testid="quote-card-content"
        className={cn("quote-markdown mt-1", !expanded && ["max-h-32", OVERFLOW_HIDDEN],
          !expanded && overflow && "mask-[linear-gradient(black_75%,transparent)]")}
      >
        <ChatMarkdown content={quote.text} />
      </div>
      {(overflow || expanded) && (
        <button type="button" aria-expanded={expanded} className="mt-1 text-xs underline-offset-2 hover:underline"
          onClick={() => setExpanded((value) => !value)}>
          {expanded ? "Collapse quote" : "Show full quote"}
        </button>
      )}
    </div>
  );
}

function parentElement(node: Node): Element | null {
  return node.nodeType === 1 ? node as Element : node.parentElement;
}

// meiva:note
// Endpoints must share one rendered body; chrome, inputs and multi-row ranges never qualify.
export function quoteFromRange(range: Range, scope: Element, items: readonly BackendTimelineItem[], agentId: ConversationAddress, roster?: SenderRoster): ChatQuote | null {
  const start = parentElement(range.startContainer);
  const end = parentElement(range.endContainer);
  if (!start || !end) return null;
  const body = start.closest("[data-quote-body]");
  if (!body || !scope.contains(body) || body !== end.closest("[data-quote-body]")) return null;
  if (start.closest(quoteExcluded) || end.closest(quoteExcluded)) return null;
  const row = body.closest(".timeline-item[data-item-id]");
  const item = items.find((candidate) => candidate.item_id === row?.getAttribute("data-item-id"));
  if (!item || item.partial || (item.runtimeSeq && !item.runtimeQuoteEligible)) return null;
  if (!["user_message", "assistant_message", "tool_call", "reasoning", "tool_call_output", "system_note"].includes(item.kind)) return null;
  if (typeof agentId === "string" && item.runtimeQuoteEligible === false) return null;
  const text = selectionMarkdown(range, body);
  if (!text) return null;
  // meiva:note
  // The conversation's own agent is named without its alias: a quote can only come from the
  // conversation it is sent in, so the number says nothing.
  const isInbound = item.kind === "user_message" || (item.kind === "system_note" && item.note_type === "peer_message");
  return {
    ...(typeof agentId === "number" ? { source_agent_id: agentId } : {
      source_agent_id: agentId,
      source_role: isInbound ? "user" as const : "assistant" as const,
    }),
    source_item_id: item.item_id,
    ...(item.runtimeSeq ? { source_seq: item.runtimeSeq } : {}),
    author: isInbound ? (inboundChatAuthor(item, roster) ?? messageCardConfig(item, roster)?.title ?? item.source ?? "User") : "Agent",
    created_at: item.created_at ?? "", text,
    source_message_id: item.source_message_id, source_inbound_id: item.source_inbound_id ?? item.inbound_id,
    source_block_idx: item.source_block_idx,
  };
}

export type MeasurableRange = Pick<Range, "getBoundingClientRect"> &
  Partial<Pick<Range, "getClientRects">>;

// meiva:note
// The part of the timeline a reader actually sees: the timeline's box minus the floating header bar
// over its top and the composer dock risen over its bottom.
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

// meiva:note
// Where the Quote menu sits for a selection, relative to the timeline's box, or null when no
// selected line is in view. It anchors at the bottom-right of the last selected line the reader can
// see — the last selected character when the whole selection is in view — and stays inside the
// visible band, so it never slides under the header bar or the composer dock. It is recomputed from
// the live range on every scroll and resize: a selection that leaves view keeps its menu hidden, not
// dismissed, and the menu returns where the selection is once it scrolls back (matching ChatGPT).
export function quotePopoverPlacement(
  range: MeasurableRange,
  { frame, topInset, bottomInset }: QuoteViewport,
  popover: { width: number; height: number } = { width: QUOTE_POPOVER_ESTIMATED_WIDTH, height: QUOTE_POPOVER_ESTIMATED_HEIGHT },
): { left: number; top: number } | null {
  const bandTop = frame.top + topInset;
  const bandBottom = frame.bottom - bottomInset;
  const anchor = selectedLineRects(range)
    .filter((rect) => rect.bottom > bandTop && rect.top < bandBottom && rect.right > frame.left && rect.left < frame.right)
    .at(-1);
  if (!anchor) return null;
  return {
    left: Math.max(8, Math.min(anchor.right - frame.left + 4, frame.width - popover.width - 8)),
    top: Math.max(topInset + 4, Math.min(anchor.bottom - frame.top + 6, frame.height - bottomInset - popover.height - 6)),
  };
}

interface QuoteCandidate {
  quote: ChatQuote;
  range: Range;
}

export function QuoteSelection({ scope, items, agentId, onQuote, topInset, bottomInset }: {
  scope: RefObject<HTMLDivElement | null>; items: readonly BackendTimelineItem[];
  agentId: ConversationAddress; onQuote?: (quote: ChatQuote) => void;
  topInset: number; bottomInset: number;
}) {
  const browser = useBrowser();
  const popoverRef = useRef<HTMLDivElement>(null);
  const roster = useSenderRoster();
  const [candidate, setCandidate] = useState<QuoteCandidate | null>(null);
  useEffect(() => {
    const root = scope.current;
    if (!root || !onQuote) return;
    const changed = () => {
      const range = browser.selection.read(root);
      const quote = range ? quoteFromRange(range, root, items, agentId, roster) : null;
      setCandidate(range && quote ? { quote, range } : null);
    };
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setCandidate(null);
    };
    const doc = root.ownerDocument;
    doc.addEventListener("keydown", dismissOnEscape);
    const stopSelection = browser.selection.subscribe(root, changed);
    return () => {
      doc.removeEventListener("keydown", dismissOnEscape);
      stopSelection();
    };
  }, [browser, scope, items, agentId, onQuote, roster]);
  // meiva:note
  // Placement follows the selection's current layout, not the layout it was made in: scrolling
  // never fires `selectionchange`, so any scroll inside the timeline and any resize of it re-place
  // the menu. The menu is shown before it is measured so its real size is clamped.
  useLayoutEffect(() => {
    const popover = popoverRef.current;
    const root = scope.current;
    if (!candidate || !popover || !root) return;
    const place = () => {
      popover.hidden = false;
      const spot = quotePopoverPlacement(candidate.range, { frame: root.getBoundingClientRect(), topInset, bottomInset }, {
        width: popover.offsetWidth > 0 ? popover.offsetWidth : QUOTE_POPOVER_ESTIMATED_WIDTH,
        height: popover.offsetHeight > 0 ? popover.offsetHeight : QUOTE_POPOVER_ESTIMATED_HEIGHT,
      });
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
  const tooLong = Array.from(candidate.quote.text).length > 4000;
  return (
    <div
      ref={popoverRef}
      data-testid="quote-selection-popover"
      className="absolute z-40 rounded-md border border-border bg-background px-3 py-2 text-sm shadow-md"
    >
      {tooLong ? <span role="status">Select less text. Quotes can contain up to 4,000 Markdown characters.</span> : <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => { onQuote(candidate.quote); setCandidate(null); }}>Quote selection</button>}
    </div>
  );
}
