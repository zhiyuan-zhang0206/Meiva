"use client";

import { Clock, FileText } from "lucide-react";
import type { ReactNode } from "react";
import { useTranslations } from "next-intl";

import { QuotePreview } from "./quote-preview";
import { ScrollArea } from "@/components/ui/scroll-area";
import { assetUrl } from "@/lib/transport/api";
import { FLEX, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import type { ChatQuote, DeliveredUploadStatus, PendingChatMessage } from "@/lib/contracts/types";
import { useOwnerFileUrl } from "@/lib/context/owner-file-url";
import { cn, formatFileSize, isRasterImageType } from "@/lib/format/utils";

interface AttachmentReader {
  agent: string;
  generation: number;
  readAttachment?: (id: string, signal: AbortSignal) => Promise<Blob>;
}

function PendingOwnerImage({ owner, id, alt }: { owner: AttachmentReader; id: string; alt: string }) {
  const read = owner.readAttachment;
  const { url } = useOwnerFileUrl(`${owner.agent}:${owner.generation}`, id,
    read ? (signal) => read(id, signal) : undefined);
  if (url === null) return null;
  return <picture><img src={url} alt={alt} className="h-10 w-10 rounded border border-border object-cover" /></picture>;
}

export function userPending(items: readonly PendingChatMessage[]): PendingChatMessage[] {
  return items.filter((it) => it.sender === "user" || Boolean(it.files?.length));
}

function PendingQuoteLine({ quote }: { quote: ChatQuote }) {
  const t = useTranslations("pendingStrip");
  return (
    <div data-testid="pending-quote" data-quote-exclude className="text-[11px] text-muted-foreground">
      <div className="truncate">{t("quoteSource", { author: quote.author })}</div>
      <div className="text-foreground/60"><QuotePreview text={quote.text} /></div>
    </div>
  );
}

// meiva:note
// Every queued message carries the same left rule; a quoted one stacks its bounded quote preview
// above the text and attachments, an unquoted one stays a compact single line.
function PendingRow({
  quote,
  testId,
  children,
}: {
  quote: ChatQuote | null | undefined;
  testId?: string;
  children: ReactNode;
}) {
  const rule = "ml-4 border-l-2 border-border pl-2";
  if (!quote) {
    return (
      <li data-testid={testId} className={cn("items-center gap-1.5", rule, FLEX, MIN_W_0)}>
        {children}
      </li>
    );
  }
  return (
    <li data-testid={testId} className={cn("gap-0.5", rule, FLEX, FLEX_COL, MIN_W_0)}>
      <PendingQuoteLine quote={quote} />
      <div className={cn("items-center gap-1.5", FLEX, MIN_W_0)}>{children}</div>
    </li>
  );
}

export function PendingStrip({
  items,
  sendingChat = null,
  deliveringBatch = null,
  maxWidthCss,
  owner,
}: {
  items: readonly PendingChatMessage[];
  owner?: AttachmentReader;
  sendingChat?: { content: string; quote?: ChatQuote } | null;
  deliveringBatch?: DeliveredUploadStatus | null;
  maxWidthCss?: string;
}) {
  const t = useTranslations("pendingStrip");
  const queued = userPending(items);
  const showDelivering = deliveringBatch?.state === "pending";
  const ownerPrefix = owner && `owner-attachment:${owner.agent}:${owner.generation}:`;
  const totalCount = queued.length + (showDelivering ? 1 : 0);
  if (totalCount === 0 && sendingChat === null) return null;
  // meiva:note
  // The strip floats in the blank space between the last row and the composer (the timeline's
  // footer), on an opaque surface so rows scrolled beneath it stay hidden. One queued message fits
  // that space; each further one extends it by its own height.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  return (
    <div
      data-testid="pending-strip"
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
      className="pointer-events-auto mx-auto w-full bg-background px-4 text-xs text-muted-foreground"
    >
      <div className="border-t border-border py-1">
        <div className={cn("items-center gap-1.5 font-medium", FLEX)}>
          <Clock className="size-3 shrink-0" />
          {totalCount > 0 ? t("pending", { count: totalCount }) : <span role="status">{t("sending")}</span>}
        </div>
        <ScrollArea className="mt-0.5" viewportClassName="max-h-36">
        <ul className="space-y-1.5">
          {showDelivering ? (
            <PendingRow testId="pending-delivering-batch" quote={deliveringBatch.quote}>
              <span className="truncate">
                {deliveringBatch.message_text ||
                  t("delivering", { count: deliveringBatch.files.length })}
              </span>
              <span className={cn("shrink-0 gap-1", FLEX)}>
                {deliveringBatch.files.map((f) => (
                  <span
                    key={f.staged_id}
                    className={cn(
                      "items-center gap-1 rounded border border-border bg-muted/40 px-1.5 py-0.5 font-mono text-[11px]",
                      FLEX,
                    )}
                  >
                    <FileText className="size-3 shrink-0" />
                    <span className="max-w-28 truncate">{f.name}</span>
                  </span>
                ))}
              </span>
            </PendingRow>
          ) : null}
          {queued.map((it, index) => {
            const prevHasFiles = index > 0 && Boolean(queued[index - 1]?.files?.length);
            const ownerImages = ownerPrefix ? (it.files ?? []).filter((file) =>
              file.url.startsWith(ownerPrefix) && isRasterImageType(file.content_type) &&
              file.size <= 8 * 1024 * 1024,
            ) : [];
            const hideText =
              ((Boolean(it.images?.length) || ownerImages.length > 0) && it.content === "[image]") ||
              ((Boolean(it.files?.length) || prevHasFiles) && it.content === "[files]") ||
              (it.source === "system:upload" && Boolean(it.files?.length));
            return (
              <PendingRow key={it.id} quote={it.quote}>
                {hideText ? null : <span className="truncate">{it.content}</span>}
                {it.files?.length ? (
                  <span className={cn("flex-wrap gap-1", FLEX, MIN_W_0)}>
                    {it.files.map((f, idx) => (
                      <span
                        key={`${idx}:${f.url}`}
                        data-testid="pending-file-chip"
                        className={cn(
                          "items-center gap-1 rounded border border-border bg-muted/40 px-1.5 py-0.5 font-mono text-[11px]",
                          FLEX,
                        )}
                      >
                        <FileText className="size-3 shrink-0" />
                        <span className="max-w-32 truncate">{f.name}</span>
                        <span className="text-[10px] text-muted-foreground">
                          {formatFileSize(f.size)}
                        </span>
                      </span>
                    ))}
                  </span>
                ) : null}
                {owner && ownerPrefix && ownerImages.length > 0 ? (
                  <span className={cn("shrink-0 gap-1", FLEX)}>
                    {ownerImages.map((file) => (
                      <PendingOwnerImage key={file.url} owner={owner} id={file.url.slice(ownerPrefix.length)} alt={t("imageAlt")} />
                    ))}
                  </span>
                ) : null}
                {it.images?.length ? (
                  <span className={cn("shrink-0 gap-1", FLEX)}>
                    {it.images.map((src, idx) => (
                      <picture key={`${idx}:${src}`}>
                        <img
                          src={assetUrl(src)}
                          alt={t("imageAlt")}
                          crossOrigin="use-credentials"
                          loading="lazy"
                          className="h-10 w-10 rounded border border-border object-cover"
                        />
                      </picture>
                    ))}
                  </span>
                ) : null}
              </PendingRow>
            );
          })}
          {sendingChat !== null ? (
            <PendingRow testId="pending-sending-chat" quote={sendingChat.quote}>
              {totalCount > 0 ? <span role="status" className="shrink-0">{t("sending")}</span> : null}
              <span className="truncate">{sendingChat.content}</span>
            </PendingRow>
          ) : null}
        </ul>
        </ScrollArea>
      </div>
    </div>
  );
}
