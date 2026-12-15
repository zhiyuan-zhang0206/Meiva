"use client";

import { useQuery } from "@tanstack/react-query";
import { Activity, Gauge, RefreshCw } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useState, type ComponentProps } from "react";

import { WindowSelect } from "@/components/agents/window-select";
import { InlineError } from "@/components/ui/inline-error";
import { ContextButton } from "@/components/inspector/context-breakdown";
import { Metric, Section } from "@/components/inspector/inspector-section";
import { INSPECTOR_ACTIVITY_WINDOWS, type AgentInspectStatistics, type FrozenInspectorFacts } from "@/lib/contracts/types";
import { formatTokens } from "@/lib/format/format-number";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { useInspectorHours } from "@/lib/inspector/inspector-panel-store";
import { FLEX } from "@/lib/layout/layout";
import { INSPECTOR_RETENTION_MS } from "@/lib/layout/switch-budget";
import { useTokenUsageSnapshot } from "@/lib/inspector/use-token-usage";
import { useLiveChatView } from "@/lib/transport/transport-context";

// meiva:note
// `labelKey` carries the translator's own key type: a window whose label key is missing fails at
// this table, not at a cast on the render path.
// meiva:link ui/web/src/docs/frontend-components/inspector/inspector.md
type InspectorKey = Parameters<ReturnType<typeof useTranslations<"inspector">>>[0];

const WINDOW_LABELS = ["windowAll", "window5m", "window1h", "window24h", "window7d"] as const satisfies readonly InspectorKey[];

export function InspectReadError({ message, retryLabel, pending, onRetry }: {
  message: string;
  retryLabel: string;
  pending: boolean;
  onRetry: () => void;
}) {
  return (
    <InlineError
      onRetry={onRetry}
      retryLabel={retryLabel}
      retryDisabled={pending}
    >
      {message}
    </InlineError>
  );
}

export function ContextSection({ agentId, hasContextMeter }: { agentId: number; hasContextMeter?: boolean }) {
  const t = useTranslations("inspector");
  const [breakdownOpen, setBreakdownOpen] = useState(false);
  const { contextTokens, maxContextTokens, softCompactTokens, hardCompactTokens } = useTokenUsageSnapshot(agentId);
  if (!hasContextMeter || contextTokens <= 0) return null;
  const hasWindow = maxContextTokens > 0;
  const percent = hasWindow
    ? `${((contextTokens / maxContextTokens) * 100).toFixed(1)}%`
    : "—";
  return (
    <Section icon={<Gauge className="size-3" />} title={t("sectionContext")} badge={percent}>
      <div className="space-y-1.5">
        <div className="relative px-0.5 py-1">
          <ContextButton
            agentId={agentId}
            open={breakdownOpen}
            onOpenChange={setBreakdownOpen}
            contextTokens={contextTokens}
            maxContextTokens={maxContextTokens}
            softCompactTokens={softCompactTokens}
            hardCompactTokens={hardCompactTokens}
            showText={!hasWindow}
          />
        </div>
        <div className="grid grid-cols-2 gap-1">
          <Metric
            label={t("metricContextUsed")}
            value={hasWindow
              ? `${formatTokens(contextTokens)} / ${formatTokens(maxContextTokens)}`
              : formatTokens(contextTokens)}
            valueTestId="inspector-context-used"
          />
          {hardCompactTokens > 0 ? (
            <Metric
              label={t("metricContextLimits")}
              value={`${formatTokens(softCompactTokens)} / ${formatTokens(hardCompactTokens)}`}
              valueTestId="inspector-context-limits"
            />
          ) : null}
        </div>
      </div>
    </Section>
  );
}

function ActivitySection(props: Omit<ComponentProps<typeof Section>, "icon" | "title">) {
  const t = useTranslations("inspector");
  return <Section {...props} icon={<Activity className="size-3" />} title={t("sectionCostActivity")} />;
}

export function EmptyCostActivitySection() {
  const t = useTranslations("inspector");
  return <ActivitySection><p className="text-muted-foreground">{t("noData")}</p></ActivitySection>;
}

