"use client";

import type { InspectorActivitySection } from "@/lib/state/store";

import { useEffect, useRef } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { AgentUuid, LiveInspectorMetadata, LiveSchedule } from "@/lib/contracts/types";
import type { LiveContextUsage } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { formatTokens } from "@/lib/format/format-number";
import { HARNESSES } from "@/lib/harness/harness";
import { FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

import { CurrentCostActivitySection } from "./inspector-cost-section";
import { ContextMeter } from "./context-meter";
import {
  ConfigurationSection,
  SchedulesSection,
} from "./inspector-live-sections";
import { DescendantsSection, ShellsSection, useDescendants } from "./background-tasks-section";
import { Metric, Section } from "./inspector-section";
import { Gauge } from "lucide-react";
import { descendantName, ownedBy } from "@/lib/agents/descendants";

export interface CurrentInspectorProps {
  metadata: LiveInspectorMetadata;
  focusSection?: InspectorActivitySection;
  onSectionFocused?: () => void;
  onInspectDescendantActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}

export function CurrentInspector({ metadata, focusSection, onSectionFocused, onInspectDescendantActivity }: CurrentInspectorProps) {
  const harness = HARNESSES.find((value) => value === metadata.harness);
  const descendants = useDescendants(metadata.descendants);
  const asInspected = (schedule: LiveSchedule, machine: string, by: string | undefined) => ({
    ...schedule, enabled: true, harness: HARNESSES.find((value) => value === by), machine,
  });
  const schedules = metadata.active_schedules?.map((schedule) => asInspected(schedule, metadata.node, harness));
  const descendantSchedules = ownedBy(descendants, (node) => node.schedules).map(({ owner, items }) => ({
    owner: { key: owner.key, name: descendantName(owner) },
    schedules: items.map((schedule) => asInspected(schedule, owner.node ?? metadata.node, owner.harness)),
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
        <ShellsSection shells={metadata.shells} descendants={descendants} />
        <DescendantsSection
          descendants={descendants}
          total={metadata.active_descendants_count ?? 0}
          onInspectActivity={onInspectDescendantActivity}
        />
        <SchedulesSection schedules={schedules} below={descendantSchedules} />
        <ConfigurationSection
          machine={metadata.node}
          harness={metadata.harness}
          model={metadata.llm_model}
          effort={metadata.reasoning_effort}
        />
        <ContextSection usage={metadata.context_usage} />
        <CurrentCostActivitySection />
      </div>
    </ScrollArea>
  );
}

function ContextSection({ usage }: { readonly usage: LiveContextUsage | undefined }) {
  if (usage === undefined || usage.used_tokens <= 0) return null;
  const max = usage.window_tokens ?? 0;
  const hasWindow = max > 0;
  const percent = hasWindow
    ? `${((Math.min(usage.used_tokens, max) / max) * 100).toFixed(1)}%`
    : "—";
  return (
    <Section icon={<Gauge className="size-3" />} title="Context" badge={percent}>
      <div className="space-y-1.5">
        <div className="relative px-0.5 py-1">
          <ContextMeter
            contextTokens={usage.used_tokens}
            maxContextTokens={max}
            showText={!hasWindow}
          />
        </div>
        <div className="grid grid-cols-2 gap-1">
          <Metric
            label="Used / window"
            value={hasWindow
              ? `${formatTokens(usage.used_tokens)} / ${formatTokens(max)}`
              : formatTokens(usage.used_tokens)}
            valueTestId="inspector-context-used"
          />
        </div>
      </div>
    </Section>
  );
}
