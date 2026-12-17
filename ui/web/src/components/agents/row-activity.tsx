import { Bot, Clock, SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";

import { WorkingRing } from "@/components/ui/working-ring";
import type { AgentRow, LiveSubagent } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";

export const AGENT_ACTIVITIES = {
  shells: { section: "shells", field: "active_shells_count", label: "activeShells", title: "sectionBackgroundShells", Icon: SquareTerminal, showCount: false },
  subagents: { section: "subagents", field: "active_workers_count", label: "activeSubagents", title: "sectionSubagents", Icon: Bot, showCount: true },
  schedules: { section: "schedules", field: "active_schedules_count", label: "activeSchedules", title: "sectionSchedules", Icon: Clock, showCount: false },
} as const;

export type ActivityCounts = Pick<
  AgentRow,
  "active_schedules_count" | "active_shells_count" | "active_workers_count"
>;

// meiva:note
// Every activity icon and the working ring sit in the same 20px cell, so a row's trailing icons
// line up in one column down the sidebar whatever mix of icons each row shows. A subagent count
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

/** The working ring in an activity cell, last in a sidebar row's trailing icons. */
export function RowWorkingRing() {
  return (
    <span className={`${CELL_CLASS} text-muted-foreground`}>
      <WorkingRing className="size-3" />
    </span>
  );
}

export function RowActivity({ agent, onInspect }: {
  agent: Partial<ActivityCounts>;
  onInspect?: (section: InspectorActivitySection) => void;
}) {
  const t = useTranslations("agentRow");
  return Object.values(AGENT_ACTIVITIES).map(({ section, field, label, Icon, showCount }) => {
    const count = agent[field] ?? 0;
    if (count <= 0) return null;
    const description = t(label, { count });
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
