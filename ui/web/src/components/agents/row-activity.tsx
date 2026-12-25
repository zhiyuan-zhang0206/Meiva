"use client";

import * as Popover from "@radix-ui/react-popover";
import { Bot, Clock, SquareTerminal } from "lucide-react";
import { useId } from "react";

import type { LiveSchedule } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatScheduleFrequency } from "@/lib/format/schedule";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import type { ActivitySection } from "@/lib/state/store";

import { AgentHoverContent, useAgentRowHover } from "./agent-hover-card";

const BACKGROUND_SHELLS_TITLE = "Background Shells";

export const AGENT_ACTIVITIES = {
  shells: {
    section: "shells",
    field: "active_shells_count",
    label: (count: number) => count === 1 ? "1 running shell" : `${count} running shells`,
    flagLabel: "Active background work",
    title: BACKGROUND_SHELLS_TITLE,
    Icon: SquareTerminal,
    showCount: false,
  },
  descendants: {
    section: "descendants",
    field: "active_descendants_count",
    label: (count: number) => count === 1 ? "1 active descendant" : `${count} active descendants`,
    flagLabel: null,
    title: "Descendants",
    Icon: Bot,
    showCount: true,
  },
  schedules: {
    section: "schedules",
    field: "active_schedules_count",
    label: (count: number) => count === 1 ? "1 active schedule" : `${count} active schedules`,
    flagLabel: "Active schedule",
    title: "Schedules",
    Icon: Clock,
    showCount: false,
  },
} as const;

export interface ActivityCounts {
  readonly active_schedules_count?: number | null;
  readonly active_shells_count?: number | null;
  readonly active_descendants_count?: number | null;
  readonly has_live_background?: boolean | null;
}

// meiva:note
// Every activity slot uses the same cell size (20px, 24px on coarse pointers), whether it is
// a button, a non-interactive icon, or an empty spacer holding a column. The three sections
// stay in fixed columns [shells, descendants, schedules] from the first shown icon through
// schedules, so matching icons line up vertically across rows without reserving empty columns
// left of a row's first icon. A descendant count is a corner badge inside its cell (backed by
// the row's own background so it reads over the icon's stroke) and never widens the cell.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
const CELL_CLASS = "relative grid size-5 shrink-0 place-items-center pointer-coarse:size-6";

function ActivityIcon({ Icon, count, showCount }: { Icon: typeof Clock; count: number; showCount: boolean }) {
  return (
    <>
      <Icon aria-hidden className="size-3" />
      {showCount && count > 0 ? (
        <span
          aria-hidden
          data-testid="activity-count"
          className="pointer-events-none absolute -right-px bottom-0 rounded-[4px] bg-[var(--agent-row-background,var(--background))] px-0.5 py-px font-mono text-[8px] leading-none font-semibold tabular-nums"
        >
          {count}
        </span>
      ) : null}
    </>
  );
}

function activityFlag(agent: Partial<ActivityCounts>, section: ActivitySection): boolean {
  if (section === "shells") return Boolean(agent.has_live_background);
  return false;
}

function ScheduleHoverCard({ schedules }: { schedules: readonly LiveSchedule[] }) {
  const now = useWallDate();
  return (
    <AgentHoverContent testId="schedule-hover-card" className="w-64">
      <div className={cn("items-center justify-between gap-2 pb-1 text-[11px] font-medium text-muted-foreground", FLEX)}>
        <span>{AGENT_ACTIVITIES.schedules.title}</span>
        <span className="tabular-nums">{schedules.length}</span>
      </div>
      <ul className="divide-y divide-border/40">
        {schedules.map((schedule, index) => (
          <li
            key={schedule.source === "harness" ? `harness:${schedule.external_id ?? index}` : `platform:${schedule.id ?? index}`}
            className={cn("min-h-6 items-center gap-2 py-1 text-xs leading-4", FLEX)}
          >
            <span className={cn("truncate text-popover-foreground", FLEX_1, MIN_W_0)}>
              {schedule.name}
            </span>
            <span className="ml-auto shrink-0 text-[10.5px] tabular-nums text-muted-foreground">
              {schedule.status === "error" ? "error" : formatScheduleFrequency(schedule)}
              {schedule.next_launch_at ? (
                <>
                  {" · "}
                  <time dateTime={schedule.next_launch_at}>
                    {formatRelative(schedule.next_launch_at, now)}
                  </time>
                </>
              ) : null}
            </span>
          </li>
        ))}
      </ul>
    </AgentHoverContent>
  );
}

function ScheduleActivityButton({
  description,
  count,
  schedules,
  onInspect,
}: {
  description: string;
  count: number;
  schedules: readonly LiveSchedule[];
  onInspect: () => void;
}) {
  const hoverKey = useId();
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(hoverKey, false);
  const { Icon, showCount } = AGENT_ACTIVITIES.schedules;
  return (
    <Popover.Root open={hoverOpen}>
      <Popover.Anchor asChild>
        <button
          type="button"
          aria-label={description}
          onMouseEnter={onMouseEnter}
          onMouseLeave={onMouseLeave}
          onClick={() => {
            dismissHover();
            onInspect();
          }}
          className={`${CELL_CLASS} rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring`}
        >
          <ActivityIcon Icon={Icon} count={count} showCount={showCount} />
        </button>
      </Popover.Anchor>
      {hoverOpen && <ScheduleHoverCard schedules={schedules} />}
    </Popover.Root>
  );
}

export function RowActivity({ agent, schedules, onInspect }: {
  agent: Partial<ActivityCounts>;
  schedules?: readonly LiveSchedule[];
  onInspect?: (section: ActivitySection) => void;
}) {
  const entries = Object.values(AGENT_ACTIVITIES).map((activity) => {
    const count = agent[activity.field] ?? 0;
    const hasUncounted = count <= 0 && activity.flagLabel !== null && activityFlag(agent, activity.section);
    return { activity, count, shown: count > 0 || hasUncounted };
  });
  const first = entries.findIndex((entry) => entry.shown);
  if (first === -1) return null;
  return entries.slice(first).map(({ activity: { section, label, flagLabel, Icon, showCount }, count, shown }) => {
    if (!shown) {
      return <span key={section} aria-hidden className={CELL_CLASS} />;
    }
    const description = count > 0 ? label(count) : flagLabel ?? label(count);
    if (!onInspect) {
      return (
        <span
          key={section}
          title={description}
          className={`${CELL_CLASS} text-muted-foreground`}
        >
          <ActivityIcon Icon={Icon} count={count} showCount={showCount} />
          <span className="sr-only">{description}</span>
        </span>
      );
    }
    if (section === "schedules" && schedules && schedules.length > 0) {
      return (
        <ScheduleActivityButton
          key={section}
          description={description}
          count={count}
          schedules={schedules}
          onInspect={() => onInspect(section)}
        />
      );
    }
    return (
      <button
        key={section}
        type="button"
        aria-label={description}
        title={description}
        onClick={() => onInspect(section)}
        className={`${CELL_CLASS} rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring`}
      >
        <ActivityIcon Icon={Icon} count={count} showCount={showCount} />
      </button>
    );
  });
}
