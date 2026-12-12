"use client";

import { FileQuestion } from "lucide-react";
import { useTranslations } from "next-intl";

import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { TimelineBodyUnavailableReason } from "@/lib/timeline/node-timeline-status";

const KNOWN_REASONS = {
  owner_unreachable: true,
  read_timeout: true,
  read_failed: true,
  record_pending: true,
} satisfies Record<TimelineBodyUnavailableReason, true>;

export function TimelineBodyUnavailable({ reason }: { reason: TimelineBodyUnavailableReason }) {
  const t = useTranslations("timeline.bodyUnavailable");
  const known = Object.hasOwn(KNOWN_REASONS, reason);
  if (!known) console.warn("[timeline] Unknown body availability reason", reason);

  return (
    <div data-quote-exclude className={cn(FLEX, "gap-2.5 rounded-md border border-border bg-muted/30 px-3 py-2.5 text-sm")}>
      <FileQuestion aria-hidden className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
      <div>
        <p className="font-medium text-foreground">{t("title")}</p>
        <p className="mt-0.5 leading-5 text-muted-foreground">{t(known ? reason : "unknown")}</p>
      </div>
    </div>
  );
}
