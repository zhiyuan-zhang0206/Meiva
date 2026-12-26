"use client";

import * as Popover from "@radix-ui/react-popover";
import type { ReactNode, Ref } from "react";

import { AgentHoverContent, AgentHoverGroup, useAgentRowHover } from "@/components/agents/agent-row";
import { DescendantTree } from "@/components/agents/descendant-tree";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { ScrollArea } from "@/components/ui/scroll-area";
import { WorkingRing } from "@/components/ui/working-ring";
import type { DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid, LiveSchedule, LiveShell } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatScheduleFrequency, scheduleTriggerLabel } from "@/lib/format/schedule";
import { formatRelative, formatUptime } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import type { ActivitySection } from "@/lib/state/store";
import { useWallNow } from "@/lib/transport/transport-context";

import { DOCK_BODY_MAX_HEIGHT_CLASS } from "./dock-panels";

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

function ShellRow({ task, now }: { task: LiveShell; now: Date }) {
  const { hoverOpen, onMouseEnter, onMouseLeave } = useAgentRowHover(task.task_id, false);
  const label = task.label ?? "(unnamed)";
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const uptime = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const duration = uptime != null ? formatUptime(uptime) : null;
  const row = (
    <div className={cn("min-h-7 items-center gap-2 py-1 text-[11px] text-muted-foreground", FLEX)}
      onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave}>
      <span className={cn("truncate font-mono text-xs text-foreground", FLEX_1, MIN_W_0)}>{label}</span>
      {duration && <span className="shrink-0 font-mono tabular-nums">{duration}</span>}
    </div>
  );
  return (
    <Popover.Root open={hoverOpen}>
      <Popover.Anchor asChild>{row}</Popover.Anchor>
      {hoverOpen && (
        <AgentHoverContent testId="shell-hover-card" className="w-72 max-w-[calc(100vw-1rem)]">
          <p className="font-mono text-xs font-medium leading-snug break-words">{label}</p>
          {duration && <p className="mt-1.5 text-[11px] text-muted-foreground">{duration}</p>}
        </AgentHoverContent>
      )}
    </Popover.Root>
  );
}

/** The background shells that an Agent started itself. */
export function ShellsDockPanel({ shells, ref }: {
  shells: readonly LiveShell[];
  ref?: Ref<HTMLElement>;
}) {
  const now = useNow(1_000, useWallNow());
  return (
    <ActivityPanel ref={ref} activity="shells" count={shells.length}>
      <AgentHoverGroup>
        <ul className="divide-y divide-border/40 px-3">
          {shells.map((task) => (
            <li key={task.task_id}><ShellRow task={task} now={now} /></li>
          ))}
        </ul>
      </AgentHoverGroup>
    </ActivityPanel>
  );
}

function formatExpiry(expiry: string, now: Date): string | null {
  const expiryMs = Date.parse(expiry);
  if (!Number.isFinite(expiryMs)) return null;
  const rel = formatRelative(expiry, now, { dayThresholdHours: 48 });
  if (expiryMs <= now.getTime()) return `expired ${rel}`;
  return rel === "just now" ? "expires soon" : `expires ${rel}`;
}

function ScheduleRow({ schedule, now }: { schedule: LiveSchedule; now: Date }) {
  const { formatAbsolute } = useTimeFormat();
  const next = schedule.status === "paused" ? null : schedule.next_launch_at;
  const expiry = schedule.expires_at;
  const expiryLabel = expiry ? formatExpiry(expiry, now) : null;
  const error = schedule.status === "error" || schedule.status === "paused" ? schedule.last_error : null;
  const trigger = scheduleTriggerLabel(schedule);
  const title = [schedule.name, schedule.trigger_kind && trigger, schedule.timezone, error].filter(Boolean).join(" · ");
  const cadence = formatScheduleFrequency(schedule) ?? (!next && !expiryLabel ? trigger : null);
  const status = schedule.status === "scheduled" ? null : schedule.status;
  return (
    <li className="py-1.5 text-xs leading-4" title={title}>
      <p className="truncate font-medium text-foreground">{schedule.name}</p>
      <div className={cn("flex-wrap items-center gap-x-1 text-[11px] tabular-nums text-muted-foreground", FLEX)}>
        {status === "running" && <WorkingRing className="size-3" />}
        {status && <span className={cn("font-medium", status === "error" ? "text-destructive" : "text-foreground")}>{status}</span>}
        {status && " · "}
        {cadence && <span className="truncate">{cadence}</span>}
        {cadence && next && " · "}
        {next && <time dateTime={next} title={formatAbsolute(next)}>{formatRelative(next, now)}</time>}
        {(cadence ?? next) && expiryLabel && " · "}
        {expiry && expiryLabel && <time dateTime={expiry} title={formatAbsolute(expiry)}>{expiryLabel}</time>}
      </div>
      {error && <p className="truncate text-[11px] text-muted-foreground">{error}</p>}
    </li>
  );
}

/** The schedules that an Agent set itself. */
export function SchedulesDockPanel({ schedules, ref }: {
  schedules: readonly LiveSchedule[];
  ref?: Ref<HTMLElement>;
}) {
  const now = useNow(1_000, useWallNow());
  return (
    <ActivityPanel ref={ref} activity="schedules" count={schedules.length}>
      <ul className="divide-y divide-border/40 px-3">
        {schedules.map((schedule) => (
          <ScheduleRow key={schedule.external_id ?? schedule.id} schedule={schedule} now={now} />
        ))}
      </ul>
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
        <DescendantTree nodes={descendants} onSelect={onSelectAgent} onInspect={onShowActivity} />
      </div>
    </ActivityPanel>
  );
}
