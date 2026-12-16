import { Bot, Clock, SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";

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

function ActivityIcon({ Icon, count, showCount }: { Icon: typeof Clock; count: number; showCount: boolean }) {
  if (!showCount) {
    return <Icon aria-hidden className="size-3" />;
  }
  return (
    <span
      className="relative grid min-w-3 justify-items-end font-mono text-[9px] leading-none font-medium tabular-nums"
      style={{ width: `${String(count).length}ch` }}
    >
      <Icon aria-hidden className="size-3" />
      <span
        aria-hidden
        className="pointer-events-none absolute -right-[5px] -bottom-[5px]"
      >
        {count}
      </span>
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
    const padding = showCount ? "pr-[5px] pl-0.5" : "px-0.5";
    if (!onInspect) {
      return (
        <span
          key={section}
          title={description}
          className={`grid h-5 shrink-0 place-items-center ${padding} text-muted-foreground`}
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
        className={`grid h-5 shrink-0 place-items-center rounded ${padding} text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring pointer-coarse:h-6 pointer-coarse:min-w-5`}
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
