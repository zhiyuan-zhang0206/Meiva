"use client";

import { useTranslations } from "next-intl";
import { useLayoutEffect, useRef } from "react";

import type { OperatorImages } from "@/components/content/chat-markdown/markdown-renderer";
import { ChatMarkdown } from "@/components/content/markdown";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { LiveWorkspaceDocument, ToUserDocument } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { BAR_DIVIDER_CLASS, FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";


type RefusalText = "unavailable" | "tooLarge" | "missing" | "unreadable" | "frozenContextUnavailable" | "frozenContextChanged";

function fixedDocumentLink(href: string): string {
  return /^(https?:|mailto:|#)/i.test(href) ? href : "about:blank";
}

// meiva:note
// The panel's words follow the response's own fields, never the status and never the
// error's class: a refusal is permanent for this document version, so only an answer
// the server called retryable may ask for a retry, and a read that never got an answer
// at all is the one other case where retrying is honest advice.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
function refusalOf(error: unknown, archived: boolean): { text: RefusalText; raw: boolean } {
  if (typeof error !== "object" || error === null || !("status" in error) || typeof error.status !== "number") {
    return { text: "unavailable", raw: false };
  }
  const code = "code" in error && typeof error.code === "string" ? error.code : null;
  if (archived && error.status === 409) return { text: "frozenContextChanged", raw: false };
  if (code === "frozen_context_unavailable") return { text: "frozenContextUnavailable", raw: false };
  if (code === "to_user_document_too_large") return { text: "tooLarge", raw: true };
  if (code === "to_user_reference_gone") return { text: "missing", raw: false };
  if (code === "to_user_document_unreadable") return { text: "unreadable", raw: true };
  return "retryable" in error && error.retryable === true
    ? { text: "unavailable", raw: false }
    : { text: "unreadable", raw: true };
}

// meiva:note
// The conversation's to-user document: the panel's first tab, and only its reading area. The panel
// bar above it owns the tabs and controls, and the path bar its name and update time. A link to
// another file of the workspace opens that file as a tab (Markdown included), so every file is a
// browser history entry and the document itself is the one place Home leads to.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function ToUserDocumentView({ agentId, document, failure, pending, bodyHidden = false, onViewportMount, operator, onOpenFile }: {
  agentId: number | null;
  operator?: OperatorImages;
  onOpenFile?: (path: string, lineRange?: string) => void;
  document: ToUserDocument | LiveWorkspaceDocument | undefined;
  failure: unknown;
  pending: boolean;
  bodyHidden?: boolean;
  onViewportMount?: (viewport: HTMLDivElement) => () => void;
}) {
  const t = useTranslations("toUser");
  const archived = agentId !== null;
  const viewportRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (viewport) return onViewportMount?.(viewport);
  }, [onViewportMount]);
  const refusal = failure != null ? refusalOf(failure, archived) : null;
  const current = refusal?.text === "frozenContextChanged" ? undefined : document;
  const loading = pending;
  const content = current?.content;
  return (
    <section className={cn(FLEX, MIN_H_0, FLEX_COL, bodyHidden ? "shrink-0" : FLEX_1)} aria-label={t("sharedContext")}>
      {!bodyHidden && current && refusal ? (
        <InlineError data-testid="document-stale" className={cn("relative shrink-0 px-5 py-2", BAR_DIVIDER_CLASS)} detail={t(refusal.text)}>
          {t("stale")}
        </InlineError>
      ) : null}
      <ScrollArea data-testid="shared-document" hidden={bodyHidden} viewportRef={viewportRef} className={cn(MIN_H_0, FLEX_1)}>
        {bodyHidden ? null : (
          <>
            {!content ? (
              <DocumentEmpty>
                {loading && !current ? <Spinner className="size-4" label={t("loading")} /> : refusal && !current ? (
                  <div data-testid="document-failure" className="space-y-1">
                    <InlineError>{t(refusal.text)}</InlineError>
                  </div>
                ) : current && "legacy_html" in current && current.legacy_html ? t("legacyHtml") : t("empty")}
              </DocumentEmpty>
            ) : (
              <div data-testid="document-content" className="px-5 py-3.5 text-[13px] leading-[21px] text-foreground/90 dark:text-[#dfdcd6] [&>.chat-md>:first-child]:mt-0">
                <ChatMarkdown content={content} operatorImages={operator} onOpenFile={onOpenFile} resolveUrl={operator ? undefined : fixedDocumentLink} components={operator ? undefined : {
                  ...(archived ? {
                    pre: ({ children }) => <pre className="overflow-x-auto">{children}</pre>,
                    code: ({ children, className }) => <code className={className}>{children}</code>,
                  } : {}),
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
