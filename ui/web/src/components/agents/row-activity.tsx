import { Bot, Clock, SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";

import type { AgentRow } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";

const ACTIVITIES = [
  { section: "schedules", field: "active_schedules_count", label: "activeSchedules", Icon: Clock },
  { section: "shells", field: "active_shells_count", label: "activeShells", Icon: SquareTerminal },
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
        className="grid h-5 shrink-0 place-items-center rounded px-0.5 text-muted-foreground hover:bg-sidebar-accent hover:text-foreground hover:[--agent-row-background:var(--sidebar-accent)] focus-visible:outline-ring pointer-coarse:h-6 pointer-coarse:min-w-5"
      >
        <span
          className="relative grid min-w-3 justify-items-end text-[9px] leading-[9px] font-medium tabular-nums"
          style={{ width: `${String(count).length}ch` }}
        >
          <Icon aria-hidden className="size-3" />
          <span
            aria-hidden
            className="pointer-events-none absolute -right-0.5 -bottom-0.5 rounded-[2px] bg-(--agent-row-background) px-px shadow-[0_0_0_0.5px_var(--agent-row-background)]"
          >
            {count}
          </span>
        </span>
      </button>
    );
  });
}
