"use client";

import { modelLabel } from "@/lib/contracts/models";

import { SlidersHorizontal } from "lucide-react";
import { useTranslations } from "next-intl";

import { Metric, Section } from "@/components/inspector/inspector-section";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { WorkingRing } from "@/components/ui/working-ring";
import type { InspectorScheduleInfo } from "@/lib/contracts/types";
import { formatEffortDisplayName, formatHarnessDisplayName } from "@/lib/format/config/config-display";
import { formatRelative } from "@/lib/format/time";
import { useNow } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { harnessLabel } from "@/lib/harness/harness";
import { useWallNow } from "@/lib/transport/transport-context";

import { formatInterval } from "./inspector-cost-section";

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

export function SchedulesSection({ schedules }: {
  schedules: readonly ScheduleRow[] | undefined;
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
  formatAbsolute,
}: {
  schedule: ScheduleRow;
  now: Date;
  formatAbsolute: (instant: string) => string;
}) {
  const t = useTranslations("inspector");
  const isHarness = schedule.source === "harness";
  const running = schedule.status === "running";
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
  const tooltip = tooltipParts.join(" · ");

  return (
    <li>
      <span
        className={cn(FLEX, "items-center gap-2 rounded border border-black/[0.06] dark:border-white/[0.08] bg-sidebar-accent/40 dark:bg-[#33322C] px-2.5 py-1.5 font-mono text-[11px] leading-[16px]")}
        title={tooltip}
      >
        <span className="truncate text-foreground dark:text-[#f0ede7]">
          {schedule.name}
        </span>
        {running ? <WorkingRing className="size-3 text-muted-foreground" /> : null}
        {isHarness ? (
          <span
            data-testid="schedule-source-harness"
            className="shrink-0 rounded bg-muted px-1 py-0.5 text-[9.5px] leading-none text-muted-foreground"
          >
            {harnessName}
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
      </span>
    </li>
  );
}

// meiva:note
// The live node reports the model and reasoning effort it runs with; an unknown value reads "—".
export function ConfigurationSection({ machine, harness, model, effort }: {
  machine: string;
  harness: string;
  model?: string;
  effort?: string;
}) {
  const t = useTranslations("inspector");
  const resolvedMachine = machine.length > 0 ? machine : null;
  const resolvedHarness = harness.length > 0 ? formatHarnessDisplayName(harness) : null;
  const resolvedModel = model ? modelLabel(model) : null;
  const resolvedEffort = effort ? formatEffortDisplayName(effort) : null;

  return (
    <Section
      icon={<SlidersHorizontal className="size-3" />}
      title={t("sectionConfigOverlay")}
    >
      <div className="grid grid-cols-2 gap-1">
        <Metric label={t("metricMachine")} value={resolvedMachine ?? "—"} />
        <Metric label={t("metricHarness")} value={resolvedHarness ?? "—"} />
        <Metric label={t("metricModel")} value={resolvedModel ?? "—"} />
        <Metric label={t("metricEffort")} value={resolvedEffort ?? "—"} />
      </div>
    </Section>
  );
}
