"use client";

import type { ReactNode, Ref } from "react";

import { ScheduleList, ShellList } from "@/components/agents/activity-lists";
import { AgentHoverGroup } from "@/components/agents/agent-row";
import { DescendantTree } from "@/components/agents/descendant-tree";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid, LiveSchedule, LiveShell } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { ActivitySection } from "@/lib/state/store";

import { DOCK_BODY_MAX_HEIGHT_CLASS } from "./dock-panels";

function ActivityPanel({ activity, count, ref, children }: {
  activity: ActivitySection;
  count: number;
  ref?: Ref<HTMLElement>;
  children: ReactNode;
}) {
  const { title } = AGENT_ACTIVITIES[activity];
  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <section ref={ref} data-testid={`dock-panel-${activity}`} aria-label={title} tabIndex={-1} className="pb-1 outline-none">
        <div className={cn("items-center justify-between gap-2 px-3 pt-2 pb-1 text-xs font-medium text-muted-foreground", FLEX)}>
          <span>{title}</span>
          <span className="tabular-nums">{count}</span>
        </div>
        {children}
      </section>
    </ScrollArea>
  );
}

/** The background shells that an Agent started itself. */
export function ShellsDockPanel({ shells, ref }: {
  shells: readonly LiveShell[];
  ref?: Ref<HTMLElement>;
}) {
  return (
    <ActivityPanel ref={ref} activity="shells" count={shells.length}>
      <AgentHoverGroup>
        <ShellList shells={shells} details className="px-3" />
      </AgentHoverGroup>
    </ActivityPanel>
  );
}

/** The schedules that an Agent set itself. */
export function SchedulesDockPanel({ schedules, machine, harness, ref }: {
  schedules: readonly LiveSchedule[];
  /** Where they run. */
  machine?: string;
  harness?: string;
  ref?: Ref<HTMLElement>;
}) {
  return (
    <ActivityPanel ref={ref} activity="schedules" count={schedules.length}>
      <ScheduleList schedules={schedules} machine={machine} harness={harness} className="px-3" />
    </ActivityPanel>
  );
}

export function DescendantsDockPanel({ descendants, total, onSelectAgent, onShowActivity, ref }: {
  descendants: readonly DescendantNode[];
  total: number;
  onSelectAgent?: (agent: AgentUuid) => void;
  onShowActivity?: (agent: AgentUuid, section: ActivitySection) => void;
  ref?: Ref<HTMLElement>;
}) {
  return (
    <ActivityPanel ref={ref} activity="descendants" count={total}>
      {/* The tree's names and right column line up with the header above. */}
      <div className="px-0.5">
        <DescendantTree nodes={descendants} onSelect={onSelectAgent} onInspect={onShowActivity} />
      </div>
    </ActivityPanel>
  );
}
