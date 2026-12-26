"use client";

import * as Popover from "@radix-ui/react-popover";

import { WorkingRing } from "@/components/ui/working-ring";
import type { LiveSchedule, LiveShell } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatScheduleFrequency, scheduleTriggerLabel } from "@/lib/format/schedule";
import { formatRelative, formatUptime } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { harnessSessionScope } from "@/lib/shared-copy";
import { useWallNow } from "@/lib/transport/transport-context";

import { AgentHoverContent, useAgentRowHover } from "./agent-hover-card";

export function activitySource(source: LiveSchedule["source"], harness?: string | null) {
  switch (source) {
    case "platform": return "Host";
    case "harness": return harness ? harnessDisplayName(harness) : "Unknown harness";
  }
}

function ShellRow({ task, now, details }: { task: LiveShell; now: Date; details: boolean }) {
  const { hoverOpen, onMouseEnter, onMouseLeave } = useAgentRowHover(task.task_id, !details);
  const source = activitySource(task.source, task.harness);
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
      <span className="shrink-0">{source}</span>
      {duration && <span className="shrink-0 font-mono tabular-nums">{duration}</span>}
    </div>
  );
  if (!details) return row;
  return (
    <Popover.Root open={hoverOpen}>
      <Popover.Anchor asChild>{row}</Popover.Anchor>
      {hoverOpen && (
        <AgentHoverContent testId="shell-hover-card" className="w-72 max-w-[calc(100vw-1rem)]">
          <p className="font-mono text-xs font-medium leading-snug break-words">{label}</p>
          <p className="mt-1.5 text-[11px] text-muted-foreground">
            {task.source === "harness" ? harnessSessionScope(source) : source}
            {task.shell_session_id != null && ` · #${task.shell_session_id}`}
            {duration && ` · ${duration}`}
          </p>
        </AgentHoverContent>
      )}
    </Popover.Root>
  );
}

export function ShellList({ shells, details = false, className }: {
  shells: readonly LiveShell[];
  details?: boolean;
  className?: string;
}) {
  const now = useNow(1_000, useWallNow());
  return (
    <ul className={cn("divide-y divide-border/40", className)}>
      {shells.map((task) => (
        <li key={task.task_id}><ShellRow task={task} now={now} details={details} /></li>
      ))}
    </ul>
  );
}

function formatExpiry(expiry: string, now: Date): string | null {
  const expiryMs = Date.parse(expiry);
  if (!Number.isFinite(expiryMs)) return null;
  const rel = formatRelative(expiry, now, { dayThresholdHours: 48 });
  if (expiryMs <= now.getTime()) return `expired ${rel}`;
  return rel === "just now" ? "expires soon" : `expires ${rel}`;
}

function ScheduleRow({ schedule, machine, harness, now }: {
  schedule: LiveSchedule;
  machine?: string;
  harness?: string;
  now: Date;
}) {
  const { formatAbsolute } = useTimeFormat();
  const source = activitySource(schedule.source, harness);
  const next = schedule.status === "paused" ? null : schedule.next_launch_at;
  const expiry = schedule.expires_at;
  const expiryLabel = expiry ? formatExpiry(expiry, now) : null;
  const problem = schedule.status === "error" || schedule.status === "paused";
  const error = problem ? schedule.last_error : null;
  const title = [schedule.name, source, scheduleTriggerLabel(schedule), schedule.timezone, machine, error]
    .filter(Boolean).join(" · ");
  return (
    <li className="py-1.5 text-xs leading-4" title={title}>
      <div className={cn("items-center gap-2", FLEX)}>
        <span className={cn("truncate font-medium text-foreground", MIN_W_0, FLEX_1)}>{schedule.name}</span>
        <span className="shrink-0 text-[11px] text-muted-foreground">{source}</span>
      </div>
      <div className={cn("flex-wrap items-center gap-x-1 text-[11px] tabular-nums text-muted-foreground", FLEX)}>
        {schedule.status === "running" && <WorkingRing className="size-3" />}
        {schedule.status !== "scheduled" && (
          <span className={cn("font-medium", schedule.status === "error" ? "text-destructive" : "text-foreground")}>
            {schedule.status}
          </span>
        )}
        {schedule.status !== "scheduled" && <span aria-hidden>·</span>}
        <span className="truncate">{formatScheduleFrequency(schedule)}</span>
        {next && <>{" · "}<time dateTime={next} title={formatAbsolute(next)}>{formatRelative(next, now)}</time></>}
        {expiry && expiryLabel && (
          <>{" · "}<time dateTime={expiry} title={formatAbsolute(expiry)}>{expiryLabel}</time></>
        )}
      </div>
      {error && <p className="truncate text-[11px] text-muted-foreground">{error}</p>}
    </li>
  );
}

export function ScheduleList({ schedules, machine, harness, className }: {
  schedules: readonly LiveSchedule[];
  machine?: string;
  harness?: string;
  className?: string;
}) {
  const now = useNow(1_000, useWallNow());
  return (
    <ul className={cn("divide-y divide-border/40", className)}>
      {schedules.map((schedule) => (
        <ScheduleRow key={schedule.external_id ?? schedule.id} schedule={schedule} machine={machine} harness={harness} now={now} />
      ))}
    </ul>
  );
}
