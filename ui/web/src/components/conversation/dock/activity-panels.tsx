"use client";

import * as Popover from "@radix-ui/react-popover";
import type { ReactNode, Ref } from "react";

import { AgentHoverContent, AgentHoverGroup, useAgentRowHover } from "@/components/agents/agent-row";
import { DescendantTree } from "@/components/agents/descendant-tree";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { ScrollArea } from "@/components/ui/scroll-area";
import { WorkingRing } from "@/components/ui/working-ring";
import { descendantName, type DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid, LiveSchedule, LiveShell } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatScheduleFrequency, scheduleTriggerLabel } from "@/lib/format/schedule";
import { formatRelative, formatUptime } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { SOURCE_HARNESS, harnessSessionScope } from "@/lib/shared-copy";
import type { ActivitySection } from "@/lib/state/store";
import { useWallNow } from "@/lib/transport/transport-context";

import { DOCK_BODY_MAX_HEIGHT_CLASS } from "./dock-panels";

const ROW_CLASS = "min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]";

/** A schedule with where it runs, which its own record does not say. */
type PlacedSchedule = LiveSchedule & { readonly machine?: string; readonly harness?: string };

function scheduleKey(schedule: LiveSchedule, index: number): string {
  return schedule.source === "harness" ? `harness:${schedule.external_id ?? index}` : `platform:${schedule.id ?? index}`;
}

/** What one Agent below started. */
export interface OwnedActivity<T> {
  readonly owner: DescendantNode;
  readonly items: readonly T[];
}

/** An Agent's own items and those of everything below it. */
export function activityCount(own: readonly unknown[], below: readonly OwnedActivity<unknown>[]): number {
  return below.reduce((sum, group) => sum + group.items.length, own.length);
}

function ActivityPanel({ activity, count, ref, children }: {
  activity: ActivitySection;
  count: number;
  ref?: Ref<HTMLElement>;
  children: ReactNode;
}) {
  const { title } = AGENT_ACTIVITIES[activity];
  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <section ref={ref} data-testid={`dock-panel-${activity}`} aria-label={title} tabIndex={-1} className="pb-1 outline-none">
        <div className={cn("items-center justify-between gap-2 px-3 pt-2 pb-1 text-xs font-medium text-muted-foreground", FLEX)}>
          <span>{title}</span>
          <span className="tabular-nums">{count}</span>
        </div>
        {children}
      </section>
    </ScrollArea>
  );
}

function OwnerGroup({ owner, children }: { owner: DescendantNode; children: ReactNode }) {
  const name = descendantName(owner);
  return (
    <div role="group" aria-label={name}>
      <p className="truncate px-3 pt-1 text-[11px] text-muted-foreground">{name}</p>
      {children}
    </div>
  );
}

function ShellRow({ task }: { task: LiveShell }) {
  const now = useNow(1_000, useWallNow());
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const isHarness = task.source === "harness";
  const harnessName = task.harness ? harnessDisplayName(task.harness) : SOURCE_HARNESS;
  const shellSession = !isHarness && task.shell_session_id != null ? `#${task.shell_session_id}` : null;
  const origin = isHarness ? harnessName : shellSession;
  const subtitle = origin ? `Shell · ${origin}` : "Shell";
  const label = task.label ?? "(unnamed)";
  const { hoverOpen, onMouseEnter, onMouseLeave } = useAgentRowHover(task.task_id, false);
  return (
    <li>
      <Popover.Root open={hoverOpen}>
        <Popover.Anchor asChild>
          <div className={cn(ROW_CLASS, FLEX)} onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave}>
            <span className={cn("truncate font-mono text-xs text-foreground", FLEX_1, MIN_W_0)}>{label}</span>
            {origin && <span className="shrink-0 text-[11px] text-muted-foreground">{origin}</span>}
            {duration != null && (
              <span className="shrink-0 font-mono text-xs tabular-nums text-muted-foreground">{formatUptime(duration)}</span>
            )}
          </div>
        </Popover.Anchor>
        {hoverOpen && (
          <AgentHoverContent testId="shell-hover-card" className="w-72 max-w-[calc(100vw-1rem)]">
            <p className="font-mono text-xs font-medium leading-snug break-words">{label}</p>
            <p className="mt-1.5 text-[10.5px] text-muted-foreground">
              {isHarness ? harnessSessionScope(harnessName) : subtitle}
              {duration != null && <>{" · "}<span className="font-mono tabular-nums">{formatUptime(duration)}</span></>}
            </p>
          </AgentHoverContent>
        )}
      </Popover.Root>
    </li>
  );
}

