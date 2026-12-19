"use client";

import {
  formatAbsolute,
  formatMessageTime,
  type ClockFormat,
} from "@/lib/format/time";
import { useNow } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { useWallNow } from "@/lib/transport/transport-context";

// meiva:note
// formatItemTime renders the exact absolute form carried by a message card stamp's title: `YYYY-MM-DD Weekday HH:MM:SS`, and `2:53:29 AM` on the 12-hour clock. The weekday is always shown, and the viewer's local timezone (Intl default) renders without a timezone suffix.
// meiva:link ui/web/src/lib/format/docs/time.md

export interface FormatItemTimeOptions {
  clockFormat?: ClockFormat;
}

export function formatItemTime(iso: string, opts: FormatItemTimeOptions = {}): string {
  return formatAbsolute(iso, { clockFormat: opts.clockFormat });
}

// meiva:note
// The stamp is a `<time>` in a message card's hover footer (every kind whose config stamps one): `Just now`, `3 minutes ago`, then the viewer-local calendar form `14:05`, `Yesterday 14:05`, `Mon, Dec 15 14:05`, or `Mon, Dec 15, 2025 14:05` when the year differs. The visible text trades precision for readability, so the exact absolute time is one hover away in `title`; relative labels and the midnight rollover update from the one shared page clock without a timer per card.
// meiva:link ui/web/src/lib/format/docs/time.md
export function ItemTimestamp({ iso }: { iso: string }) {
  const { clockFormat } = useTimeFormat();
  const now = useNow(1_000, useWallNow());
  const absolute = formatItemTime(iso, { clockFormat });
  if (!absolute) return null;
  const time = formatMessageTime(iso, now, { clockFormat });
  return (
    <time
      dateTime={iso}
      title={absolute}
      className="text-[9px] leading-none text-muted-foreground/80 font-mono tabular-nums"
    >
      {time}
    </time>
  );
}
