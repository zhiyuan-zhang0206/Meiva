"use client";

import { useCallback, useContext } from "react";

import {
  formatAbsolute,
  formatMessageTime,
  type ClockFormat,
} from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { useTickerValue } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { useWallNow } from "@/lib/transport/transport-context";

import { ServerClockOffset } from "./model/reasoning-clock";

// meiva:note
// formatItemTime renders the exact absolute form carried by a message card stamp's title and accessible label: `YYYY-MM-DD Weekday HH:MM:SS`, and `2:53:29 AM` on the 12-hour clock. The weekday is always shown, and the viewer's local timezone (Intl default) renders without a timezone suffix.
// meiva:link ui/web/src/lib/format/docs/time.md

export interface FormatItemTimeOptions {
  clockFormat?: ClockFormat;
}

export function formatItemTime(iso: string, opts: FormatItemTimeOptions = {}): string {
  return formatAbsolute(iso, { clockFormat: opts.clockFormat });
}

// meiva:note
// The stamp is a `<time>` in a message card's hover footer (every kind whose config stamps one) and beside an open question's title, where `prefix` words what the instant is in the title and accessible label: `Just now`, `3 minutes ago`, then the viewer-local calendar form `14:05`, `Yesterday 14:05`, `2 days ago, Mon, Dec 15 14:05`, or `1 year ago, Mon, Dec 15, 2025 14:05` when the year differs. The visible text trades precision for readability, so the exact absolute time stays in `title` and in the accessible label (`<visible> (<absolute>)`) for assistive technology. Relative labels and the midnight rollover update from the one shared page ticker over the wall clock shifted by the timeline's `ServerClockOffset`, and the component re-renders only when its visible label changes rather than on every tick. The server render is deterministic: it renders the exact absolute time until hydration, then follows the client clock.
// meiva:link ui/web/src/lib/format/docs/time.md
export function ItemTimestamp({
  iso,
  prefix = "",
  className,
}: {
  iso: string;
  prefix?: string;
  className?: string;
}) {
  const { clockFormat } = useTimeFormat();
  const wallNow = useWallNow();
  const offsetMs = useContext(ServerClockOffset);
  const absolute = formatItemTime(iso, { clockFormat });
  const select = useCallback(
    (nowMs: number) => formatMessageTime(iso, new Date(nowMs + offsetMs), { clockFormat }),
    [iso, offsetMs, clockFormat],
  );
  const selectServerValue = useCallback(() => absolute, [absolute]);
  const time = useTickerValue(
    1_000,
    wallNow,
    select,
    selectServerValue,
  );
  if (!absolute) return null;
  return (
    <time
      dateTime={iso}
      title={`${prefix}${absolute}`}
      aria-label={`${prefix}${time} (${absolute})`}
      className={cn("text-[9px] leading-none text-muted-foreground/80 font-mono tabular-nums", className)}
    >
      {time}
    </time>
  );
}