function ScheduleRow({ schedule }: { schedule: PlacedSchedule }) {
  const now = useNow(1_000, useWallNow());
  const { formatAbsolute } = useTimeFormat();
  const harnessName = schedule.source === "harness"
    ? (schedule.harness ? harnessDisplayName(schedule.harness) : SOURCE_HARNESS)
    : null;
  const next = schedule.next_launch_at;
  const tooltip = [
    schedule.name,
    scheduleTriggerLabel(schedule),
    schedule.machine,
    harnessName && harnessSessionScope(harnessName),
  ].filter(Boolean).join(" · ");
  return (
    <li className={cn(ROW_CLASS, FLEX)} title={tooltip}>
      <span className={cn("truncate font-mono text-xs text-foreground", MIN_W_0)}>{schedule.name}</span>
      {schedule.status === "running" && <WorkingRing className="size-3 text-muted-foreground" />}
      {harnessName && (
        <span data-testid="schedule-source-harness" className="shrink-0 text-[11px] text-muted-foreground">{harnessName}</span>
      )}
      <span className="ml-auto shrink-0 font-mono text-xs tabular-nums text-muted-foreground">
        {formatScheduleFrequency(schedule)}
        {next && <> · <time dateTime={next} title={formatAbsolute(next)}>{formatRelative(next, now)}</time></>}
      </span>
    </li>
  );
}

/** The background shells of an Agent and of everything below it. */
export function ShellsDockPanel({ shells, below, ref }: {
  shells: readonly LiveShell[];
  below: readonly OwnedActivity<LiveShell>[];
  ref?: Ref<HTMLElement>;
}) {
  const list = (owned: readonly LiveShell[]) => (
    <ul className="px-3">{owned.map((task) => <ShellRow key={task.task_id} task={task} />)}</ul>
  );
  return (
    <ActivityPanel ref={ref} activity="shells" count={activityCount(shells, below)}>
      <AgentHoverGroup>
        {shells.length > 0 && list(shells)}
        {below.map(({ owner, items }) => <OwnerGroup key={owner.key} owner={owner}>{list(items)}</OwnerGroup>)}
      </AgentHoverGroup>
    </ActivityPanel>
  );
}

/** The schedules of an Agent and of everything below it. */
export function SchedulesDockPanel({ schedules, machine, harness, below, ref }: {
  schedules: readonly LiveSchedule[];
  /** Where the Agent's own schedules run. */
  machine?: string;
  harness?: string;
  below: readonly OwnedActivity<LiveSchedule>[];
  ref?: Ref<HTMLElement>;
}) {
  const list = (owned: readonly LiveSchedule[], on?: string, by?: string) => (
    <ul className="px-3">
      {owned.map((schedule, index) => (
        <ScheduleRow key={scheduleKey(schedule, index)} schedule={{ ...schedule, machine: on, harness: by }} />
      ))}
    </ul>
  );
  return (
    <ActivityPanel ref={ref} activity="schedules" count={activityCount(schedules, below)}>
      {schedules.length > 0 && list(schedules, machine, harness)}
      {below.map(({ owner, items }) => (
        <OwnerGroup key={owner.key} owner={owner}>{list(items, owner.node ?? machine, owner.harness)}</OwnerGroup>
      ))}
    </ActivityPanel>
  );
}

export function DescendantsDockPanel({ descendants, total, onSelectAgent, onShowActivity, ref }: {
  descendants: readonly DescendantNode[];
  total: number;
  onSelectAgent?: (agent: AgentUuid) => void;
  onShowActivity?: (agent: AgentUuid, section: ActivitySection) => void;
  ref?: Ref<HTMLElement>;
}) {
  return (
    <ActivityPanel ref={ref} activity="descendants" count={total}>
      {/* The tree's names and right column line up with the header above. */}
      <div className="px-0.5">
        <DescendantTree nodes={descendants} total={total} onSelect={onSelectAgent} onInspect={onShowActivity} />
      </div>
    </ActivityPanel>
  );
}
