import { Bot, Clock, Terminal } from "lucide-react";
import { useTranslations } from "next-intl";

import type { AgentRow } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";

const ACTIVITIES = [
  { section: "schedules", field: "active_schedules_count", label: "activeSchedules", Icon: Clock },
  { section: "shells", field: "active_shells_count", label: "activeShells", Icon: Terminal },
  { section: "subagents", field: "active_workers_count", label: "activeWorkers", Icon: Bot },
] as const;

export function RowActivity({ agent, onInspect }: {
  agent: AgentRow;
  onInspect: (section: InspectorActivitySection) => void;
}) {
  const t = useTranslations("agentRow");
  return ACTIVITIES.map(({ section, field, label, Icon }) => {
    const count = agent[field] ?? 0;
    if (count <= 0) return null;
    const description = t(label, { count });
    return (
      <button
        key={section}
        type="button"
        aria-label={description}
        title={description}
        onClick={() => onInspect(section)}
        className="grid h-5 min-w-4 shrink-0 rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring pointer-coarse:h-6 pointer-coarse:min-w-5"
      >
        <Icon aria-hidden className="col-start-1 row-start-1 mt-0.5 size-3 self-start justify-self-start pointer-coarse:mt-1" />
        <span
          aria-hidden
          className="pointer-events-none col-start-1 row-start-1 mb-px ml-2 self-end justify-self-end rounded-[2px] bg-sidebar px-px text-[9px] leading-[9px] font-medium tabular-nums pointer-coarse:mb-0.5"
        >
          {count}
        </span>
      </button>
    );
  });
}
