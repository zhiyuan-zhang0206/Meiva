"use client";

import { useRouter } from "next/navigation";
import { useCallback, useMemo, useState } from "react";

import { ViewportAnomalyDiagnostic } from "@/components/shell/viewport-anomaly-diagnostic";

import { AgentSidebar } from "@/components/agent-sidebar";
import { SharedContextPanel } from "@/components/context/shared-context-panel";
import { Composer } from "@/components/conversation/composer";
import { UploadButton } from "@/components/conversation/upload-button";
import { HeaderBar } from "@/components/shell/header-bar";
import { FocusReporter } from "@/lib/focus/focus-reporter";
import { AgentEventStreamProvider } from "@/lib/transport/useEventStream";
import { TimelineView } from "@/components/timeline";
import { useAgent, useAgents } from "@/lib/agents/use-agents";
import { useSidebarCollapsed } from "@/lib/agents/sidebar";
import { useContextPanelOpen } from "@/lib/context/context-panel-open";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { useTokenUsage } from "@/lib/inspector/use-token-usage";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { alertsSignal, useFiringAlerts } from "@/lib/notifications/use-firing-alerts";
import { useStore } from "@/lib/state/store";
import { useUserSettings } from "@/lib/state/use-user-settings";
import {
  useRuntimeTimeline,
  useRuntimeTimelineCapability,
  useRuntimeTimelinePool,
  useRuntimeTimelinePoolStream,
  useRuntimeTimelinePrewarm,
} from "@/lib/timeline/use-runtime-timeline";
import { useTimeline } from "@/lib/timeline/use-timeline";
import { useTimelineStore } from "@/lib/timeline/timeline-store";
import { HomePageView } from "./home-view";

// meiva:note
// This route is the home page's composition root: every read the surface needs is taken here,
// once, and handed down as a value. The surface (`home-view.tsx`) therefore renders from its
// props alone, and a test drives it by passing the values and the children it wants to watch
// instead of replacing a module. Keep hook reads here; keep anything that decides what the
// surface shows out of this function.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export default function HomePage() {
  const { bfcacheId } = useRouter();
  return <HomePageRoot bfcacheId={bfcacheId} />;
}

export function HomePageRoot({ bfcacheId }: { bfcacheId: string }) {
  const agentId = useStore((state) => state.activeId);
  const pool = useRuntimeTimelinePool();
  const capability = useRuntimeTimelineCapability(agentId);
  const selectedAgent = useAgent(agentId);
  const [v2StreamLatched, setV2StreamLatched] = useState(() => (pool?.size ?? 0) > 0);
  if (capability.data === "v2" && !v2StreamLatched) {
    setV2StreamLatched(true);
  }
  const [hasResolvedRoute, setHasResolvedRoute] = useState(() => (pool?.size ?? 0) > 0);
  if (capability.data !== undefined && !hasResolvedRoute) {
    setHasResolvedRoute(true);
  }
  const streamReady =
    agentId === null || hasResolvedRoute || capability.data !== undefined;
  const timeline = v2StreamLatched || capability.data === "v2";
  const pinnedHiddenId =
    timeline && selectedAgent.data?.display_to_user === false ? agentId : null;
  return (
    <AgentEventStreamProvider
      enabled={streamReady}
      timeline={timeline}
      visible={timeline}
      pinnedAgentId={pinnedHiddenId}
    >
      <ViewportAnomalyDiagnostic />
      <FocusReporter />
      <HomePageWiring bfcacheId={bfcacheId} capability={capability} timelineStreamActive={timeline} />
    </AgentEventStreamProvider>
  );
}

// meiva:note
// The wiring sits under <AgentEventStreamProvider>: the timeline, token usage and pending-message
// reads subscribe to the active agent's event stream, and a provider cannot supply a read its own
// component makes.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
function HomePageWiring({
  bfcacheId,
  capability,
  timelineStreamActive,
}: {
  bfcacheId: string;
  capability: ReturnType<typeof useRuntimeTimelineCapability>;
  timelineStreamActive: boolean;
}) {
  const showToast = useStore((state) => state.showToast);
  const focusComposer = useStore((state) => state.focusComposer);
  const composerFocusToken = useStore((state) => state.composerFocusToken);
  const setMobileSidebarOpen = useStore((state) => state.setMobileSidebarOpen);
  const liveAnchorAt = useTimelineStore((state) => state.liveAnchorAt);
  const showError = useCallback((msg: string) => showToast(msg), [showToast]);
  const breakpoint = useBreakpoint();
  const sidebar = useSidebarCollapsed();
  const agents = useAgents(showError);
  const inspector = useInspectorOpen();
  const settings = useUserSettings();
  const [contextPanelOpen, setContextPanelOpen] = useContextPanelOpen();
  const alerts = useFiringAlerts();
  useRuntimeTimelinePoolStream(timelineStreamActive);
  const activeAgentVisible = agents.activeAgent?.display_to_user !== false;
  const legacy = useTimeline(
    capability.data === "legacy" ? agents.activeId : null,
    showError, agents.activeAgent?.status, agents.activeAgent?.harness, capability.data === "legacy",
  );
  const runtime = useRuntimeTimeline(
    capability.data === "v2" ? agents.activeId : null,
    { isVisible: activeAgentVisible, showError },
  );
  const timeline = capability.data === "v2" ? runtime : capability.data === "legacy" || agents.activeId === null ? legacy : {
    ...legacy,
    isLoading: capability.isPending,
    isFetching: capability.isFetching,
    error: capability.error,
    retryTimeline: () => { void capability.refetch(); },
  };
  useRuntimeTimelinePrewarm({
    enabled: agents.activeId !== null && timeline.sourceReady,
    roster: agents.agents,
    requireLiveSse: timelineStreamActive,
  });
  // meiva:note
  // Populates `useTimelineStore` token-usage fields read by InspectorPanel's Context section.
  // meiva:link ui/web/src/docs/frontend-components/inspector/section-details/section-details.md
  useTokenUsage(agents.activeId, showError);
  const store = useMemo(
    () => ({ focusComposer, composerFocusToken, setMobileSidebarOpen }),
    [focusComposer, composerFocusToken, setMobileSidebarOpen],
  );
  const timelineStore = useMemo(
    () => ({ liveAnchorAt }),
    [liveAnchorAt],
  );
  const contextPanel = useMemo(
    () => ({ open: contextPanelOpen, setOpen: setContextPanelOpen }),
    [contextPanelOpen, setContextPanelOpen],
  );
  return (
    <HomePageView
      showError={showError}
      store={store}
      breakpoint={breakpoint}
      sidebar={sidebar}
      agents={agents}
      inspector={inspector}
      settings={settings}
      timeline={timeline}
      timelineStore={timelineStore}
      bfcacheId={bfcacheId}
      alerts={alertsSignal(alerts.data)}
      contextPanel={contextPanel}
      AgentSidebar={AgentSidebar}
      ContextPanel={SharedContextPanel}
      HeaderBar={HeaderBar}
      TimelineView={TimelineView}
      Composer={Composer}
      UploadButton={UploadButton}
    />
  );
}
