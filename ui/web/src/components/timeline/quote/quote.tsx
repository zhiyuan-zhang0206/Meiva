"use client";

import { createContext, useCallback, useContext, type RefObject } from "react";
import { QuoteBlock } from "@/components/content/quote-block";
import {
  QUOTE_POPOVER_ESTIMATED_HEIGHT,
  QUOTE_POPOVER_ESTIMATED_WIDTH,
  quotePopoverPlacement,
  RangeQuotePopover,
  type MeasurableRange,
  type QuoteViewport,
} from "@/components/quote/quote-popover";
import { parentElement, quoteExcluded, selectionMarkdown } from "@/components/quote/selection-markdown";
import { quoteExcerptText } from "./quote-range";
import { inboundChatAuthor, messageCardConfig } from "../card";
import { isFromUser } from "../model/runs";
import { useSenderRoster } from "../sender-roster";
import type { SenderRoster } from "@/lib/format/inbound-source";
import { isHostFileQuote, type BackendTimelineItem, type ChatQuote, type ConversationAddress, type HostFileQuote } from "@/lib/contracts/types";

export {
  QUOTE_POPOVER_ESTIMATED_HEIGHT,
  QUOTE_POPOVER_ESTIMATED_WIDTH,
  quotePopoverPlacement,
  type MeasurableRange,
  type QuoteViewport,
};

type MessageQuote = Exclude<ChatQuote, HostFileQuote>;
export const QuoteNavigation = createContext<{
  openMessage: (quote: MessageQuote, excerpt: string) => void;
  openFile?: (quote: HostFileQuote) => void;
} | null>(null);

export function QuoteCard({ quote }: { quote: ChatQuote }) {
  const navigation = useContext(QuoteNavigation);
  const openFile = navigation?.openFile;
  const onOpenSource = isHostFileQuote(quote)
    ? openFile && (() => openFile(quote))
    : quote.source_item_id && navigation
      ? (excerpt: HTMLElement) => navigation.openMessage(quote, quoteExcerptText(excerpt))
      : undefined;
  return (
    <div className="mb-2">
      <QuoteBlock quote={quote} testId="quote-card" expandable onOpenSource={onOpenSource ?? undefined} />
    </div>
  );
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
  if (!item || item.runtimeQuoteMode === "unavailable") return null;
  const snapshot = typeof agentId === "string" && item.runtimeQuoteMode === "snapshot";
  if (item.partial && !snapshot) return null;
  if (!["user_message", "assistant_message", "tool_call", "reasoning", "tool_call_output", "system_note"].includes(item.kind)) return null;
  const text = selectionMarkdown(range, body);
  if (!text) return null;
  if (snapshot) {
    return { source_agent_id: agentId, source_role: "assistant", author: "Agent", text };
  }
  // meiva:note
  // The conversation's own agent is named without its alias: a quote can only come from the
  // conversation it is sent in, so the number says nothing.
  const isInbound = isFromUser(item) || (item.kind === "system_note" && item.note_type === "peer_message");
  return {
    ...(typeof agentId === "number" ? { source_agent_id: agentId } : {
      source_agent_id: agentId,
      source_role: isInbound ? "user" as const : "assistant" as const,
    }),
    author: isInbound ? (inboundChatAuthor(item, roster) ?? messageCardConfig(item, roster)?.title ?? item.source ?? "User") : "Agent",
    created_at: item.created_at ?? "", text,
    source_item_id: item.item_id,
    ...(item.runtimeSeq ? { source_seq: item.runtimeSeq } : {}),
    source_inbound_id: item.inbound_id,
  };
}

export function QuoteSelection({ scope, items, agentId, onQuote, topInset, bottomInset }: {
  scope: RefObject<HTMLDivElement | null>; items: readonly BackendTimelineItem[];
  agentId: ConversationAddress; onQuote?: (quote: ChatQuote) => void;
  topInset: number; bottomInset: number;
}) {
  const roster = useSenderRoster();
  const resolve = useCallback(
    (range: Range, root: HTMLElement) => quoteFromRange(range, root, items, agentId, roster),
    [items, agentId, roster],
  );
  return (
    <RangeQuotePopover
      scope={scope}
      resolve={resolve}
      onQuote={onQuote}
      topInset={topInset}
      bottomInset={bottomInset}
    />
  );
}