export function CurrentCostActivitySection() {
  const continuation = useLiveChatView()?.continuation;
  if (!continuation?.readActivity) return <EmptyCostActivitySection />;
  return (
    <CurrentCostActivityQuery
      agent={continuation.agent}
      generation={continuation.generation}
      readActivity={continuation.readActivity}
    />
  );
}

function CurrentCostActivityQuery({
  agent,
  generation,
  readActivity,
}: {
  agent: string;
  generation: number;
  readActivity: (hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>;
}) {
  const { inspectorHours: hours, setInspectorHours: setHours } = useInspectorHours();
  const query = useQuery({
    queryKey: ["current-agent-activity", agent, generation, hours] as const,
    queryFn: ({ signal }) => readActivity(hours, signal),
    retry: false,
    staleTime: 0,
    gcTime: INSPECTOR_RETENTION_MS,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: 60_000,
    refetchOnMount: "always",
  });
  const onRefresh = useCallback(() => {
    void query.refetch();
  }, [query]);
  return (
    <CostActivitySection
      inspect={query.data}
      failed={query.isError}
      pending={query.isPending}
      hours={hours}
      onHoursChange={setHours}
      fetching={query.isFetching}
      onRefresh={onRefresh}
    />
  );
}

interface LiveCostActivity {
  inspect: AgentInspectStatistics | undefined;
  failed: boolean;
  pending: boolean;
  hideSpinner?: boolean;
  hours: number | null;
  onHoursChange: (hours: number | null) => void;
  fetching: boolean;
  onRefresh: () => void;
}

interface FrozenCostActivity {
  frozen: true;
  activity: FrozenInspectorFacts["activity"];
  readState: "pending" | "failed" | "ready";
  hours: number | null;
  onHoursChange: (hours: number | null) => void;
}

export function CostActivitySection(props: LiveCostActivity | FrozenCostActivity) {
  return "frozen" in props ? <FrozenCostActivitySection {...props} /> : <LiveCostActivitySection {...props} />;
}

function ActivityWindows({ hours, onHoursChange, appliedHours }: {
  hours: number | null;
  onHoursChange: (hours: number | null) => void;
  appliedHours?: number | null;
}) {
  const t = useTranslations("inspector");
  return (
    <WindowSelect
      value={hours == null ? "all" : String(hours)}
      options={INSPECTOR_ACTIVITY_WINDOWS.map((value, index) => {
        const label = t(WINDOW_LABELS[index]);
        return {
          value: String(value ?? "all"),
          label: value === hours && appliedHours != null && value != null && appliedHours < value
            ? `${label} · ${appliedHours}h` : label,
        };
      })}
      onChange={(value) => onHoursChange(value === "all" ? null : Number(value))}
      ariaLabel={t("windowAriaLabel")}
      className="cursor-pointer rounded border border-border bg-transparent px-1 py-0.5 text-[10px] text-muted-foreground hover:text-foreground focus:ring-1 focus:ring-ring focus:outline-none"
    />
  );
}

function FrozenCostActivitySection({ activity, readState, hours, onHoursChange }: FrozenCostActivity) {
  const t = useTranslations("inspector");
  const { formatAbsolute } = useTimeFormat();
  const selected = activity?.windows.find((window) => window.window_hours === hours) ?? activity?.windows[0];
  if (!activity || !selected) {
    return (
      <ActivitySection loading={readState === "pending"} hideSpinner>
        <p className="text-muted-foreground" role={readState === "failed" ? "status" : undefined}>
          {t(readState === "failed" ? "windowedUnavailable" : "noData")}
        </p>
      </ActivitySection>
    );
  }
  return (
    <ActivitySection action={<ActivityWindows hours={selected.window_hours ?? null} onHoursChange={onHoursChange} />}>
      <CostActivityMetrics cost={selected.cost} />
      <p className="text-[10px] text-muted-foreground">
        <time dateTime={activity.as_of}>{t("activityAsOf", { instant: formatAbsolute(activity.as_of) })}</time>
      </p>
    </ActivitySection>
  );
}

function LiveCostActivitySection({
  inspect,
  failed,
  pending,
  hideSpinner,
  hours,
  onHoursChange,
  fetching,
  onRefresh,
}: LiveCostActivity) {
  const t = useTranslations("inspector");
  return (
    <ActivitySection
      loading={!inspect && !failed && pending}
      hideSpinner={hideSpinner}
      action={
        <span className={cn("shrink-0 items-center gap-1", FLEX)}>
          <button
            type="button"
            onClick={onRefresh}
            disabled={fetching}
            aria-label={t("refreshCostActivity")}
            className="rounded p-1 text-muted-foreground hover:bg-sidebar-accent hover:text-foreground disabled:opacity-50"
          >
            <RefreshCw className={cn("size-3.5", Boolean(inspect) && fetching && "animate-spin")} />
          </button>
          <ActivityWindows hours={hours} onHoursChange={onHoursChange} appliedHours={inspect?.applied_window_hours} />
        </span>
      }
    >
      {!inspect ? (
        failed || !pending ? (
          <InspectReadError
            message={t("windowedUnavailable")}
            retryLabel={t("retryWindowed")}
            pending={fetching}
            onRetry={onRefresh}
          />
        ) : null
      ) : <CostActivityMetrics cost={inspect.cost} />}
    </ActivitySection>
  );
}

// meiva:note
// Two cost blocks, one per billing mode, each naming its own mode in the label:
// `Cost (subscription)` covers the calls a subscription already paid for (their
// usage-time price is list value consumed, not money owed) and `Cost (API)` the
// metered calls the account is billed for. A block is rendered only when its
// amount is above zero — a zero amount is not a cost and the block disappears
// whole, unpriced calls included (user ruling 2026-11-08, restated by 405 the
// same day; the unpriced count still rides the sub-line of a block that shows).
// One agent can show both: a restart can move it to another harness, and the
// ledger keeps every call under the agent.
// meiva:link ui/web/src/docs/frontend-components/inspector/activity.md
function CostActivityMetrics({ cost }: { cost: AgentInspectStatistics["cost"] | null | undefined }) {
  const t = useTranslations("inspector");
  return (
    <div className="space-y-1">
      {cost ? (
        <div className="grid grid-cols-2 gap-1">
          {cost.cost_usd_subscription > 0 ? (
            <Metric
              label={t("metricCostSubscription")}
              value={usd(cost.cost_usd_subscription)}
              sub={unpricedLine(t, cost.unpriced_calls_subscription)}
              valueTestId="inspector-cost-subscription"
            />
          ) : null}
          {cost.cost_usd_api > 0 ? (
            <Metric
              label={t("metricCostApi")}
              value={usd(cost.cost_usd_api)}
              sub={unpricedLine(t, cost.unpriced_calls_api)}
              valueTestId="inspector-cost-api"
            />
          ) : null}
          <Metric label={t("metricLlmCalls")} value={String(cost.llm_calls)} />
          <Metric label={t("metricTokens")} value={`${formatTokens(cost.tokens_in)} / ${formatTokens(cost.tokens_out)}`} />
          <Metric label={t("metricCacheHit")} value={cost.cache_hit_pct === null ? "N/A" : `${cost.cache_hit_pct.toFixed(2)}%`} />
        </div>
      ) : null}
    </div>
  );
}

// meiva:note
// A cost block exists when its mode has a cost: the amount is the whole test, and a zero amount
// hides the block even if that mode logged unpriced calls (user ruling 2026-11-08 — the panel must
// not answer "$0.0000" to a question about cost). Under a block that does show, `N unpriced`
// marks how many of that mode's calls had no price snapshot and therefore contributed nothing.
// meiva:link ui/web/src/docs/frontend-components/inspector/activity.md
function usd(amount: number): string {
  return `$${amount.toFixed(4)}`;
}

function unpricedLine(
  t: ReturnType<typeof useTranslations<"inspector">>,
  count: number,
): string | undefined {
  return count > 0 ? t("unpriced", { count: String(count) }) : undefined;
}

export function formatInterval(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const m = Math.round(seconds / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`;
  const d = Math.floor(h / 24);
  const remH = h % 24;
  return remH ? `${d}d ${remH}h` : `${d}d`;
}
