"use client";

// meiva:note
// Unified collapsible TurnBlock for secondary agent steps (both live "Working for Xs"
// turns and completed "Worked for Xs" turns): an unboxed header with a live/settled
// duration summary that sticks below HeaderBar while expanded. Collapsed and expanded
// headers share `pt-0.5` so toggling never shifts the title vertically; expanded headers
// stick at `HeaderBar + 8px` (`BAR_STICKY_TOP_CLASS`) with an 8px `::before` ceiling mask
// (`BAR_STICKY_TOP_MASK_CLASS`) inside an isolated stacking context so the above primary
// message's hover chrome (`CARD_FOOTER_CLS`) is never covered. An expanded body always
// flows at its natural height in the timeline - there is no inner scrollport and no height
// cap - so a finished block is as tall as it really was and a running one extends downward
// from a fixed top edge while the reader scrolls the timeline itself.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md

import { Layers } from "lucide-react";
import { useTranslations } from "next-intl";
import { memo, useLayoutEffect, useRef, useState, type ReactNode } from "react";

import { formatWholeSecondsDuration, type SdkCall } from "@/lib/format/item-summary";
import { cn } from "@/lib/format/utils";
import {
  BAR_STICKY_TOP_CLASS,
  BAR_STICKY_TOP_MASK_CLASS,
  FLEX,
  FLEX_1,
  FLEX_COL,
  MIN_H_0,
  MIN_W_0,
  OVERFLOW_HIDDEN,
} from "@/lib/layout/layout";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";

import { CallBadge, DisclosureChevron, DISCLOSURE_TITLE_CLS } from "./view/card-summary/card-summary";
import { useNow } from "./model/reasoning-clock";
import { formatTurnSummary, turnSummaryEqual, type TurnSummary } from "./model/runs";

interface TurnBlockProps {
  id: string;
  toggleKey?: string;
  memberIds: readonly string[];
  memberRanks?: readonly string[];
  memberSources?: readonly string[];
  summary: TurnSummary;
  hasDetails?: boolean;
  hasOwnerNote?: boolean;
  expanded: boolean;
  onToggle: (id: string, currentlyExpanded: boolean, button: HTMLButtonElement) => void;
  turnActive?: boolean;
  ownerTurn?: boolean;
  liveWindow?: boolean;
  children?: ReactNode;
  timelineSource?: "buffer" | "canonical";
  displayRank?: number;
  // Server-provided `active_turn_started_at` (epoch ms), used only when the
  // active work block has no timestamped items yet.
  activeTurnStartedAtMs?: number | null;
}

function sameIds(a: readonly string[], b: readonly string[]): boolean {
  return a === b || (a.length === b.length && a.every((id, index) => id === b[index]));
}

function sameOptionalIds(a?: readonly string[], b?: readonly string[]): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return sameIds(a, b);
}

function turnBlockPropsEqual(prev: TurnBlockProps, next: TurnBlockProps): boolean {
  return (
    prev.id === next.id &&
    prev.toggleKey === next.toggleKey &&
    prev.expanded === next.expanded &&
    prev.hasDetails === next.hasDetails &&
    prev.hasOwnerNote === next.hasOwnerNote &&
    prev.onToggle === next.onToggle &&
    prev.turnActive === next.turnActive &&
    prev.ownerTurn === next.ownerTurn &&
    prev.activeTurnStartedAtMs === next.activeTurnStartedAtMs &&
    prev.liveWindow === next.liveWindow &&
    prev.children === next.children &&
    prev.timelineSource === next.timelineSource &&
    prev.displayRank === next.displayRank &&
    sameIds(prev.memberIds, next.memberIds) &&
    sameOptionalIds(prev.memberRanks, next.memberRanks) &&
    sameOptionalIds(prev.memberSources, next.memberSources) &&
    turnSummaryEqual(prev.summary, next.summary)
  );
}

