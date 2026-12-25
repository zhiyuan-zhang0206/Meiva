"use client";

import { useCallback, useLayoutEffect, useRef } from "react";

import type { UserImages } from "@/components/content/chat-markdown/markdown-renderer";
import { ChatMarkdown } from "@/components/content/markdown";
import { RangeQuotePopover } from "@/components/quote/quote-popover";
import { parentElement, quoteExcluded, selectionMarkdown } from "@/components/quote/selection-markdown";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { AgentUuid, ChatQuote, LiveWorkspaceDocument } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { BAR_DIVIDER_CLASS, FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { FILES_SHARED_CONTEXT, LOADING, UNREADABLE_FILE } from "@/lib/shared-copy";
import { DOCUMENT_FILENAME } from "./path-bar";


type RefusalText = "unavailable" | "unreadable";

const REFUSAL_TEXT: Record<RefusalText, string> = {
  unavailable: "Document unavailable. Try again later.",
  unreadable: UNREADABLE_FILE,
};

function fixedDocumentLink(href: string): string {
  return /^(https?:|mailto:|#)/i.test(href) ? href : "about:blank";
}

// meiva:note
// The panel's words follow the response's own fields, never the status and never the
// error's class: a refusal is permanent for this document version, so only an answer
// the server called retryable may ask for a retry, and a read that never got an answer
// at all is the one other case where retrying is honest advice.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
function refusalOf(error: unknown): RefusalText {
  if (typeof error !== "object" || error === null || !("status" in error) || typeof error.status !== "number") {
    return "unavailable";
  }
  return "retryable" in error && error.retryable === true ? "unavailable" : "unreadable";
}

// meiva:note
// The conversation's to-user document: the panel's first tab, and only its reading area. The panel
// bar above it owns the tabs and controls, and the path bar its name and update time. A link to
// another file of the workspace opens that file as a tab (Markdown included), so every file is a
// browser history entry and the document itself is the one place Home leads to.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function ToUserDocumentView({ document, failure, pending, bodyHidden = false, onViewportMount, user, onOpenFile, agentId, onQuote }: {
  user?: UserImages;
  onOpenFile?: (path: string, lineRange?: string) => void;
  agentId?: AgentUuid;
  onQuote?: (quote: ChatQuote) => void;
  document: LiveWorkspaceDocument | undefined;
  failure: unknown;
  pending: boolean;
  bodyHidden?: boolean;
  onViewportMount?: (viewport: HTMLDivElement) => () => void;
}) {
  const sectionRef = useRef<HTMLElement>(null);
  const viewportRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (viewport) return onViewportMount?.(viewport);
  }, [onViewportMount]);
  const resolveQuote = useCallback((range: Range, root: HTMLElement): ChatQuote | null => {
    if (!agentId) return null;
    const start = parentElement(range.startContainer);
    const end = parentElement(range.endContainer);
    if (!start || !end) return null;
    const body = start.closest("[data-quote-body]");
    if (!body || !root.contains(body) || body !== end.closest("[data-quote-body]")) return null;
    if (start.closest(quoteExcluded) || end.closest(quoteExcluded)) return null;
    const text = selectionMarkdown(range, body);
    if (!text) return null;
    return { kind: "file", source_agent_id: agentId, path: DOCUMENT_FILENAME, text };
  }, [agentId]);
  const refusal = failure != null ? refusalOf(failure) : null;
  const current = document;
  const content = current?.content;
  return (
    <section ref={sectionRef} className={cn("relative", FLEX, MIN_H_0, FLEX_COL, bodyHidden ? "shrink-0" : FLEX_1)} aria-label={FILES_SHARED_CONTEXT}>
      {!bodyHidden && onQuote && agentId && content ? (
        <RangeQuotePopover scope={sectionRef} resolve={resolveQuote} onQuote={onQuote} />
      ) : null}
      {!bodyHidden && current && refusal ? (
        <InlineError data-testid="document-stale" className={cn("relative shrink-0 px-5 py-2", BAR_DIVIDER_CLASS)} detail={REFUSAL_TEXT[refusal]}>
          Refresh failed. Showing the last loaded version.
        </InlineError>
      ) : null}
      <ScrollArea data-testid="shared-document" hidden={bodyHidden} viewportRef={viewportRef} className={cn(MIN_H_0, FLEX_1)}>
        {bodyHidden ? null : (
          <>
            {!content ? (
              <DocumentEmpty>
                {pending && !current ? <Spinner className="size-4" label={LOADING} /> : refusal && !current ? (
                  <div data-testid="document-failure" className="space-y-1">
                    <InlineError>{REFUSAL_TEXT[refusal]}</InlineError>
                  </div>
                ) : "No content"}
              </DocumentEmpty>
            ) : (
              <div data-testid="document-content" data-quote-body="" className="px-5 py-3.5 text-[13px] leading-[21px] text-foreground/90 dark:text-[#dfdcd6] [&>.chat-md>:first-child]:mt-0">
                <ChatMarkdown content={content} userImages={user} onOpenFile={onOpenFile} resolveUrl={user ? undefined : fixedDocumentLink} components={user ? undefined : {
                  img: ({ alt }) => alt ? <span>{alt}</span> : null,
                  a: ({ href, children }) => !href || href === "about:blank"
                    ? <span>{children}</span>
                    : <a href={href} target={href.startsWith("#") ? undefined : "_blank"} rel={href.startsWith("#") ? undefined : "noopener noreferrer"}>{children}</a>,
                }} />
              </div>
            )}
          </>
        )}
      </ScrollArea>
    </section>
  );
}


function DocumentEmpty({ children }: { children: React.ReactNode }) {
  return (
    <div className={cn("items-center justify-center px-8 py-20 text-center text-[13px] text-muted-foreground", FLEX, FLEX_1)}>
      {children}
    </div>
  );
}
