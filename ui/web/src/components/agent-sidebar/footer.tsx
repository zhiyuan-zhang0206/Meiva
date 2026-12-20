"use client";

import {
  Activity,
  AlertTriangle,
  BarChart3,
  RotateCw,
  Settings,
} from "lucide-react";
import * as Popover from "@radix-ui/react-popover";
import { useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { WindowSelect } from "@/components/agents/window-select";
import { formatTokensCompact } from "@/lib/format/format-number";
import { formatDuration } from "@/lib/format/item-summary";
import { formatAbsolute, formatRelative, formatResetCountdown } from "@/lib/format/time";
import {
  STATS_WINDOW_LABELS,
  STATS_WINDOWS,
  useStatsDashboard,
  useStatsWindow,
  type StatsWindowHours,
} from "@/lib/agents/sidebar-stats";
import type { StatusCard as StatusCardModel } from "@/lib/agents/status-card";
import type { LiveHostUsage } from "@/lib/contracts/types";
import {
  FLEX,
  FLEX_COL,
  ICON_SIZE_CLASS,
  MIN_W_0,
} from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

import { useNow } from "@/lib/format/now/use-now";
import { useStore } from "@/lib/state/store";
import { useWallNow } from "@/lib/transport/transport-context";
import { useTimeFormat } from "@/lib/format/use-time-format";

import { SidebarIconButton } from "./icon-button";
import { SubscriptionBalances } from "./subscription-balances";
import { SETTINGS_TITLE, STATUS_PANEL_UPDATING } from "@/lib/shared-copy";

const ACTIVE_AGENTS_LABEL = "Active Agents";

export const STATUS_POPOVER_CLASS =
  "z-50 w-80 max-w-[calc(var(--visual-viewport-width,100vw)-1.5rem)] overflow-hidden rounded-md border border-border bg-popover text-popover-foreground shadow-md outline-none";

// meiva:note
// Point-in-time cluster state (plugin-declared balances / subscription
// quotas) sits in its own unwindowed section above the `Usage` block, matching the
// Inspector panel's separation between live state and windowed metrics so the window
// selector only governs the time-aggregated grid below.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function StatusCards({
  stats,
  error,
  fetching,
  windowHours,
  onWindowChange,
  onRetry,
}: {
  stats: LiveHostUsage | undefined;
  error: unknown;
  fetching: boolean;
  windowHours: StatsWindowHours;
  onWindowChange: (h: StatsWindowHours) => void;
  onRetry: () => void;
}) {
  const wallNow = useWallNow();
  const now = useNow(1000, wallNow);
  const liveUsage = error ? undefined : stats;
  const errMsg = error ? "Current Agent Host usage is unavailable." : null;
  const failedWithoutData = errMsg !== null && liveUsage === undefined;
  const firstLoad = liveUsage === undefined && error === null && fetching;
  const placeholder = "—";
  const windowMismatch = liveUsage !== undefined && liveUsage.window_hours !== windowHours;
  const windowedPlaceholder = windowMismatch ? "…" : placeholder;
  const tokens = liveUsage?.tokens ?? null;
  const costUsd = liveUsage?.cost_usd ?? null;
  const subscriptionCostUsd = liveUsage?.subscription_cost_usd ?? null;
  const openaiCostUsd = liveUsage?.openai_cost_usd ?? null;
  const anthropicCostUsd = liveUsage?.anthropic_cost_usd ?? null;
  const googleCostUsd = liveUsage?.google_cost_usd ?? null;
  const liveHasMetrics =
    liveUsage !== undefined &&
    (liveUsage.tokens !== null || liveUsage.cost_usd !== null || liveUsage.subscription_cost_usd !== null);
  const coreCards: { label: string; value: string }[] = [
    {
      label: "Tokens",
      value: windowMismatch
        ? windowedPlaceholder
        : tokens
          ? formatTokensCompact(tokens.input + tokens.output)
          : placeholder,
    },
    {
      label: "Cache hit",
      value: windowMismatch
        ? windowedPlaceholder
        : tokens
          ? tokens.cache_hit_pct === null ? "N/A" : `${tokens.cache_hit_pct.toFixed(2)}%`
          : placeholder,
    },
    // meiva:note
    // Two cost cards, one per billing mode, mirroring the inspector's labels. Both are always
    // rendered, `$0.00` included: "no API spend" and "no subscription
    // call" are answers a reader asked for, and hiding a zero half would make the pair look like
    // the one number it replaced. The inspector does the opposite — it hides a zero block.
    // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
    {
      label: "Cost (API)",
      value: windowMismatch
        ? windowedPlaceholder
        : costUsd !== null
          ? `$${costUsd.toFixed(2)}`
          : placeholder,
    },
    {
      label: "Cost (subscription)",
      value: windowMismatch
        ? windowedPlaceholder
        : subscriptionCostUsd !== null
          ? `$${subscriptionCostUsd.toFixed(2)}`
          : placeholder,
    },
  ];
  const providerCards: { label: string; value: string }[] = [
    { label: "OpenAI API", cost: openaiCostUsd },
    { label: "Anthropic API", cost: anthropicCostUsd },
    { label: "Google API", cost: googleCostUsd },
  ].map(({ label, cost }) => ({
    label,
    value: windowMismatch
      ? windowedPlaceholder
      : cost != null
        ? `$${cost.toFixed(2)}`
        : placeholder,
  }));
  // meiva:link meiva_meta_harness/domain/inbox/attention/README.md
  const attention = liveUsage?.attention;
  const attentionCards: { label: string; value: string }[] = [
    {
      label: "Switches",
      value: attention ? String(attention.switches) : placeholder,
    },
    {
      label: "Glances",
      value: attention ? String(attention.glances) : placeholder,
    },
    {
      label: "Mean look",
      value: attention
        ? attention.mean_look_seconds === null ? "—" : formatDuration(attention.mean_look_seconds * 1000)
        : placeholder,
    },
    {
      label: "Quiet-hours looking",
      value: attention
        ? attention.quiet_seconds === null ? "—" : `${Math.round(attention.quiet_seconds / 60)}m`
        : placeholder,
    },
  ].map((card) => ({
    ...card,
    value: windowMismatch ? windowedPlaceholder : card.value,
  }));
  const valueClass = failedWithoutData
    ? "font-mono tabular-nums text-sm text-destructive"
    : "font-mono tabular-nums text-sm";
  const renderUsageCard = (card: { label: string; value: string; testId?: string }) => (
    <div
      key={card.label}
      data-testid={card.testId}
      className={cn("gap-0.5 px-2 py-1.5 rounded bg-sidebar-accent/40", MIN_W_0, FLEX, FLEX_COL)}
    >
      <span className="truncate text-[10px] tracking-wide text-muted-foreground">
        {card.label}
      </span>
      {firstLoad ? (
        <Spinner className="size-3" />
      ) : (
        <span className={cn(valueClass, "truncate")}>{card.value}</span>
      )}
    </div>
  );
  return (
    <div className="text-xs">
      <div className={cn("items-center justify-between border-b border-border px-3 py-1.5", FLEX)}>
        <div className={cn("items-center gap-1.5", FLEX)}>
          <span className="text-[10px] tracking-wide text-muted-foreground">
            {"Status"}
          </span>
          {fetching ? (
            <Spinner className="size-3" label={STATUS_PANEL_UPDATING} />
          ) : null}
          {failedWithoutData ? (
            <button
              type="button"
              onClick={onRetry}
              aria-label={"Retry"}
              title={errMsg}
              className="rounded p-0.5 text-destructive hover:bg-sidebar-accent"
            >
              <RotateCw className="size-3" aria-hidden />
            </button>
          ) : errMsg !== null ? (
            <span role="img" aria-label={errMsg} title={errMsg}>
              <AlertTriangle className="size-3 text-destructive" aria-hidden />
            </span>
          ) : null}
        </div>
      </div>
      <SubscriptionBalances now={now} card={StatusCard} />
      <div className="border-t border-border">
        <div className={cn("items-center justify-between px-3 pt-1.5 pb-1", FLEX)}>
          <div className={cn("items-center gap-1.5 text-[10px] font-medium tracking-wide text-muted-foreground", FLEX)}>
            <Activity className="size-3" aria-hidden />
            <span>{"Usage"}</span>
          </div>
          <WindowSelect
            value={String(windowHours)}
            options={STATS_WINDOWS.map((h) => ({
              value: String(h),
              label: STATS_WINDOW_LABELS[h],
            }))}
            // meiva:note
            // The select offers exactly the known windows, so the pick is looked up in that list: a
            // value the list does not hold changes nothing rather than being asserted into the type.
            // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
            onChange={(v) => {
              const picked = STATS_WINDOWS.find((h) => String(h) === v);
              if (picked !== undefined) onWindowChange(picked);
            }}
            ariaLabel={"Status time window"}
            className="bg-transparent text-[10px] text-muted-foreground hover:text-foreground rounded px-1 py-0.5 cursor-pointer focus:outline-none"
          />
        </div>
        {(
          <div className="px-3 pb-1.5 text-[11px] leading-4 text-muted-foreground">
            {liveUsage
              ? liveHasMetrics
                ? `Cluster usage since ${formatAbsolute(liveUsage.recording_since)}.`
                : `Observed on ${liveUsage.node} since ${formatAbsolute(liveUsage.recording_since)}. Provider tokens and costs are unavailable.`
              : errMsg}
          </div>
        )}
        {liveUsage && liveUsage.unavailable_hosts.length > 0 && (
          <p role="status" className="px-3 pb-1.5 text-[11px] text-muted-foreground">
            {`Partial usage and attention. Unavailable hosts: ${liveUsage.unavailable_hosts.join(", ")}`}
          </p>
        )}
        <div className="grid grid-cols-2 gap-1 px-3 pb-2">
          {coreCards.map(renderUsageCard)}
          {providerCards.map(renderUsageCard)}
          {liveUsage && !windowMismatch
            ? renderUsageCard({
                label: ACTIVE_AGENTS_LABEL,
                value: liveUsage.activity?.agents.toLocaleString() ?? "—",
                testId: "status-host-activity",
              })
            : null}
        </div>
        <div className="px-3 pb-2" data-testid="status-attention">
          <div className="pb-1 text-[10px] tracking-wide text-muted-foreground">
            {"Your attention"}
          </div>
          {!attention
            ? <p className="text-muted-foreground">{"Attention history is unavailable."}</p>
            : <div className="grid grid-cols-2 gap-1">{attentionCards.map(renderUsageCard)}</div>}
        </div>
      </div>
    </div>
  );
}

