"use client";

import type { InspectorActivitySection } from "@/lib/state/store";

import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { LiveInspectorMetadata } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { useInspectorHours, useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { HARNESSES } from "@/lib/harness/harness";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { INSPECTOR_RETENTION_MS } from "@/lib/layout/switch-budget";

import { CostActivitySection, CurrentCostActivitySection } from "./inspector-cost-section";
import {
  ConfigurationSection,
  SchedulesSection,
} from "./inspector-live-sections";
import { ShellsSection, SubagentsSection } from "./background-tasks-section";
import { useApi } from "@/lib/transport/transport-context";

interface InspectorPanelProps {
  agentId: number;
}

function useInspectorScroll(agentId: number) {
  const scrollRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const viewport = scrollRef.current?.querySelector<HTMLDivElement>(
      '[data-slot="scroll-area-viewport"]',
    );
    if (viewport) viewport.scrollTop = 0;
  }, [agentId]);
  return scrollRef;
}

export function InspectorPanel({ agentId }: InspectorPanelProps) {
  const { open } = useInspectorOpen();
  const { inspectorHours: hours, setInspectorHours: setHours } = useInspectorHours();
  const client = useApi();
  const reader = client.frozenInspector;
  const agent = reader?.identity(agentId);
  const pin = reader?.manifestSha256();
  const scrollRef = useInspectorScroll(agentId);
  const queryClient = useQueryClient();
  const uuid = agent?.agent;
  const details = useQuery({
    queryKey: ["frozen-inspector", pin, uuid, agentId],
    queryFn: open && reader && pin && agent
      ? ({ signal }) => reader.read(agentId, signal)
      : skipToken,
    retry: false,
    gcTime: INSPECTOR_RETENTION_MS,
  });
  useEffect(() => {
    if (!open) {
      void queryClient.cancelQueries({ queryKey: ["frozen-inspector", pin, uuid, agentId], exact: true });
    }
  }, [agentId, open, pin, queryClient, uuid]);
  if (!open) return null;
  const snapshot = details.data;
  const effort = snapshot?.reasoning_effort;
  const readState = details.isError ? "failed" : details.isLoading ? "pending" : "ready";
  return (
    <aside className={cn("h-full w-full bg-background", FLEX, FLEX_COL, MIN_H_0)}>
      <ScrollArea ref={scrollRef} className={cn("text-[11.5px]", MIN_H_0, FLEX_1)}>
        <div className="space-y-3.5 px-4 py-3">
          <ConfigurationSection
            frozen
            machine={agent?.original_machine ?? agent?.host}
            harness={agent?.harness}
            inspect={{
              config_overlay: {
                llm_model: snapshot?.llm_model,
                ...(effort == null ? {} : { reasoning_effort: effort }),
              },
            }}
            pending={readState === "pending" && snapshot === undefined}
            failure={readState === "failed" ? {
              fetching: details.isFetching, retry: () => { void details.refetch(); },
            } : undefined}
          />
          <CostActivitySection frozen activity={snapshot?.activity} readState={readState} hours={hours} onHoursChange={setHours} />
        </div>
      </ScrollArea>
    </aside>
  );
}

export interface CurrentInspectorProps {
  metadata: LiveInspectorMetadata;
  focusSection?: InspectorActivitySection;
  onSectionFocused?: () => void;
}

export function CurrentInspector({ metadata, focusSection, onSectionFocused }: CurrentInspectorProps) {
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
        <SubagentsSection workers={metadata.subagents} />
        <SchedulesSection schedules={schedules} currentHost />
        <ConfigurationSection
          machine={metadata.node}
          harness={harness ?? metadata.harness}
          inspect={{ config_overlay: {
            llm_model: metadata.llm_model,
            ...(metadata.reasoning_effort === undefined ? {} : { reasoning_effort: metadata.reasoning_effort }),
          } }}
        />
        <CurrentCostActivitySection />
      </div>
    </ScrollArea>
  );
}
