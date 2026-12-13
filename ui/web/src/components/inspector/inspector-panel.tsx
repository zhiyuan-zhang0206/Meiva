"use client";

import { ArrowLeft, ScanSearch } from "lucide-react";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef } from "react";

import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { attachNativeTitlebar } from "@/components/app/bridge";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { useAgent } from "@/lib/agents/use-agents";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { AgentInspectStatistics, LiveInspectorMetadata } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { useInspectorHours, useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import {
  fetchWindowedInspect,
  inspectLiveQueryKey,
  inspectWindowedQueryKey,
} from "@/lib/inspector/inspector-queries";
import { HARNESSES } from "@/lib/harness/harness";
import { BAR_HEIGHT_CLASS, FLEX, FLEX_1, FLEX_COL, ICON_SIZE_CLASS, MIN_H_0 } from "@/lib/layout/layout";
import { INSPECTOR_RETENTION_MS } from "@/lib/layout/switch-budget";
import { useStore } from "@/lib/state/store";
import { useEventStream } from "@/lib/transport/useEventStream";

import {
  ContextSection,
  CostActivitySection,
  EmptyCostActivitySection,
} from "./inspector-cost-section";
import {
  ConfigurationSection,
  CurrentLivenessSection,
  LivenessSection,
  SchedulesSection,
} from "./inspector-live-sections";
import { ShellsSection, SubagentsSection } from "./background-tasks-section";
import { useApi, useFrozenChat } from "@/lib/transport/transport-context";

function matchesInspectWindow(
  data: AgentInspectStatistics | undefined,
  agentId: number,
  hours: number | null,
): data is AgentInspectStatistics {
  if (data?.agent_id !== agentId) return false;
  return (data.window_hours ?? null) === hours;
}

interface InspectorPanelProps {
  agentId: number;
  onWorkerNavigate?: () => void;
}

export function InspectorPanel(props: InspectorPanelProps) {
  return useFrozenChat() ? <FrozenInspectorPanel agentId={props.agentId} /> : <LiveInspectorPanel {...props} />;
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

function FrozenInspectorPanel({ agentId }: Pick<InspectorPanelProps, "agentId">) {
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
          <LivenessSection
            frozen
            created={snapshot?.spawned_at}
            machine={agent?.original_machine ?? agent?.owner}
            pending={readState === "pending" && snapshot === undefined}
            failure={readState === "failed" ? {
              fetching: details.isFetching, retry: () => { void details.refetch(); },
            } : undefined}
          />
          {agent && <ConfigurationSection harness={agent.harness} inspect={{
            config_overlay: { llm_model: snapshot?.llm_model, ...(effort == null ? {} : { reasoning_effort: effort }) },
          }} />}
          <CostActivitySection frozen activity={snapshot?.activity} readState={readState} hours={hours} onHoursChange={setHours} />
        </div>
      </ScrollArea>
    </aside>
  );
}

function LiveInspectorPanel({ agentId, onWorkerNavigate }: InspectorPanelProps) {
  const client = useApi();
  const t = useTranslations("inspector");
  const agent = useAgent(agentId).data;
  const harness = agent?.harness;
  const capabilities = agent?.capabilities;
  const { open } = useInspectorOpen();
  const { inspectorHours: hours, setInspectorHours: setHours } = useInspectorHours();
  const queryClient = useQueryClient();

  const liveQuery = useQuery({
    queryKey: inspectLiveQueryKey(agentId),
    queryFn: ({ signal }) => client.getAgentInspectLive(agentId, signal),
    enabled: open,
    retry: false,
    staleTime: 0,
    gcTime: INSPECTOR_RETENTION_MS,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: open ? 60_000 : false,
    refetchOnMount: "always",
  });
  const windowedQuery = useQuery({
    queryKey: inspectWindowedQueryKey(agentId, hours),
    queryFn: ({ signal }) => fetchWindowedInspect(client, agentId, hours, signal),
    enabled: open,
    retry: false,
    staleTime: 0,
    gcTime: INSPECTOR_RETENTION_MS,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: open ? 60_000 : false,
    refetchOnMount: "always",
  });
  const liveData =
    liveQuery.data?.agent_id === agentId ? liveQuery.data : undefined;
  const windowedData = matchesInspectWindow(windowedQuery.data, agentId, hours)
    ? windowedQuery.data
    : undefined;

  // meiva:note
  // The Cost + Activity section header owns the statistics refresh and its window picker. The refresh re-fires only the windowed statistics read; the picker re-scopes that same read and offers only cumulative-since-spawn (All), the last 5m, and the supported 1h / 24h / 7d windows. Neither control touches the current-state read, and a retention-clamped selection labels itself with the applied hours.
  // meiva:link ui/web/src/docs/frontend-components/inspector/queries-and-refresh.md
  const refreshCostActivity = useCallback(() => {
    void windowedQuery.refetch();
  }, [windowedQuery]);

  useEffect(() => {
    if (!open) {
      void queryClient.cancelQueries({ queryKey: inspectLiveQueryKey(agentId) });
      void queryClient.cancelQueries({ queryKey: ["agent-inspect", agentId] });
    }
  }, [agentId, open, queryClient]);

  const focusRequest = useStore((state) =>
    state.inspectorFocus?.agentId === agentId ? state.inspectorFocus : null,
  );
  const scrollRef = useInspectorScroll(agentId);

  useEffect(() => {
    if (!open || !focusRequest || useStore.getState().inspectorFocus !== focusRequest) return;
    const section = liveData && scrollRef.current?.querySelector<HTMLElement>(
      `[data-inspector-section="${focusRequest.section}"]`,
    );
    if (!section?.querySelector("li") && (liveQuery.isPending || liveQuery.fetchStatus !== "idle")) return;
    section?.focus({ preventScroll: true });
    section?.scrollIntoView({ block: "nearest" });
    const store = useStore.getState();
    if (store.inspectorFocus === focusRequest) store.setInspectorFocus(null);
  }, [focusRequest, open, liveData, liveQuery.isPending, liveQuery.fetchStatus, scrollRef]);

  const onConnectionEvent = useCallback(
    (event: { type: string }) => {
      if (open && event.type === "open") {
        void queryClient.invalidateQueries({ queryKey: inspectLiveQueryKey(agentId) });
      }
    },
    [agentId, open, queryClient],
  );
  // meiva:link ui/web/src/docs/frontend-components/inspector/queries-and-refresh.md
  useEventStream(() => undefined, onConnectionEvent);

  if (!open) return null;

  return (
    <aside className={cn("h-full w-full bg-background", FLEX, FLEX_COL, MIN_H_0)}>
      <ScrollArea ref={scrollRef} className={cn("text-[11.5px]", MIN_H_0, FLEX_1)}>
        <div className="px-4 py-3">
          <div className="space-y-3.5">
            {liveData && Object.values(AGENT_ACTIVITIES).map(({ section }) => {
              switch (section) {
                case "schedules": return <SchedulesSection key={section} inspect={liveData} />;
                case "shells": return <ShellsSection key={`${section}:${agentId}`} inspect={liveData} />;
                case "subagents": return <SubagentsSection key={section} inspect={liveData} onWorkerNavigate={onWorkerNavigate} />;
              }
            })}
            <LivenessSection
              inspect={liveData}
              pending={liveQuery.isPending}
              errorMessage={liveQuery.error instanceof Error ? liveQuery.error.message : t("noData")}
              fetching={liveQuery.isFetching}
              onRetry={() => void liveQuery.refetch()}
            />
            {liveData && <ConfigurationSection harness={harness} inspect={liveData} />}
            <ContextSection agentId={agentId} hasContextMeter={capabilities?.has_context_meter} />
            <CostActivitySection
              inspect={windowedData}
              failed={windowedQuery.error != null}
              pending={windowedQuery.isPending}
              hideSpinner={!liveData && liveQuery.isPending}
              hours={hours}
              onHoursChange={setHours}
              fetching={windowedQuery.isFetching}
              onRefresh={refreshCostActivity}
            />
          </div>
        </div>
      </ScrollArea>
    </aside>
  );
}

export function InspectorToggle({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  const t = useTranslations("inspector");
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing) return;
      const shortcut = event.altKey && event.shiftKey && !event.metaKey && !event.ctrlKey && event.code === "KeyI";
      if (shortcut || (open && event.key === "Escape")) {
        event.preventDefault();
        onToggle();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onToggle]);
  return (
    <SidebarIconButton
      label={t(open ? "closeInspector" : "openInspector")}
      aria-pressed={open}
      aria-keyshortcuts="Alt+Shift+I"
      onClick={onToggle}
      testid="inspector-toggle"
    >
      <ScanSearch aria-hidden className={ICON_SIZE_CLASS} />
    </SidebarIconButton>
  );
}

