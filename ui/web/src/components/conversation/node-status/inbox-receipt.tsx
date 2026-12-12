"use client";

import { Check, CheckCheck, CircleDot, Clock } from "lucide-react";
import { useTranslations } from "next-intl";

import type { MessageReceiptStatus } from "@/lib/timeline/node-timeline-status";
import { cn } from "@/lib/format/utils";

const ICONS = {
  queued: Clock,
  delivered: Check,
  processing: CircleDot,
  done: CheckCheck,
} satisfies Record<MessageReceiptStatus, typeof Check>;

export function InboxReceipt({ status, className }: { status: MessageReceiptStatus; className?: string }) {
  const t = useTranslations("timeline.inboxReceipt");
  const known = Object.hasOwn(ICONS, status);
  if (!known) console.warn("[timeline] Unknown message receipt status", status);
  const Icon = known ? ICONS[status] : null;

  return (
    <span
      role="status"
      data-quote-exclude
      className={cn("inline-flex items-center gap-1.5 text-xs leading-4 text-muted-foreground", className)}
    >
      {Icon ? <Icon aria-hidden className="size-3.5 shrink-0" /> : null}
      {t(known ? status : "unknown")}
    </span>
  );
}
