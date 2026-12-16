"use client";

import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import type { ComponentType } from "react";

import { Spinner } from "@/components/ui/spinner";
import type { SubscriptionBalance } from "@/lib/contracts/types";
import { FLEX } from "@/lib/layout/layout";
import type { PluginStatCard } from "@/lib/plugins/plugin-stats";
import { useApi } from "@/lib/transport/transport-context";
import { cn } from "@/lib/format/utils";

const REFRESH_MS = 60_000;
type Translate = ReturnType<typeof useTranslations<"sidebar">>;

const providerLabels = {
  codex: "statusCodexBalance",
  claude: "statusClaudeBalance",
  antigravity: "statusAntigravityBalance",
} as const;

function windowDuration(minutes: number): string {
  if (minutes % 1_440 === 0) return `${minutes / 1_440}d`;
  if (minutes % 60 === 0) return `${minutes / 60}h`;
  return `${minutes}m`;
}

function balanceCards(
  row: SubscriptionBalance, now: Date, t: Translate, fetchFailed: boolean, repeated: boolean,
): PluginStatCard[] {
  const account = repeated ? ` · ${row.account}` : "";
  const title = `${t(providerLabels[row.provider])}${account}`;
  const groups = row.provider === "antigravity" ? (["gemini", "claude_gpt"] as const) : ["default"] as const;
  return groups.map((group) => {
    const label = group === "default" ? title : `${title} · ${t(
      group === "gemini" ? "statusGeminiBalance" : "statusClaudeGptBalance",
    )}`;
    const windows = row.windows.filter((item) => item.group === group);
    const stale = windows.length > 0 && (fetchFailed || row.expires_at == null ||
      Date.parse(row.expires_at) <= now.getTime() ||
      windows.some((item) => item.resets_at != null && Date.parse(item.resets_at) <= now.getTime()));
    const values: string[] = [];
    const details = [row.node];
    if (stale) details.push(t("statusBalanceStale"));
    if (windows.length === 0) details.push(t("statusBalanceMissing"));
    const resets: PluginStatCard["resets"] = [];
    for (const window of windows) {
      const name = window.duration_minutes != null
        ? windowDuration(window.duration_minutes)
        : t(window.name === "secondary" || window.name === "weekly"
          ? "statusSecondaryWindow" : "statusPrimaryWindow");
      const percent = window.remaining_percent.toLocaleString(undefined, { maximumFractionDigits: 1 });
      values.push(`${name} · ${t("statusBalanceRemaining", { percent })}`);
      if (window.resets_at != null) resets.push({ label: name, resets_at: window.resets_at });
      else if (window.remaining_percent < 100) details.push(`${name} · ${t("statusBalanceResetMissing")}`);
    }
    return { key: `${row.provider}/${row.account}/${group}`, label,
      value: values.length ? values.join("\n") : null, detail: details.join(" · "),
      status: null, updatedAt: row.observed_at ?? null, resets, stale };
  });
}

export function SubscriptionBalances({
  now, card: Card,
}: { now: Date; card: ComponentType<{ card: PluginStatCard; now: Date }> }) {
  const api = useApi();
  const t = useTranslations("sidebar");
  const supported = api.nodeStatus?.balances !== undefined;
  const query = useQuery({
    queryKey: ["node", "status", "subscription-balances"],
    queryFn: ({ signal }) => {
      if (api.nodeStatus?.balances === undefined) throw new Error("Subscription balances are unavailable.");
      return api.nodeStatus.balances(signal);
    },
    enabled: supported,
    refetchInterval: REFRESH_MS,
    staleTime: REFRESH_MS,
    retry: false,
  });
  const rows = query.data?.entries ?? [];
  const cards = rows.flatMap((row) => balanceCards(row, now, t, query.isError,
    rows.some((other) => other.provider === row.provider && other.account !== row.account)));
  const unavailable = query.data?.unavailable_nodes ?? [];
  const allSatisfied = cards.length > 0 && cards.every((card) => card.value !== null && !card.stale);
  const showUnavailable = unavailable.length > 0 && !allSatisfied;
  return (
    <section className="px-3 py-1.5" aria-label={t("statusBalancesSection")}>
      <div className={cn("items-center justify-between pb-0.5", FLEX)}>
        <span className="text-[10px] font-medium tracking-wide text-muted-foreground">
          {t("statusBalancesSection")}
        </span>
        {query.isLoading ? <Spinner className="size-3" label={t("statusPanelUpdating")} /> : null}
      </div>
      {!query.isLoading && cards.length === 0 ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">{t("statusQuotasUnavailable")}</p>
      ) : null}
      {showUnavailable ? (
        <p className="py-0.5 text-[11px] leading-4 text-muted-foreground">{t("statusBalanceNodesUnavailable", {
          nodes: unavailable.join(", "),
        })}</p>
      ) : null}
      <div className="divide-y divide-border/50">
        {cards.map((card) => <Card key={card.key} card={card} now={now} />)}
      </div>
    </section>
  );
}
