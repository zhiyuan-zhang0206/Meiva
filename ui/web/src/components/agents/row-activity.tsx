import { CalendarClock, Terminal, Users } from "lucide-react";
import { useTranslations } from "next-intl";

import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { AgentRow } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";

const ACTIVITIES = [
  { section: "schedules", field: "active_schedules_count", label: "activeSchedules", Icon: CalendarClock },
  { section: "shells", field: "active_shells_count", label: "activeShells", Icon: Terminal },
  { section: "subagents", field: "active_workers_count", label: "activeWorkers", Icon: Users },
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
        className={cn(FLEX, "h-4 shrink-0 items-center gap-0.5 rounded px-0.5 text-[10px] leading-none tabular-nums text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring pointer-coarse:h-6")}
      >
        <Icon aria-hidden className="size-3 shrink-0" />
        {count}
      </button>
    );
  });
}
