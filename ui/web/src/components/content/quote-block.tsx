"use client";

import { useLayoutEffect, useRef, useState, type ReactNode } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import { isHostFileQuote, type ChatQuote } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";

import { ChatMarkdown } from "./markdown";

// meiva:note
// A quoted message, drawn the same way while it is written, while it is pending and once it is
// sent: whose words they are, then at most three lines of them, faded only when more follow.
// meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
export function QuoteBlock({ quote, testId, onOpenSource, expandable = false, action }: {
  quote: ChatQuote;
  testId: string;
  onOpenSource?: () => void;
  expandable?: boolean;
  /** A control at the block's right edge. */
  action?: ReactNode;
}) {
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
  const source = isHostFileQuote(quote)
    ? `Quoted · ${quote.path}${quote.line_range ? `#${quote.line_range}` : ""}`
    : `Quoted · ${quote.author}`;
  return (
    <div
      data-quote-exclude
      data-testid={testId}
      className={cn("items-start gap-2 border-l-2 border-muted-foreground/40 pl-2.5 text-[13px] leading-5 text-muted-foreground", FLEX, MIN_W_0)}
    >
      <div className={cn(FLEX_1, MIN_W_0)}>
        {onOpenSource ? (
          <button type="button" className="block max-w-full truncate text-left text-xs leading-5 underline-offset-2 hover:underline" onClick={onOpenSource}>{source}</button>
        ) : (
          <div className="truncate text-xs leading-5">{source}</div>
        )}
        <div
          ref={viewport}
          data-testid={`${testId}-content`}
          className={cn("quote-markdown", !expanded && ["max-h-15", OVERFLOW_HIDDEN],
            !expanded && overflow && "mask-[linear-gradient(black_60%,transparent)]")}
        >
          <ChatMarkdown content={quote.text} />
        </div>
        {expandable && (overflow || expanded) && (
          <button type="button" aria-expanded={expanded} className="text-xs leading-5 underline-offset-2 hover:underline"
            onClick={() => setExpanded((value) => !value)}>
            {expanded ? "Collapse quote" : "Show full quote"}
          </button>
        )}
      </div>
      {action}
    </div>
  );
}
