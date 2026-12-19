import { Bot, Clock, SquareTerminal } from "lucide-react";

import type { LiveSubagent } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";

const BACKGROUND_SHELLS_TITLE = "Background Shells";

export const AGENT_ACTIVITIES = {
  shells: {
    section: "shells",
    field: "active_shells_count",
    label: (count: number) => count === 1 ? "1 running shell" : `${count} running shells`,
    title: BACKGROUND_SHELLS_TITLE,
    Icon: SquareTerminal,
    showCount: false,
  },
  subagents: {
    section: "subagents",
    field: "active_workers_count",
    label: (count: number) => count === 1 ? "1 active sub-agent" : `${count} active sub-agents`,
    title: "Sub-Agents",
    Icon: Bot,
    showCount: true,
  },
  schedules: {
    section: "schedules",
    field: "active_schedules_count",
    label: (count: number) => count === 1 ? "1 active schedule" : `${count} active schedules`,
    title: "Schedules",
    Icon: Clock,
    showCount: false,
  },
} as const;

export interface ActivityCounts {
  readonly active_schedules_count?: number | null;
  readonly active_shells_count?: number | null;
  readonly active_workers_count?: number | null;
}

// meiva:note
// Every activity icon sits in the same 20px cell, so a row's trailing icons line up on one grid
// down the sidebar whatever mix of icons each row shows. A subagent count
// is a corner badge inside its cell (backed by the row's own background so it reads over the
// icon's stroke) and never widens the cell.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
const CELL_CLASS = "relative grid size-5 shrink-0 place-items-center";

function ActivityIcon({ Icon, count, showCount }: { Icon: typeof Clock; count: number; showCount: boolean }) {
  return (
    <>
      <Icon aria-hidden className="size-3" />
      {showCount ? (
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
  agent: Partial<ActivityCounts>;
  onInspect?: (section: InspectorActivitySection) => void;
}) {
  return Object.values(AGENT_ACTIVITIES).map(({ section, field, label, Icon, showCount }) => {
    const count = agent[field] ?? 0;
    if (count <= 0) return null;
    const description = label(count);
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
    return (
      <button
        key={section}
        type="button"
        aria-label={description}
        title={description}
        onClick={() => onInspect(section)}
        className={`${CELL_CLASS} rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring pointer-coarse:size-6`}
      >
        <ActivityIcon Icon={Icon} count={count} showCount={showCount} />
      </button>
    );
  });
}

export function activeLiveSubagents(workers: readonly LiveSubagent[] | undefined): LiveSubagent[] {
  if (!workers) return [];
  return workers.filter((worker) => !worker.display_to_user &&
    (worker.status === "running" || worker.active_shells_count > 0 ||
      worker.active_schedules_count > 0 || worker.active_workers_count > 0));
}
