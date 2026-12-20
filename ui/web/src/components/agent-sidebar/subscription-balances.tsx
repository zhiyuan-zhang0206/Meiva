"use client";

import { useQuery } from "@tanstack/react-query";
import type { ComponentType } from "react";

import { Spinner } from "@/components/ui/spinner";
import { SUBSCRIPTION_ACCOUNT_KEY_PREFIXES } from "@/lib/contracts/constants-generated";
import type { SubscriptionBalance } from "@/lib/contracts/types";
import { FLEX } from "@/lib/layout/layout";
import type { StatusCard } from "@/lib/agents/status-card";
import { useApi } from "@/lib/transport/transport-context";
import { cn } from "@/lib/format/utils";
import { STATUS_PANEL_UPDATING } from "@/lib/shared-copy";

const REFRESH_MS = 60_000;

const providerLabels = {
  codex: "Codex",
  claude: "Claude Code",
  antigravity: "Antigravity",
} as const;

function windowDuration(minutes: number): string {
  if (minutes % 1_440 === 0) return `${minutes / 1_440}d`;
  if (minutes % 60 === 0) return `${minutes / 60}h`;
  return `${minutes}m`;
}

function balanceCards(
  row: SubscriptionBalance, now: Date, fetchFailed: boolean, repeated: boolean,
): StatusCard[] {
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
    const values: string[] = [];
    const details = [row.node];
    if (stale) details.push("Stale reading");
    if (windows.length === 0) details.push("No reading available");
    const resets: StatusCard["resets"] = [];
    for (const window of windows) {
      const name = window.duration_minutes != null
        ? windowDuration(window.duration_minutes)
        : window.name === "secondary" || window.name === "weekly"
          ? "Secondary window" : "Primary window";
      const percent = window.remaining_percent.toLocaleString(undefined, { maximumFractionDigits: 1 });
      values.push(`${name} · ${percent}% remaining`);
      if (window.resets_at != null) resets.push({ label: name, resets_at: window.resets_at });
      else if (window.remaining_percent < 100) details.push(`${name} · Reset time unavailable`);
    }
    return { key: `${row.provider}/${row.account}/${group}`, label,
      value: values.length ? values.join("\n") : null, detail: details.join(" · "),
      status: null, updatedAt: row.observed_at ?? null, resets, stale };
  });
}

export function SubscriptionBalances({
  now, card: Card,
}: { now: Date; card: ComponentType<{ card: StatusCard; now: Date }> }) {
  const api = useApi();
  const query = useQuery({
    queryKey: ["node", "status", "subscription-balances"],
    queryFn: ({ signal }) => api.nodeStatus.balances(signal),
    refetchInterval: REFRESH_MS,
    staleTime: REFRESH_MS,
    retry: false,
  });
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
        {query.isLoading ? <Spinner className="size-3" label={STATUS_PANEL_UPDATING} /> : null}
      </div>
      {!query.isLoading && cards.length === 0 ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">Subscription balances are unavailable.</p>
      ) : null}
      {unavailable.length > 0 ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">{`Unavailable hosts: ${unavailable.join(", ")}`}</p>
      ) : null}
      <div className="divide-y divide-border/50">
        {cards.map((card) => <Card key={card.key} card={card} now={now} />)}
      </div>
    </section>
  );
}