export const TurnBlock = memo(function TurnBlock({
  id,
  toggleKey,
  memberIds,
  memberRanks,
  memberSources,
  summary,
  hasDetails = true,
  hasOwnerNote = false,
  ownerTurn = false,
  expanded,
  onToggle,
  turnActive,
  liveWindow = false,
  children,
  timelineSource = "canonical",
  displayRank,
  activeTurnStartedAtMs = null,
}: TurnBlockProps) {
  const t = useTranslations("timeline");
  const rootRef = useRef<HTMLDivElement>(null);
  const headerRef = useRef<HTMLDivElement>(null);
  const titleRef = useSyncedShimmer(Boolean(turnActive));
  // meiva:note
  // Pure server-timestamp work duration (spec section 6, definition A):
  // - Working = serverNow - block's first item `started_at` (or `active_turn_started_at`
  //   when the block has no items yet).
  // - Worked = block's last item `ended_at` - first item `started_at`.
  // Missing timestamps never fall back to local mount/user-message clocks.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  const liveStartMs = turnActive ? (summary.startedAtMs ?? activeTurnStartedAtMs) : null;
  const liveNow = useNow(Boolean(turnActive) && liveStartMs !== null);

  const hasOwnerTiming = ownerTurn && summary.startedAtMs !== null && summary.endedAtMs !== null;
  const hasWork = hasOwnerTiming || hasOwnerNote || summary.thinking > 0 || summary.code > 0 || summary.output > 0;
  const elapsedKey = toggleKey ?? id;
  const [liveElapsed, setLiveElapsed] = useState<{ id: string; startMs: number | null; seconds: number } | null>(null);
  const sameElapsedAnchor =
    turnActive &&
    liveElapsed?.id === elapsedKey &&
    (liveStartMs === null || liveElapsed.startMs === null || liveElapsed.startMs === liveStartMs);
  const previousSeconds = sameElapsedAnchor ? liveElapsed.seconds : null;
  const seconds = liveStartMs === null ? previousSeconds
    : Math.max(previousSeconds ?? 0, Math.floor((liveNow - liveStartMs) / 1000));
  const nextStartMs = liveStartMs ?? (sameElapsedAnchor ? liveElapsed.startMs : null);
  if (
    seconds !== previousSeconds ||
    (seconds === null && liveElapsed !== null) ||
    (seconds !== null && (liveElapsed?.id !== elapsedKey || liveElapsed.startMs !== nextStartMs))
  ) {
    setLiveElapsed(seconds === null ? null : { id: elapsedKey, startMs: nextStartMs, seconds });
  }
  const liveDuration = seconds === null ? null
    : formatWholeSecondsDuration(seconds * 1000);
  const settledDurationMs =
    !turnActive &&
    hasWork &&
    summary.startedAtMs !== null &&
    summary.endedAtMs !== null
      ? Math.max(0, summary.endedAtMs - summary.startedAtMs)
      : null;
  const settledDuration =
    settledDurationMs !== null
      ? formatWholeSecondsDuration(settledDurationMs)
      : null;
  const workedLabel = turnActive
    ? liveDuration !== null
      ? t("workingFor", { duration: liveDuration })
      : t("working")
    : hasWork
      ? settledDuration !== null
        ? t("workedFor", { duration: settledDuration })
        : t("worked")
      : t("contextActivity");

  const actionSummary = expanded ? formatTurnSummary(summary, (key, values) =>
    t(key as Parameters<typeof t>[0], values),
  ) : "";

  const hasSdkCalls = summary.sdkCalls.length > 0;

  // meiva:note
  // Keep collapsed turn strips single-line by rendering aggregated SDK call chips
  // only when the TurnBlock is expanded.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
  const sdkChips = expanded && hasSdkCalls ? (
    <span className={cn("flex-wrap items-center gap-x-1.5 gap-y-0.5 pl-5 text-[11px] font-mono opacity-75", FLEX)}>
      {summary.sdkCalls.map((c, i) => (
        <TurnCallChip key={c.method} call={c} showDot={i > 0} />
      ))}
    </span>
  ) : null;

  useLayoutEffect(() => {
    const root = rootRef.current;
    const header = headerRef.current;
    if (!root || !header || !expanded) {
      root?.style.removeProperty("--turn-header-height");
      return;
    }
    const sync = (measuredHeight?: number) => {
      const height = measuredHeight ?? header.getBoundingClientRect().height;
      const next = `${height}px`;
      if (root.style.getPropertyValue("--turn-header-height") !== next) {
        root.style.setProperty("--turn-header-height", next);
      }
    };
    sync();
    if (typeof globalThis.ResizeObserver !== "function") return;
    const observer = new globalThis.ResizeObserver((entries) => {
      const blockSize = entries[0]?.borderBoxSize?.[0]?.blockSize;
      sync(typeof blockSize === "number" && blockSize > 0 ? blockSize : undefined);
    });
    observer.observe(header);
    return () => observer.disconnect();
  }, [expanded, workedLabel, actionSummary, hasSdkCalls]);


  const titleContent = (
    <>
      <Layers className="size-3.5 shrink-0 opacity-70" />
      <span
        ref={titleRef}
        className={cn(
          DISCLOSURE_TITLE_CLS,
          "whitespace-nowrap tabular-nums",
          turnActive && "timeline-title-working",
        )}
      >
        {workedLabel}
      </span>
      {hasDetails ? <DisclosureChevron expanded={expanded} /> : null}
    </>
  );

  return (
    <div
      ref={rootRef}
      data-item-id={id}
      data-timeline-source={timelineSource}
      data-display-rank={displayRank}
      data-turn-id={id}
      data-turn-expanded={expanded}
      data-turn-member-ids={memberIds.join(" ")}
      data-turn-member-ranks={memberRanks?.join(" ")}
      data-turn-member-sources={memberSources?.join(" ")}
      data-live-activity-window={liveWindow ? "true" : undefined}
      aria-live="off"
      className="relative isolate"
    >
      <div
        ref={headerRef}
        className={cn(
          "w-[calc(100%+0.5rem)] -ml-2 px-2 pt-0.5 items-start bg-background text-left text-muted-foreground select-none",
          expanded ? "gap-1" : "gap-0.5",
          FLEX,
          FLEX_COL,
          expanded
            ? cn("sticky z-20 pb-2.5 rounded-none", BAR_STICKY_TOP_CLASS, BAR_STICKY_TOP_MASK_CLASS)
            : "pb-0.5 rounded-md",
        )}
        role={!hasDetails && liveWindow ? "status" : undefined}
        data-testid={!hasDetails ? (liveWindow ? "pending-live-activity-window" : "worked-activity-window") : undefined}
        data-turn-header
        data-expanded={expanded}
      >
        {hasDetails ? (
          <button
            type="button"
            onClick={(event) => onToggle(toggleKey ?? id, expanded, event.currentTarget)}
            aria-expanded={expanded}
            data-testid="turn-toggle"
            data-expanded={expanded}
            className={cn(
              "group/disclosure w-fit max-w-full cursor-pointer items-center gap-1.5 text-[13px] leading-snug text-left",
              FLEX,
              MIN_W_0,
            )}
          >
            {titleContent}
          </button>
        ) : (
          <span className={cn("w-fit max-w-full items-center gap-1.5 text-[13px] leading-snug", FLEX, MIN_W_0)}>
            {titleContent}
          </span>
        )}
        {actionSummary && (
          <span className="pl-5 text-xs leading-snug">{actionSummary}</span>
        )}
        {sdkChips}
      </div>
      {hasDetails ? <div
        className={cn(
          "grid",
          expanded ? "grid-rows-[1fr]" : "grid-rows-[0fr]",
        )}
      >
        <div className={cn(expanded ? "overflow-x-clip" : OVERFLOW_HIDDEN, MIN_H_0, MIN_W_0)}>
          {expanded ? (
            <div className="mt-1 ml-1.5 pl-2 pr-2 space-y-1">
              {children}
            </div>
          ) : null}
        </div>
      </div> : null}
    </div>
  );
}, turnBlockPropsEqual);

