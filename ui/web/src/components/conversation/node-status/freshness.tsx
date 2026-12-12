"use client";

import { useTranslations } from "next-intl";

import { useNow } from "@/lib/format/now/use-now";
import { formatAbsolute, formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { TimelineFreshness } from "@/lib/timeline/node-timeline-status";
import { useWallNow } from "@/lib/transport/transport-context";

const INDEX_STATES = {
  current: true,
  behind: true,
  owner_unreachable: true,
  unknown: true,
} satisfies Record<TimelineFreshness["index"]["status"], true>;

const EXECUTION_LABELS = {
  running: { live: "running", last_known: "lastRunning" },
  idle: { live: "idle", last_known: "lastIdle" },
} as const satisfies Record<
  NonNullable<TimelineFreshness["execution"]>["status"],
  Record<NonNullable<TimelineFreshness["execution"]>["evidence"], string>
>;

function executionLabel(execution: TimelineFreshness["execution"]) {
  if (execution === null) return "executionUnknown";
  const { status, evidence } = execution;
  if (Object.hasOwn(EXECUTION_LABELS, status) && Object.hasOwn(EXECUTION_LABELS[status], evidence)) {
    return EXECUTION_LABELS[status][evidence];
  }
  console.warn("[timeline] Unknown execution observation", execution);
  return "executionUnknown";
}

export function TimelineFreshnessStatus({ freshness }: { freshness: TimelineFreshness }) {
  const t = useTranslations("timeline.freshness");
  const now = useNow(15_000, useWallNow());
  const { execution, index, providerActivityAt } = freshness;
  const indexStatus = Object.hasOwn(INDEX_STATES, index.status) ? index.status : "unknown";
  if (indexStatus !== index.status) console.warn("[timeline] Unknown index freshness", index.status);

  return (
    <div className="space-y-0.5 text-xs leading-5">
      <div role="status" className={cn(FLEX, "flex-wrap items-baseline gap-x-2")}>
        <span className="font-medium text-foreground" title={execution ? formatAbsolute(execution.observedAt) : undefined}>
          {t(executionLabel(execution))}
        </span>
        <span aria-hidden className="text-muted-foreground">·</span>
        <span className="text-muted-foreground">{t(indexStatus)}</span>
      </div>
      <div className={cn(FLEX, "flex-wrap gap-x-3 text-muted-foreground")}>
        {index.watermark ? (
          <time dateTime={index.watermark.sourceAt} title={formatAbsolute(index.watermark.sourceAt)}>
            {t("indexedThrough", { age: formatRelative(index.watermark.sourceAt, now) })}
          </time>
        ) : (
          <span>{t("noWatermark")}</span>
        )}
        {providerActivityAt ? (
          <time dateTime={providerActivityAt} title={formatAbsolute(providerActivityAt)}>
            {t("providerActivity", { age: formatRelative(providerActivityAt, now) })}
          </time>
        ) : null}
      </div>
    </div>
  );
}
