"use client";

import type { InspectorActivitySection } from "@/lib/state/store";

import { useEffect, useRef } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { AgentUuid, LiveInspectorMetadata } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { HARNESSES } from "@/lib/harness/harness";
import { FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

import { CurrentCostActivitySection } from "./inspector-cost-section";
import {
  ConfigurationSection,
  SchedulesSection,
} from "./inspector-live-sections";
import { ShellsSection, SubagentsSection } from "./background-tasks-section";

export interface CurrentInspectorProps {
  metadata: LiveInspectorMetadata;
  focusSection?: InspectorActivitySection;
  onSectionFocused?: () => void;
  onInspectSubagentActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}

export function CurrentInspector({ metadata, focusSection, onSectionFocused, onInspectSubagentActivity }: CurrentInspectorProps) {
  const harness = HARNESSES.find((value) => value === metadata.harness);
  const schedules = metadata.active_schedules?.map((schedule) => ({
    ...schedule, enabled: true, harness, machine: metadata.node,
  }));
  const { view } = useBrowser();
  const scrollRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!focusSection) return;
    const section = scrollRef.current?.querySelector<HTMLElement>(`[data-inspector-section="${focusSection}"]`);
    if (section) {
      section.focus({ preventScroll: true });
      view.scrollIntoView(section, "start");
    }
    onSectionFocused?.();
  }, [focusSection, onSectionFocused, view]);
  return (
    <ScrollArea viewportRef={scrollRef} data-testid="shared-inspector" className={cn("text-[11.5px]", MIN_H_0, FLEX_1)}>
      <div className="space-y-3.5 px-4 py-3">
        <ShellsSection shells={metadata.shells} />
        <SubagentsSection workers={metadata.subagents} onInspectActivity={onInspectSubagentActivity} />
        <SchedulesSection schedules={schedules} />
        <ConfigurationSection
          machine={metadata.node}
          harness={metadata.harness}
          model={metadata.llm_model}
          effort={metadata.reasoning_effort}
        />
        <CurrentCostActivitySection />
      </div>
    </ScrollArea>
  );
}
