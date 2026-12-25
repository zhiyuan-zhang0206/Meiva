"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RotateCw } from "lucide-react";
import { useEffect, useRef } from "react";

import { Spinner } from "@/components/ui/spinner";
import { SUBSCRIPTION_ACCOUNT_KEY_PREFIXES } from "@/lib/contracts/constants-generated";
import type { SubscriptionBalance, SubscriptionWindow } from "@/lib/contracts/types";
import { formatRelative, formatResetCountdown } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { FLEX, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import { usePageVisible } from "@/lib/transport/page-visible";
import { useApi, usePage } from "@/lib/transport/transport-context";
import { cn } from "@/lib/format/utils";
import { STATUS_PANEL_UPDATING } from "@/lib/shared-copy";

const QUERY_KEY = ["node", "status", "subscription-balances"] as const;
const MINUTE_MS = 60_000;

const providerLabels = {
  codex: "Codex",
  claude: "Claude Code",
  antigravity: "Antigravity",
} as const;

/** One quota window: how much of the quota is consumed and how much of its time has passed. */
interface QuotaWindow {
  label: string;
  usedPercent: number;
  remainingPercent: number;
  /** Share of the window's time already elapsed; `null` when it cannot be known. */
  elapsedPercent: number | null;
  resetsAt: string | null;
}

/** One subscription balance card: a provider account (and model group). */
interface BalanceCard {
  key: string;
  label: string;
  detail: string;
  updatedAt: string | null;
  windows: QuotaWindow[];
  stale: boolean;
}

function windowDuration(minutes: number): string {
  if (minutes % 1_440 === 0) return `${minutes / 1_440}d`;
  if (minutes % 60 === 0) return `${minutes / 60}h`;
  return `${minutes}m`;
}

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, value));
}

// meiva:note
// The time marker is derived, never guessed: it needs the window's exact length and its next
// reset, and the reset must fall inside one window from now. A missing length or reset, or a reset
// that already passed or lies further out than one window, leaves the marker out entirely.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function elapsedPercent(window: SubscriptionWindow, now: Date): number | null {
  if (window.duration_minutes == null || window.resets_at == null) return null;
  const windowMs = window.duration_minutes * MINUTE_MS;
  const untilResetMs = Date.parse(window.resets_at) - now.getTime();
  if (!Number.isFinite(untilResetMs) || untilResetMs < 0 || untilResetMs > windowMs) return null;
  return ((windowMs - untilResetMs) / windowMs) * 100;
}

function quotaWindow(window: SubscriptionWindow, now: Date): QuotaWindow {
  const remainingPercent = clampPercent(window.remaining_percent);
  return {
    label: window.duration_minutes != null
      ? windowDuration(window.duration_minutes)
      : window.name === "secondary" || window.name === "weekly"
        ? "Secondary window" : "Primary window",
    usedPercent: 100 - remainingPercent,
    remainingPercent,
    elapsedPercent: elapsedPercent(window, now),
    resetsAt: window.resets_at ?? null,
  };
}

function balanceCards(
  row: SubscriptionBalance, now: Date, fetchFailed: boolean, repeated: boolean,
): BalanceCard[] {
  const generatedAccount = SUBSCRIPTION_ACCOUNT_KEY_PREFIXES.some((prefix) => row.account.startsWith(prefix));
  const account = repeated && !generatedAccount ? ` · ${row.account}` : "";
  const title = `${providerLabels[row.provider]}${account}`;
  const groups = row.provider === "antigravity" ? (["gemini", "claude_gpt"] as const) : ["default"] as const;
  return groups.map((group) => {
    const label = group === "default" ? title : `${title} · ${
      group === "gemini" ? "Gemini models" : "Claude and GPT models"
    }`;
    const windows = row.windows.filter((item) => item.group === group);
    const stale = windows.length > 0 && (fetchFailed || row.expires_at == null ||
      Date.parse(row.expires_at) <= now.getTime() ||
      windows.some((item) => item.resets_at != null && Date.parse(item.resets_at) <= now.getTime()));
    const details: string[] = [];
    if (stale) details.push("Stale reading");
    if (windows.length === 0) details.push("No reading available");
    return { key: `${row.provider}/${row.account}/${group}`, label, detail: details.join(" · "),
      updatedAt: row.observed_at ?? null, windows: windows.map((item) => quotaWindow(item, now)), stale };
  });
}

