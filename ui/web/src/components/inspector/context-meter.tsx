"use client";

import { formatTokens } from "@/lib/format/format-number";
import { cn } from "@/lib/format/utils";
import { OVERFLOW_HIDDEN } from "@/lib/layout/layout";

export interface ContextMeterProps {
  /** Current context-window occupancy (the latest reported input tokens). */
  contextTokens: number;
  /** Model context window ceiling; 0 = unknown (gauge hidden). */
  maxContextTokens: number;
  softCompactTokens?: number;
  hardCompactTokens?: number;
  showText?: boolean;
  textClassName?: string;
  className?: string;
}

// meiva:note
// The inspector's context readout for every harness: the used/window gauge and
// numeric summary carried by the live agent snapshot.
// meiva:link ui/web/src/docs/frontend-components/inspector/section-details/section-details.md
export function ContextMeter({
  contextTokens,
  maxContextTokens,
  softCompactTokens = 0,
  hardCompactTokens = 0,
  showText = true,
  textClassName,
  className,
}: ContextMeterProps) {
  const hasWindow = maxContextTokens > 0;
  const hasThresholds = hasWindow && hardCompactTokens > 0;
  const pct = (v: number) => Math.min(100, Math.max(0, (v / maxContextTokens) * 100));
  const fillPct = hasWindow ? pct(contextTokens) : 0;
  const overHard = hasThresholds && contextTokens > hardCompactTokens;
  const overSoft = hasThresholds && contextTokens > softCompactTokens;
  const fillColor = overHard || overSoft ? "bg-destructive" : "bg-foreground";
  const label = hasThresholds
    ? `Context: ${formatTokens(contextTokens)} / ${formatTokens(maxContextTokens)} tokens; wind-down at ${formatTokens(softCompactTokens)}, auto-compact at ${formatTokens(hardCompactTokens)}`
    : hasWindow
      ? `Context: ${formatTokens(contextTokens)} / ${formatTokens(maxContextTokens)} tokens`
      : `Context: ${formatTokens(contextTokens)} tokens`;

  return (
    <span
      data-testid="context-meter"
      className={cn("inline-flex items-center gap-1.5", className)}
    >
      {hasWindow ? (
        <span
          role="img"
          aria-label={label}
          className={cn(
            "relative inline-block h-1.5 w-32 shrink-0 rounded-full bg-muted",
            OVERFLOW_HIDDEN
          )}
        >
          <span
            data-testid="context-meter-fill"
            className={cn("absolute inset-y-0 left-0 rounded-full", fillColor)}
            style={{ width: `${fillPct}%` }}
          />
          {hasThresholds ? (
            <>
              <span
                data-testid="context-meter-soft-mark"
                className="absolute inset-y-0 w-px bg-muted-foreground/80"
                style={{ left: `${pct(softCompactTokens)}%` }}
              />
              <span
                data-testid="context-meter-hard-mark"
                className="absolute inset-y-0 w-px bg-destructive/80"
                style={{ left: `${pct(hardCompactTokens)}%` }}
              />
            </>
          ) : null}
        </span>
      ) : null}
      {showText ? (
        <span className={cn("truncate tabular-nums", textClassName)}>
          Context: {formatTokens(contextTokens)}
          {hasWindow ? `/${formatTokens(maxContextTokens)}` : ""}
          {hasThresholds
            ? ` · soft ${formatTokens(softCompactTokens)} · hard ${formatTokens(hardCompactTokens)}`
            : " tokens"}
        </span>
      ) : null}
    </span>
  );
}
