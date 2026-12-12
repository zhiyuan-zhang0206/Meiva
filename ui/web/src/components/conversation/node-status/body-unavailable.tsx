"use client";

import { useTranslations } from "next-intl";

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
    <p data-quote-exclude className="text-sm leading-5 text-muted-foreground">
      {t("title")}
      {reason === "owner_unreachable" ? null : ` · ${t(known ? reason : "unknown")}`}
    </p>
  );
}