// meiva:note
// One status row: label + the primary value + optional
// supporting text. Values and details wrap, preserving provider line breaks
// so reset schedules remain readable without a hover. The empty state ("—")
// means the card is declared but no value
// row exists yet (no credential, or no refresh has run); `stale` dims a value
// whose last write is old, so a stopped refresh cannot pass for a fresh one —
// the age itself rides the tooltip.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function StatusCard({ card, now }: { card: StatusCardModel; now: Date }) {
  const { formatAbsolute } = useTimeFormat();
  const age = card.updatedAt !== null ? formatRelative(card.updatedAt, now) : null;
  const title =
    card.value === null
      ? "No data yet"
      : age !== null
        ? `Updated ${age}`
        : undefined;
  return (
    <div
      title={title}
      className={cn(
        "gap-0.5 py-1.5",
        MIN_W_0,
        FLEX,
        FLEX_COL,
        card.stale && "opacity-60",
      )}
    >
      <span className="break-words text-[11px] font-medium leading-4 text-muted-foreground">
        {card.label}
      </span>
      <span
        className={cn(
          "whitespace-pre-line break-words text-[13px] font-medium leading-4 tabular-nums",
          (card.status === "error" || card.status === "warn") ? "text-destructive" : "text-foreground",
        )}
      >
        {card.value ?? "—"}
      </span>
      {card.detail ? (
        <span className="whitespace-pre-line break-words text-[11px] leading-4 text-muted-foreground">
          {card.detail}
        </span>
      ) : null}
      {card.resets.length > 0 ? (
        <div className={cn("flex-wrap items-center gap-x-2 gap-y-0.5", FLEX)}>
          {card.resets.map((reset) => {
            const remainingMs = Date.parse(reset.resets_at) - now.getTime();
            const text = remainingMs <= 0
              ? "awaiting refresh"
              : remainingMs < 60_000
                ? "resets soon"
                : `resets in ${formatResetCountdown(reset.resets_at, now)}`;
            return (
              <span
                key={reset.label}
                title={formatAbsolute(reset.resets_at)}
                className="text-[11px] leading-4 text-muted-foreground"
              >
                {reset.label} · {text}
              </span>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

// meiva:note
// The spot an app's avatar row would occupy: Status (a chart icon that
// opens a small popover panel) on the left, and the Settings modal trigger
// on the right.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function SidebarFooter() {
  const openSettingsModal = useStore((s) => s.openSettingsModal);
  const { windowHours, setWindowHours } = useStatsWindow();
  const [statusOpen, setStatusOpen] = useState(false);
  const { stats, error: statsError, isFetching, refetch } = useStatsDashboard(windowHours, statusOpen);

  return (
    // meiva:note
    // The sidebar's own band, sized for its 28px icon row alone: rule (1) +
    // py-1 (4 + 4) + row (28) = 37px. Its rule and the composer's are
    // independent and never aligned by design, so
    // nothing here is derived from the composer's band — no shared primitive,
    // no minimum row height borrowed from the composer's controls, and no
    // tracking of the composer's measured height.
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/bottom-rules.md
    <div
      data-testid="sidebar-footer"
      className="border-t border-border px-2 py-1"
    >
      <div className={cn("items-center justify-between", FLEX)}>
        <Popover.Root onOpenChange={setStatusOpen}>
          <Popover.Trigger asChild>
            <button
              type="button"
              aria-label={"Status"}
              className="p-1.5 rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground transition-colors"
            >
              <BarChart3 className={ICON_SIZE_CLASS} />
            </button>
          </Popover.Trigger>
          <Popover.Portal>
            <Popover.Content
              sideOffset={6}
              align="start"
              className={STATUS_POPOVER_CLASS}
            >
              <ScrollArea viewportClassName="max-h-[calc(var(--radix-popover-content-available-height)-2px)] overscroll-y-contain">
                <StatusCards
                  stats={stats}
                  error={statsError}
                  fetching={isFetching}
                  windowHours={windowHours}
                  onWindowChange={setWindowHours}
                  onRetry={() => { void refetch(); }}
                />
              </ScrollArea>
            </Popover.Content>
          </Popover.Portal>
        </Popover.Root>

        <div className={cn("items-center gap-0.5", FLEX)}>
          <SidebarIconButton
            label={SETTINGS_TITLE}
            onClick={() => openSettingsModal()}
            testid="sidebar-settings"
          >
            <Settings className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        </div>
      </div>
    </div>
  );
}