function percent(value: number): string {
  return `${value.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
}

function resetText(window: QuotaWindow, now: Date): string | null {
  if (window.resetsAt == null) return window.remainingPercent < 100 ? "Reset time unavailable" : null;
  const remainingMs = Date.parse(window.resetsAt) - now.getTime();
  if (remainingMs <= 0) return "Awaiting refresh";
  if (remainingMs < MINUTE_MS) return "Resets soon";
  return `Resets in ${formatResetCountdown(window.resetsAt, now)}`;
}

// meiva:note
// One quota window as a pacing meter (after Claude's usage page): the
// fill is the quota used and the vertical tick is how far the window's time has run, so a fill
// ahead of the tick means the quota is going faster than the clock. Used and remaining are both
// written out; the tick appears only when the time progress is known (see `elapsedPercent`).
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function QuotaMeter({ window, now }: { window: QuotaWindow; now: Date }) {
  const { formatAbsolute } = useTimeFormat();
  const used = percent(window.usedPercent);
  const reset = resetText(window, now);
  const elapsed = window.elapsedPercent === null ? null : percent(window.elapsedPercent);
  return (
    <div className={cn("gap-1", FLEX, FLEX_COL)}>
      <div className={cn("items-baseline justify-between gap-2 text-[11px] leading-4", FLEX)}>
        <span className="font-medium text-foreground">{window.label}</span>
        <span className="tabular-nums text-muted-foreground">
          <span className="font-medium text-foreground">{`${used} used`}</span>
          {` · ${percent(window.remainingPercent)} remaining`}
        </span>
      </div>
      <div
        role="meter"
        aria-label={`${window.label} quota used`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={window.usedPercent}
        aria-valuetext={elapsed === null ? `${used} used` : `${used} used, ${elapsed} of the window elapsed`}
        className="relative my-0.5 h-1.5 rounded-full bg-muted"
      >
        <div
          data-testid="quota-used-fill"
          className="absolute inset-y-0 left-0 rounded-full bg-muted-foreground/70"
          style={{ width: `${window.usedPercent}%` }}
        />
        {window.elapsedPercent === null ? null : (
          <div
            data-testid="quota-time-tick"
            aria-hidden
            className="absolute -inset-y-1 w-[1.5px] -translate-x-1/2 rounded-full bg-foreground ring-1 ring-popover"
            style={{ left: `${window.elapsedPercent}%` }}
          />
        )}
      </div>
      {reset === null ? null : (
        <span
          title={window.resetsAt == null ? undefined : formatAbsolute(window.resetsAt)}
          className="text-[11px] leading-4 text-muted-foreground"
        >
          {reset}
        </span>
      )}
    </div>
  );
}

// meiva:note
// One balance card: label and reading state, then a pacing meter per quota window.
// `stale` dims a reading whose freshness or reset deadline passed, so a stopped refresh cannot
// pass for a fresh one; the age itself rides the tooltip.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function BalanceCardView({ card, now }: { card: BalanceCard; now: Date }) {
  const age = card.updatedAt !== null ? formatRelative(card.updatedAt, now) : null;
  return (
    <div
      title={card.windows.length === 0 ? "No data yet" : age !== null ? `Updated ${age}` : undefined}
      className={cn("gap-1.5 py-1.5", MIN_W_0, FLEX, FLEX_COL, card.stale && "opacity-60")}
    >
      <div className={cn("gap-0.5", FLEX, FLEX_COL)}>
        <span className="break-words text-[11px] font-medium leading-4 text-muted-foreground">
          {card.label}
        </span>
        {card.detail === "" ? null : (
          <span className="break-words text-[11px] leading-4 text-muted-foreground">{card.detail}</span>
        )}
      </div>
      {card.windows.map((window) => <QuotaMeter key={window.label} window={window} now={now} />)}
    </div>
  );
}

export function SubscriptionBalances({ now }: { now: Date }) {
  const api = useApi();
  const queryClient = useQueryClient();
  const { page } = usePage();
  const visible = usePageVisible(page);
  const query = useQuery({
    queryKey: QUERY_KEY,
    queryFn: ({ signal }) => api.nodeStatus.balances(signal),
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    retry: false,
  });
  const refreshInFlightRef = useRef(false);
  const refresh = useMutation({
    mutationFn: () => api.nodeStatus.refreshBalances(),
    retry: false,
    onSuccess: (data) => {
      queryClient.setQueryData(QUERY_KEY, data);
    },
    onSettled: () => {
      refreshInFlightRef.current = false;
    },
  });
  // A read answers with what the Hosts have stored and only refreshes accounts older than the
  // cache window; explicit refresh still honors backend singleflight and cooldown protection.
  useEffect(() => {
    if (!visible) return;
    const held = api.liveChat.followList({
      changed(kind) {
        if (kind === "balances") void queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      },
    });
    held.update({ open: true });
    return () => held.close();
  }, [api, queryClient, visible]);
  const rows = query.isError ? [] : query.data?.entries ?? [];
  const cards = rows.flatMap((row) => balanceCards(row, now, query.isError,
    rows.some((other) => other.provider === row.provider && other.account !== row.account)));
  const unavailable = query.isError ? [] : query.data?.unavailable_hosts ?? [];
  return (
    <section className="px-3 py-1.5" aria-label="Balances">
      <div className={cn("items-center justify-between pb-0.5", FLEX)}>
        <span className="text-[10px] font-medium tracking-wide text-muted-foreground">
          Balances
        </span>
        <div className={cn("items-center gap-1.5", FLEX)}>
          {query.isLoading ? <Spinner className="size-3" label={STATUS_PANEL_UPDATING} /> : null}
          <button
            type="button"
            onClick={() => {
              if (query.isLoading || refresh.isPending || refreshInFlightRef.current) return;
              refreshInFlightRef.current = true;
              refresh.mutate();
            }}
            disabled={query.isLoading || refresh.isPending}
            aria-label="Refresh balances"
            title="Refresh balances"
            className="rounded p-0.5 text-muted-foreground hover:bg-sidebar-accent hover:text-foreground disabled:opacity-50"
          >
            <RotateCw className={cn("size-3", refresh.isPending && "animate-spin")} aria-hidden />
          </button>
        </div>
      </div>
      {!query.isLoading && cards.length === 0 ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">Subscription balances are unavailable.</p>
      ) : null}
      {unavailable.length > 0 ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">{`Unavailable hosts: ${unavailable.join(", ")}`}</p>
      ) : null}
      <div className="divide-y divide-border/50">
        {cards.map((card) => <BalanceCardView key={card.key} card={card} now={now} />)}
      </div>
    </section>
  );
}