// meiva:note
// Immediate inline activity row rendered right after human message submission
// before the first reasoning or tool item arrives, matching TurnBlock's header geometry.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
// meiva:link ui/web/src/docs/frontend-components/timeline-view/loading-ring.md
export const PendingLiveActivityWindow = memo(function PendingLiveActivityWindow({
  startedAtMs = null,
}: {
  startedAtMs?: number | null;
}) {
  const t = useTranslations("timeline");
  const titleRef = useSyncedShimmer(true);
  const liveNow = useNow(startedAtMs !== null);
  const label =
    startedAtMs !== null
      ? t("workingFor", {
          duration: formatWholeSecondsDuration(Math.max(liveNow - startedAtMs, 0)),
        })
      : t("working");
  return (
    <div
      data-live-activity-window="true"
      data-testid="pending-live-activity-window"
      role="status"
      className="relative"
    >
      <div
        className={cn(
          "w-[calc(100%+0.5rem)] -ml-2 px-2 py-0.5 items-start gap-1.5 rounded-md text-left select-none text-muted-foreground",
          FLEX,
        )}
      >
        <span className={cn("items-center gap-1.5 text-[13px] leading-snug", FLEX, FLEX_1, MIN_W_0)}>
          <Layers className="size-3.5 shrink-0 opacity-70" />
          <span ref={titleRef} className="truncate whitespace-nowrap tabular-nums timeline-title-working">
            {label}
          </span>
        </span>
      </div>
    </div>
  );
});

function TurnCallChip({ call, showDot }: { call: SdkCall; showDot: boolean }) {
  return (
    <span>
      {showDot ? <span className="opacity-50">{"· "}</span> : null}
      <CallBadge call={call} />
    </span>
  );
}
