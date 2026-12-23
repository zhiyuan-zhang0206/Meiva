"use client";

import { modelLabel } from "@/lib/contracts/models";

import { SlidersHorizontal } from "lucide-react";

import { Metric, Section } from "@/components/inspector/inspector-section";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { WorkingRing } from "@/components/ui/working-ring";
import type { InspectorScheduleInfo } from "@/lib/contracts/types";
import { formatEffortDisplayName, formatHarnessDisplayName } from "@/lib/format/config/config-display";
import { formatScheduleFrequency, scheduleTriggerLabel } from "@/lib/format/schedule";
import { formatRelative } from "@/lib/format/time";
import { useNow } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { harnessLabel } from "@/lib/harness/harness";
import { useWallNow } from "@/lib/transport/transport-context";
import { SOURCE_HARNESS, harnessSessionScope } from "@/lib/shared-copy";

export function SchedulesSection({ schedules, below = [] }: {
  schedules: readonly InspectorScheduleInfo[] | undefined;
  /** What descendants scheduled, grouped by who did. */
  below?: readonly {
    owner: { key: string; name: string };
    schedules: readonly InspectorScheduleInfo[];
  }[];
}) {
  const now = useNow(1_000, useWallNow());
  const { formatAbsolute } = useTimeFormat();
  const count = below.reduce((sum, group) => sum + group.schedules.length, schedules?.length ?? 0);
  if (count === 0) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.schedules;
  const list = (owned: readonly InspectorScheduleInfo[]) => (
    <ul className="space-y-1">
      {owned.map((s, index) => (
        <ScheduleItemRow
          key={s.source === "harness" ? `harness:${s.external_id ?? index}` : `platform:${s.id ?? index}`}
          schedule={s}
          now={now}
          formatAbsolute={formatAbsolute}
        />
      ))}
    </ul>
  );

  return (
    <Section
      icon={<Icon className="size-3" aria-hidden />}
      title={title}
      focusTarget={section}
      badge={String(count)}
    >
      {schedules?.length ? list(schedules) : null}
      {below.map((group) => (
        <div key={group.owner.key} role="group" aria-label={group.owner.name}>
          <p className="truncate pt-1.5 pb-0.5 text-[10.5px] text-muted-foreground">{group.owner.name}</p>
          {list(group.schedules)}
        </div>
      ))}
    </Section>
  );
}

function ScheduleItemRow({
  schedule,
  now,
  formatAbsolute,
}: {
  schedule: InspectorScheduleInfo;
  now: Date;
  formatAbsolute: (instant: string) => string;
}) {
  const isHarness = schedule.source === "harness";
  const running = schedule.status === "running";
  const harnessName = schedule.harness ? harnessLabel(schedule.harness) : SOURCE_HARNESS;
  const next = schedule.enabled ? schedule.next_launch_at : null;
  const rightLabel = !schedule.enabled ? "Paused" : formatScheduleFrequency(schedule);
  const tooltipParts = [
    schedule.name,
    scheduleTriggerLabel(schedule),
    schedule.machine,
  ];
  if (isHarness) tooltipParts.push(harnessSessionScope(harnessName));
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
        <span className="ml-auto shrink-0 tabular-nums text-muted-foreground">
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
  const resolvedMachine = machine.length > 0 ? machine : null;
  const resolvedHarness = harness.length > 0 ? formatHarnessDisplayName(harness) : null;
  const resolvedModel = model ? modelLabel(model) : null;
  const resolvedEffort = effort ? formatEffortDisplayName(effort) : null;

  return (
    <Section
      icon={<SlidersHorizontal className="size-3" />}
      title="Configuration"
    >
      <div className="grid grid-cols-2 gap-1">
        <Metric label="Machine" value={resolvedMachine ?? "—"} />
        <Metric label="Harness" value={resolvedHarness ?? "—"} />
        <Metric label="Model" value={resolvedModel ?? "—"} />
        <Metric label="Effort" value={resolvedEffort ?? "—"} />
      </div>
    </Section>
  );
}
