"use client";

import { useRouter } from "next/navigation";
import { useCallback, useMemo } from "react";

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
  useRuntimeTimelinePoolStream,
  useRuntimeTimelinePrewarm,
} from "@/lib/timeline/use-runtime-timeline";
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
  const selectedAgent = useAgent(agentId);
  const pinnedHiddenId = selectedAgent.data?.display_to_user === false ? agentId : null;
  return (
    <AgentEventStreamProvider timeline visible pinnedAgentId={pinnedHiddenId}>
      <ViewportAnomalyDiagnostic />
      <FocusReporter />
      <HomePageWiring bfcacheId={bfcacheId} />
    </AgentEventStreamProvider>
  );
}

// meiva:note
// The wiring sits under <AgentEventStreamProvider>: the timeline, token usage and pending-message
// reads subscribe to the active agent's event stream, and a provider cannot supply a read its own
// component makes.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
function HomePageWiring({ bfcacheId }: { bfcacheId: string }) {
  const showToast = useStore((state) => state.showToast);
  const focusComposer = useStore((state) => state.focusComposer);
  const composerFocusToken = useStore((state) => state.composerFocusToken);
  const setMobileSidebarOpen = useStore((state) => state.setMobileSidebarOpen);
  const showError = useCallback((msg: string) => showToast(msg), [showToast]);
  const breakpoint = useBreakpoint();
  const sidebar = useSidebarCollapsed();
  const agents = useAgents(showError);
  const inspector = useInspectorOpen();
  const settings = useUserSettings();
  const [contextPanelOpen, setContextPanelOpen] = useContextPanelOpen();
  const alerts = useFiringAlerts();
  useRuntimeTimelinePoolStream(true);
  const timeline = useRuntimeTimeline(agents.activeId, {
    isVisible: agents.activeAgent?.display_to_user !== false,
    showError,
  });
  useRuntimeTimelinePrewarm({
    enabled: agents.activeId !== null && (timeline.sourceReady || timeline.prewarming),
    roster: agents.agents,
    requireLiveSse: true,
  });
  useTokenUsage(agents.activeId, showError);
  const store = useMemo(
    () => ({ focusComposer, composerFocusToken, setMobileSidebarOpen }),
    [focusComposer, composerFocusToken, setMobileSidebarOpen],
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