export function CurrentInspector({ metadata, mobile, onClose }: {
  metadata: LiveInspectorMetadata;
  mobile: boolean;
  onClose: () => void;
}) {
  const t = useTranslations("inspector");
  const tContext = useTranslations("toUser");
  const harness = HARNESSES.find((value) => value === metadata.harness);
  return (
    <aside
      aria-label={t("title")}
      className={cn(
        "relative w-full bg-background", FLEX, FLEX_COL, MIN_H_0,
        mobile
          ? "fixed inset-x-0 top-0 z-50 w-[var(--visual-viewport-width,100%)] h-[var(--visual-viewport-height,100dvh)] pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] pb-[var(--safe-area-bottom,env(safe-area-inset-bottom,0px))]"
          : "h-full",
      )}
    >
      <header
        ref={mobile ? attachNativeTitlebar : undefined}
        data-window-leading-header={mobile || undefined}
        className={cn(BAR_HEIGHT_CLASS, "shrink-0 items-center justify-between border-b px-3 text-xs", FLEX)}
      >
        {mobile ? (
          <SidebarIconButton label={tContext("backToMessages")} onClick={onClose} className={cn("items-center gap-2", FLEX)}>
            <ArrowLeft aria-hidden className={ICON_SIZE_CLASS} />{tContext("backToMessages")}
          </SidebarIconButton>
        ) : <span>{t("title")}</span>}
        <InspectorToggle open onToggle={onClose} />
      </header>
      <ScrollArea className={cn("text-[11.5px]", MIN_H_0, FLEX_1)}>
        <div className="space-y-3.5 px-4 py-3">
          <CurrentLivenessSection machine={metadata.node} created={metadata.spawned_at} />
          <ConfigurationSection harness={harness} inspect={{ config_overlay: {
            llm_model: metadata.llm_model,
            ...(metadata.reasoning_effort === undefined ? {} : { reasoning_effort: metadata.reasoning_effort }),
          } }} />
          <EmptyCostActivitySection />
        </div>
      </ScrollArea>
    </aside>
  );
}
