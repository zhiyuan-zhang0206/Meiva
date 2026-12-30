"use client";

import { ArrowUpLeft, ArrowUpRight, ChevronDown } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";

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
  onOpenSource?: (excerpt: HTMLElement) => void;
  expandable?: boolean;
  /** A control at the block's right edge. */
  action?: ReactNode;
}) {
  const browser = useBrowser();
  const viewport = useRef<HTMLDivElement>(null);
  const excerptId = useId();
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
  const file = isHostFileQuote(quote);
  const source = file
    ? `Quoted · ${quote.path}${quote.line_range ? `#${quote.line_range}` : ""}`
    : `Quoted · ${quote.author}`;
  const JumpIcon = file ? ArrowUpRight : ArrowUpLeft;
  const jumpLabel = `${source} · ${file ? "Open file" : "Jump to message"}`;
  return (
    <div
      data-quote-exclude
      data-testid={testId}
      className={cn(
        "quote-card relative isolate items-start gap-2 rounded-lg border px-3 py-2 text-[13px] leading-5",
        FLEX, MIN_W_0, onOpenSource && "quote-card-jump",
      )}
    >
      <div className={cn(FLEX_1, MIN_W_0)}>
        {onOpenSource ? (
          <button
            type="button"
            aria-label={jumpLabel}
            title={jumpLabel}
            className={cn(
              "quote-card-source w-full cursor-pointer items-center gap-1.5 rounded-sm text-left text-xs leading-5 focus-visible:outline-none",
              FLEX, file && "flex-row-reverse justify-between",
            )}
            onClick={() => { if (viewport.current) onOpenSource(viewport.current); }}
          >
            <JumpIcon aria-hidden="true" className="quote-card-jump-icon size-3.5 shrink-0" />
            <span className="truncate font-medium text-neutral-900 dark:text-neutral-100">{source}</span>
          </button>
        ) : (
          <div className="truncate text-xs font-medium leading-5 text-neutral-900 dark:text-neutral-100" title={source}>{source}</div>
        )}
        <div
          id={excerptId}
          ref={viewport}
          data-testid={`${testId}-content`}
          className={cn("quote-markdown", !expanded && ["max-h-15", OVERFLOW_HIDDEN],
            !expanded && overflow && "mask-[linear-gradient(black_60%,transparent)]")}
        >
          <ChatMarkdown content={quote.text} />
        </div>
        {expandable && (overflow || expanded) && (
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls={excerptId}
            className="relative z-10 mt-0.5 inline-flex cursor-pointer items-center gap-1 rounded-sm text-xs font-medium leading-5 hover:text-neutral-950 dark:hover:text-white focus-visible:outline-2 focus-visible:outline-ring"
            onClick={() => setExpanded((value) => !value)}
          >
            <ChevronDown aria-hidden="true" className={cn("size-3", expanded && "rotate-180")} />
            {expanded ? "Collapse quote" : "Show full quote"}
          </button>
        )}
      </div>
      {action && <div className="relative z-10 shrink-0">{action}</div>}
    </div>
  );
}
