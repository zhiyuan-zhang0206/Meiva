"use client";

import { modelLabel } from "@/lib/contracts/models";

import { SlidersHorizontal } from "lucide-react";
import { useTranslations } from "next-intl";

import { Metric, Section } from "@/components/inspector/inspector-section";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import {
  type AgentInspectLive,
  type InspectorScheduleInfo,
} from "@/lib/contracts/types";
import {
  formatConfigKeyDisplayName,
  formatEffortDisplayName,
  formatHarnessDisplayName,
} from "@/lib/format/config/config-display";
import { formatRelative } from "@/lib/format/time";
import { useNow } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { useStore } from "@/lib/state/store";
import { useWallNow } from "@/lib/transport/transport-context";

import { formatInterval, InspectReadError } from "./inspector-cost-section";

function formatCronFrequency(expr: string | null | undefined): string {
  if (!expr) return "cron";
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr.trim();
  const [minute, hour, dom, month, dow] = parts;
  if (minute === "*" && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "every 1m";
  }
  const everyMin = /^\*\/(\d+)$/.exec(minute);
  if (everyMin && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyMin[1]}m`;
  }
  const isFixedNum = (value: string) => /^\d+$/.test(value);
  if (isFixedNum(minute) && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "hourly";
  }
  const everyHour = /^\*\/(\d+)$/.exec(hour);
  if (isFixedNum(minute) && everyHour && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyHour[1]}h`;
  }
  if (isFixedNum(minute) && isFixedNum(hour) && dom === "*" && month === "*") {
    return dow === "*" ? "daily" : "weekly";
  }
  if (isFixedNum(minute) && isFixedNum(hour) && dom !== "*" && month === "*" && dow === "*") {
    return "monthly";
  }
  return expr.trim();
}

type ScheduleRow = Omit<InspectorScheduleInfo, "placement_status"> & {
  placement_status?: InspectorScheduleInfo["placement_status"];
};

function formatScheduleFrequency(schedule: ScheduleRow): string {
  if (schedule.trigger_kind === "at") return "once";
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "cron") {
    return formatCronFrequency(schedule.cron_expr);
  }
  return schedule.trigger_kind;
}

function scheduleTriggerLabel(schedule: ScheduleRow): string {
  if (schedule.trigger_kind === "cron" && schedule.cron_expr) {
    return `cron ${schedule.cron_expr}`;
  }
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "at" && schedule.run_at) {
    return `at ${schedule.run_at}`;
  }
  return schedule.trigger_kind;
}

export function SchedulesSection({ schedules, currentOwner = false }: {
  schedules: readonly ScheduleRow[] | undefined;
  currentOwner?: boolean;
}) {
  const now = useNow(1_000, useWallNow());
  const t = useTranslations("inspector");
  const { formatAbsolute } = useTimeFormat();
  if (!schedules?.length) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.schedules;

  return (
    <Section
      icon={<Icon className="size-3" aria-hidden />}
      title={t(title)}
      focusTarget={section}
      badge={String(schedules.length)}
    >
      <ul className="space-y-1">
        {schedules.map((s, index) => (
          <ScheduleItemRow
            key={s.source === "harness" ? `harness:${s.external_id ?? index}` : `platform:${s.id ?? index}`}
            schedule={s}
            now={now}
            currentOwner={currentOwner}
            formatAbsolute={formatAbsolute}
          />
        ))}
      </ul>
    </Section>
  );
}

function ScheduleItemRow({
  schedule,
  now,
  currentOwner,
  formatAbsolute,
}: {
  schedule: ScheduleRow;
  now: Date;
  currentOwner: boolean;
  formatAbsolute: (instant: string) => string;
}) {
  const t = useTranslations("inspector");
  const openSettingsModal = useStore((s) => s.openSettingsModal);
  const isHarness = schedule.source === "harness";
  const scheduleId =
    !currentOwner && !isHarness && schedule.id != null && Number.isFinite(schedule.id) && schedule.id > 0
      ? schedule.id
      : null;
  const isCluster = !currentOwner && !isHarness && schedule.owner_agent_id == null;
  const running = schedule.status === "running";
  const titleRef = useSyncedShimmer(running);
  const harnessName = schedule.harness ? harnessLabel(schedule.harness) : t("sourceHarness");
  const hostOffline = schedule.enabled && schedule.placement_status != null && schedule.placement_status !== "ok";
  const next = schedule.enabled && !hostOffline ? schedule.next_launch_at : null;
  const rightLabel = !schedule.enabled
    ? t("scheduleStatusPaused")
    : hostOffline
      ? t("scheduleStatusHostOffline")
      : formatScheduleFrequency(schedule);
  const tooltipParts = [
    schedule.name,
    scheduleTriggerLabel(schedule),
    schedule.machine,
  ];
  if (hostOffline && schedule.placement_reason) tooltipParts.push(schedule.placement_reason);
  if (isHarness) tooltipParts.push(t("harnessSessionScope", { harness: harnessName }));
  else if (isCluster) tooltipParts.push(t("scheduleScopeCluster"));
  const tooltip = tooltipParts.join(" · ");

  const rowClass =
    "flex items-center gap-2 rounded border border-black/[0.06] dark:border-white/[0.08] bg-sidebar-accent/40 dark:bg-[#33322C] px-2.5 py-1.5 font-mono text-[11px] leading-[16px]";
  const content = (
    <>
      <span
        ref={titleRef}
        className={cn(
          "truncate text-foreground dark:text-[#f0ede7]",
          running && "agent-title-working",
        )}
      >
        {schedule.name}
      </span>
      {isHarness ? (
        <span
          data-testid="schedule-source-harness"
          className="shrink-0 rounded bg-muted px-1 py-0.5 text-[9.5px] leading-none text-muted-foreground"
        >
          {harnessName}
        </span>
      ) : isCluster ? (
        <span
          data-testid="schedule-scope-cluster"
          className="shrink-0 rounded bg-muted px-1 py-0.5 text-[9.5px] leading-none text-muted-foreground"
        >
          {t("scheduleScopeCluster")}
        </span>
      ) : null}
      <span
        className={cn(
          "ml-auto shrink-0 tabular-nums",
          hostOffline ? "text-destructive" : "text-muted-foreground",
        )}
      >
        {rightLabel}
        {next && <> · <time dateTime={next} title={formatAbsolute(next)}>{formatRelative(next, now)}</time></>}
      </span>
    </>
  );

  if (scheduleId === null) {
    return (
      <li>
        <span className={rowClass} title={tooltip}>
          {content}
        </span>
      </li>
    );
  }

  return (
    <li>
      <button
        type="button"
        onClick={() => openSettingsModal({ anchor: "schedules", scheduleId })}
        title={tooltip}
        className={`${rowClass} w-full cursor-pointer text-left hover:bg-sidebar-accent`}
      >
        {content}
      </button>
    </li>
  );
}

