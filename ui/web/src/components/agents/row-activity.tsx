"use client";

import { Bot, Clock, SquareTerminal } from "lucide-react";

import type { ActivitySection } from "@/lib/state/store";

const BACKGROUND_SHELLS_TITLE = "Background Shells";

export const AGENT_ACTIVITIES = {
  shells: {
    section: "shells",
    label: (count: number) => count === 1 ? "1 running shell" : `${count} running shells`,
    title: BACKGROUND_SHELLS_TITLE,
    Icon: SquareTerminal,
    showCount: false,
  },
  descendants: {
    section: "descendants",
    label: (count: number) => count === 1 ? "1 active descendant" : `${count} active descendants`,
    title: "Descendants",
    Icon: Bot,
    showCount: true,
  },
  schedules: {
    section: "schedules",
    label: (count: number) => count === 1 ? "1 active schedule" : `${count} active schedules`,
    title: "Schedules",
    Icon: Clock,
    showCount: false,
  },
} as const;

interface ActivityCounts {
  readonly active_schedules_count?: number | null;
  readonly active_shells_count?: number | null;
  readonly active_descendants_count?: number | null;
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

export function RowActivity({ agent, onInspect }: {
  agent: ActivityCounts;
  onInspect?: (section: ActivitySection) => void;
}) {
  const counts = {
    shells: agent.active_shells_count ?? 0,
    descendants: agent.active_descendants_count ?? 0,
    schedules: agent.active_schedules_count ?? 0,
  };
  return Object.values(AGENT_ACTIVITIES).map(({ section, label, Icon, showCount }) => {
    const count = counts[section];
    if (count === 0) return null;
    const icon = <ActivityIcon Icon={Icon} count={count} showCount={showCount} />;
    return onInspect ? (
      <button
        key={section}
        type="button"
        aria-label={label(count)}
        onClick={() => onInspect(section)}
        className={`${CELL_CLASS} rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring`}
      >
        {icon}
      </button>
    ) : (
      <span key={section} className={`${CELL_CLASS} text-muted-foreground`}>
        {icon}
        <span className="sr-only">{label(count)}</span>
      </span>
    );
  });
}
