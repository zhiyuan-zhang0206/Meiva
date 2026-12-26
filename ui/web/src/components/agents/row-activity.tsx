"use client";

import * as Popover from "@radix-ui/react-popover";
import { Bot, Clock, Hourglass, SquareTerminal } from "lucide-react";
import { useId, type ReactNode } from "react";

import { descendantName, type DescendantNode } from "@/lib/agents/descendants";
import type { LiveSchedule, LiveShell } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import type { ActivitySection } from "@/lib/state/store";

import { activitySource, ScheduleList, ShellList } from "./activity-lists";
import { AgentHoverContent, LIVE_LIVENESS_LABELS, useAgentRowHover } from "./agent-hover-card";

const BACKGROUND_SHELLS_TITLE = "Background Shells";

export const AGENT_ACTIVITIES = {
  shells: {
    section: "shells",
    label: (count: number) => count === 1 ? "1 running shell" : `${count} running shells`,
    title: BACKGROUND_SHELLS_TITLE,
    previewId: "shell-hover-card",
    Icon: SquareTerminal,
    showCount: false,
  },
  descendants: {
    section: "descendants",
    label: (count: number) => count === 1 ? "1 active descendant" : `${count} active descendants`,
    title: "Descendants",
    previewId: "descendants-hover-card",
    Icon: Bot,
    showCount: true,
  },
  schedules: {
    section: "schedules",
    label: (count: number) => count === 1 ? "1 active schedule" : `${count} active schedules`,
    title: "Schedules",
    previewId: "schedule-hover-card",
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
// a button or a non-interactive icon. Only shown activities render (no empty spacers), in
// stable order [shells, descendants, schedules], so they share up to three trailing slots
// packed flush right beside `AgentRowWorkingSlot`. A descendant count is a corner badge
// inside its cell (backed by the row's own background so it reads over the icon's stroke)
// and never widens the cell.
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

interface RowActivityProps {
  agent: ActivityCounts;
  harness?: string;
  schedules?: readonly LiveSchedule[];
  shells?: readonly LiveShell[];
  getDescendants?: () => readonly DescendantNode[];
  onInspect?: (section: ActivitySection) => void;
}

const WAITING = "Waiting for background activity";
// A pointer cannot scroll a hover card. Leave longer lists to the dock.
const PREVIEW_ROWS = 5;

function DescendantPreview({ nodes }: { nodes: readonly DescendantNode[] }) {
  return (
    <ul className="divide-y divide-border/40">
      {nodes.slice(0, PREVIEW_ROWS).map((node) => (
        <li key={node.key} className={cn("items-center gap-2 py-1 text-[11px] text-muted-foreground", FLEX)}>
          <span className={cn("truncate text-xs text-foreground", FLEX_1, MIN_W_0)}>{descendantName(node)}</span>
          {node.liveness && <span>{LIVE_LIVENESS_LABELS[node.liveness]}</span>}
          <span>{activitySource(node.agent ? "platform" : "harness", node.harness)}</span>
        </li>
      ))}
    </ul>
  );
}

function ActivityPreview({ section, count, shells, schedules, getDescendants, harness }: {
  section: ActivitySection;
  count: number;
} & Omit<RowActivityProps, "agent" | "onInspect">) {
  const descendants = section === "descendants" ? getDescendants?.() : undefined;
  const activity = AGENT_ACTIVITIES[section];
  const listed = section === "shells" ? shells : section === "schedules" ? schedules : descendants;
  const remaining = count - Math.min(listed?.length ?? 0, PREVIEW_ROWS);
  return (
    <AgentHoverContent testId={activity.previewId} className="w-80 max-w-[calc(100vw-1rem)]">
      <div className={cn("items-center justify-between pb-1 text-[11px] font-medium text-muted-foreground", FLEX)}>
        <span>{activity.title}</span>
        <span className="tabular-nums">{count}</span>
      </div>
      {section === "shells" && shells && <ShellList shells={shells.slice(0, PREVIEW_ROWS)} />}
      {section === "schedules" && schedules && <ScheduleList schedules={schedules.slice(0, PREVIEW_ROWS)} harness={harness} />}
      {descendants && <DescendantPreview nodes={descendants} />}
      {remaining > 0 && (
        <p className="text-[11px] text-muted-foreground">{listed?.length ? `${remaining} more` : "Details unavailable"}</p>
      )}
    </AgentHoverContent>
  );
}

function ActivityCell({ description, icon, onClick, children }: {
  description: string;
  icon: ReactNode;
  onClick?: () => void;
  children: ReactNode;
}) {
  const key = useId();
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(key, false);
  const hover = { onMouseEnter, onMouseLeave };
  return (
    <Popover.Root open={hoverOpen}>
      <Popover.Anchor asChild>
        {onClick ? (
          <button
            type="button"
            aria-label={description}
            {...hover}
            onClick={() => {
              dismissHover();
              onClick();
            }}
            className={`${CELL_CLASS} rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring`}
          >
            {icon}
          </button>
        ) : (
          <span {...hover} title={description} className={`${CELL_CLASS} text-muted-foreground`}>
            {icon}
            <span className="sr-only">{description}</span>
          </span>
        )}
      </Popover.Anchor>
      {hoverOpen && children}
    </Popover.Root>
  );
}

export function RowActivity({ agent, onInspect, ...preview }: RowActivityProps) {
  const counts = {
    shells: Math.max(agent.active_shells_count ?? 0, preview.shells?.length ?? 0),
    descendants: agent.active_descendants_count ?? 0,
    schedules: Math.max(agent.active_schedules_count ?? 0, preview.schedules?.length ?? 0),
  };
  return Object.values(AGENT_ACTIVITIES).map(({ section, label, Icon, showCount }) => {
    const count = counts[section];
    if (count === 0) {
      if (section !== "shells" || !agent.has_live_background) return null;
      return (
        <ActivityCell key="waiting" description={WAITING} icon={<Hourglass aria-hidden className="size-3" />}>
          <AgentHoverContent testId="waiting-hover-card">
            <p className="text-xs">{WAITING}</p>
            <p className="mt-1 text-[11px] text-muted-foreground">{activitySource("harness", preview.harness)}</p>
          </AgentHoverContent>
        </ActivityCell>
      );
    }
    const problem = section === "schedules" && preview.schedules?.some(
      (schedule) => schedule.status === "paused" || schedule.status === "error",
    );
    return (
      <ActivityCell
        key={section}
        description={label(count)}
        onClick={onInspect && (() => onInspect(section))}
        icon={
          <>
            <ActivityIcon Icon={Icon} count={count} showCount={showCount} />
            {problem && (
              <span aria-hidden data-testid="schedule-status-dot"
                className="absolute top-0.5 right-0.5 size-1 rounded-full bg-destructive ring-1 ring-background" />
            )}
          </>
        }
      >
        <ActivityPreview section={section} count={count} {...preview} />
      </ActivityCell>
    );
  });
}