const SKILL_LIST_KEYS = new Set([
  "skills_to_inject_into_system_prompt",
  "skills_to_expand_at_start",
]);

function displaySkillName(name: string): string {
  return name === "*" ? name : name.replace(/_/g, "-");
}

interface ConfigurationSectionProps {
  frozen?: boolean;
  machine?: string | null;
  harness?: string | null;
  effort?: string | null;
  inspect?: Pick<AgentInspectLive, "config_overlay">;
  pending?: boolean;
  errorMessage?: string;
  fetching?: boolean;
  onRetry?: () => void;
  failure?: { fetching: boolean; retry: () => void };
}

export function ConfigurationSection({
  frozen = false,
  machine,
  harness,
  effort,
  inspect,
  pending = false,
  errorMessage,
  fetching = false,
  onRetry,
  failure,
}: ConfigurationSectionProps) {
  const t = useTranslations("inspector");
  const loading = frozen ? pending : !inspect && pending;
  const {
    llm_model: model,
    reasoning_effort: overlayEffort,
    ...overlay
  } = inspect?.config_overlay ?? {};
  const entries = Object.entries(overlay);
  const resolvedMachine = typeof machine === "string" && machine.length > 0 ? machine : null;
  const resolvedHarness = typeof harness === "string" && harness.length > 0 ? formatHarnessDisplayName(harness) : null;
  const resolvedModel = typeof model === "string" && model.length > 0 ? modelLabel(model) : null;
  const rawEffort = typeof overlayEffort === "string" && overlayEffort.length > 0
    ? overlayEffort
    : typeof effort === "string" && effort.length > 0
      ? effort
      : null;
  const resolvedEffort = rawEffort ? formatEffortDisplayName(rawEffort) : null;

  return (
    <Section
      icon={<SlidersHorizontal className="size-3" />}
      title={t("sectionConfigOverlay")}
      loading={loading}
    >
      {frozen || inspect ? (
        <>
          <div className="grid grid-cols-2 gap-1">
            <Metric label={t("metricMachine")} value={resolvedMachine ?? "—"} />
            <Metric label={t("metricHarness")} value={resolvedHarness ?? "—"} />
            <Metric label={t("metricModel")} value={resolvedModel ?? "—"} />
            <Metric label={t("metricEffort")} value={resolvedEffort ?? "—"} />
          </div>
          {entries.length > 0 && (
            <dl className="space-y-1">
              {entries.map(([k, v]) => (
                <div
                  key={k}
                  className="rounded border border-black/[0.06] dark:border-white/[0.08] bg-sidebar-accent/40 dark:bg-[#33322C] px-2.5 py-1.5 font-mono text-[11px] leading-[16px]"
                >
                  <dt className="break-all text-[10.5px] text-muted-foreground">
                    {formatConfigKeyDisplayName(k)}
                  </dt>
                  <dd className="mt-0.5 break-all text-foreground dark:text-[#f0ede7]">
                    {formatValue(SKILL_LIST_KEYS.has(k) && Array.isArray(v) ? v.map(displaySkillName) : v)}
                  </dd>
                </div>
              ))}
            </dl>
          )}
        </>
      ) : !pending && onRetry ? (
        <InspectReadError
          message={errorMessage ?? t("noData")}
          retryLabel={t("retryInspector")}
          pending={fetching}
          onRetry={onRetry}
        />
      ) : null}
      {frozen && failure && (
        <InspectReadError
          message={t("loadFailed")}
          retryLabel={t("retryInspector")}
          pending={failure.fetching}
          onRetry={failure.retry}
        />
      )}
    </Section>
  );
}

function formatValue(v: unknown): string {
  return typeof v === "string" ? v : JSON.stringify(v);
}
