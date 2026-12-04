"use client";

// The ticking "Compacting" block — the frontend half of the forced/auto
// compact live run pair (wire: an earlier task; this view: an earlier task). Mounted
// once at the live tail of the active thread's timeline; self-gating on the
// store's `liveCompact` entry (fed by compact_started / compact_finished on
// the active thread only). The run's ISO `started_at` drives a per-second
// clock; the terminal role settles the label and the block hands over to the
// summary item that lands in the history (matched by compact_id — the store
// retires the entry), or self-hides after a grace window so a missed terminal
// can never leave it ticking forever.

import { AlertCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { useContext, useEffect, useState } from "react";

import { Spinner } from "@/components/ui/spinner";
import { formatDuration } from "@/lib/format/item-summary";
import { FLEX } from "@/lib/layout/layout";
import { useTimelineStore } from "@/lib/timeline/timeline-store";
import { useWallNow } from "@/lib/transport/transport-context";
import type { LiveCompact } from "@/lib/timeline/timeline-store";
import { cn } from "@/lib/format/utils";
import { ServerClockOffset, useNow } from "./reasoning-clock";

/** Terminal states linger this long when no summary item follows — the
 *  normal handover retires the block well before that. */
const SETTLE_GRACE_MS = 8_000;
/** A failure has no follow-up summary — keep it readable a little longer. */
const FAILURE_GRACE_MS = 30_000;
/** Safety cap: a still-"running" block older than this lost its terminal. */
const MAX_RUNNING_MS = 30 * 60_000;

/** True once `deadline` (epoch ms) has passed; re-renders exactly once, when
 *  it does. A null deadline never expires. */
function useDeadlinePassed(deadline: number | null): boolean {
  const wallNow = useWallNow();
  const offsetMs = useContext(ServerClockOffset);
  const [now, setNow] = useState(() => wallNow() + offsetMs);
  useEffect(() => {
    if (deadline === null) return;
    const current = wallNow() + offsetMs;
    const id = setTimeout(() => setNow(wallNow() + offsetMs), Math.max(0, deadline - current) + 1);
    return () => clearTimeout(id);
  }, [deadline, offsetMs, wallNow]);
  return deadline !== null && now > deadline;
}

export function CompactingBlock({ compact }: { compact?: LiveCompact | null } = {}) {
  const storeLive = useTimelineStore((s) => s.liveCompact);
  const live = compact === undefined ? storeLive : compact;
  if (live === null) return null;
  return <CompactingBlockBody compact={live} />;
}

function CompactingBlockBody({ compact }: { compact: LiveCompact }) {
  const t = useTranslations("timeline");

  const startedMs = compact.startedAt === null ? null : Date.parse(compact.startedAt);
  const finishedMs = compact.finishedAt === null ? null : Date.parse(compact.finishedAt);
  const settled = compact.status !== null;

  // Self-hide: a terminal whose summary handover never came, or a running
  // block whose terminal event was lost. One timer fires at that deadline —
  // a settled block shows a frozen duration and needs no tick to expire.
  const deadline = settled
    ? finishedMs === null
      ? null
      : finishedMs + (compact.status === "failure" ? FAILURE_GRACE_MS : SETTLE_GRACE_MS)
    : startedMs === null
      ? null
      : startedMs + MAX_RUNNING_MS;
  const expired = useDeadlinePassed(deadline);
  // The shared 100ms live-clock tick drives the running elapsed only; it stops
  // once the block settles or hides.
  const now = useNow(!settled && !expired);
  if (expired) return null;

  const label =
    compact.status === null
      ? t("compacting")
      : compact.status === "success"
        ? t("compacted")
        : compact.status === "failure"
          ? t("compactFailed")
          : t("compactSuperseded");
  const elapsedMs = startedMs === null ? null : (finishedMs ?? now) - startedMs;

  const isFailure = compact.status === "failure";

  return (
    <div
      data-testid="compacting-block"
      data-status={compact.status ?? "running"}
      className={cn(
        FLEX,
        "items-center gap-2 rounded-lg border px-3 py-2 text-xs",
        isFailure
          ? "border-destructive/35 bg-destructive/10 text-destructive"
          : "border-border/60 bg-muted/35 text-muted-foreground",
      )}
    >
      {isFailure ? (
        <AlertCircle aria-hidden className="size-3.5 shrink-0 text-destructive" />
      ) : settled ? null : (
        <Spinner className="size-3.5" />
      )}
      <span className={cn("font-medium", isFailure ? "text-destructive" : "text-foreground")}>
        {label}
      </span>
      {elapsedMs === null ? null : (
        <span
          className={cn("tabular-nums", isFailure ? "text-destructive/80" : "text-muted-foreground")}
          data-testid="compacting-elapsed"
        >
          {formatDuration(Math.max(0, elapsedMs))}
        </span>
      )}
    </div>
  );
}
