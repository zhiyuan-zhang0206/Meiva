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
import { useFrozenChat, useLiveChatView } from "@/lib/transport/transport-context";
import { AgentEventStreamProvider } from "@/lib/transport/useEventStream";
import { TimelineView } from "@/components/timeline";
import { useAgent, useAgents, useArchivedConversationId } from "@/lib/agents/use-agents";
import { useSidebarCollapsed } from "@/lib/agents/sidebar";
import { useContextPanelOpen } from "@/lib/context/context-panel-open";
import { legacyConversationId, type AgentRow, type ConversationAddress } from "@/lib/contracts/types";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { useTokenUsage } from "@/lib/inspector/use-token-usage";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { alertsSignal, useFiringAlerts } from "@/lib/notifications/use-firing-alerts";
import { PresentedAgentContext } from "@/lib/state/presented-agent";
import { useStore } from "@/lib/state/store";
import { useUserSettings } from "@/lib/state/use-user-settings";
import {
  useRuntimeTimeline,
  useRuntimeTimelinePool,
  useRuntimeTimelinePoolStream,
  useRuntimeTimelinePrewarm,
} from "@/lib/timeline/use-runtime-timeline";
import { HomePageView } from "./home-view";
import { useConversationAgent } from "./use-conversation-agent";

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
  const frozenChat = useFrozenChat();
  const live = useLiveChatView();
  const selectedId = useStore((state) => state.activeId);
  const pool = useRuntimeTimelinePool();
  const archiveId = useArchivedConversationId(selectedId);
  const agentId = useConversationAgent(archiveId, pool);
  const agent = useAgent(agentId).data;
  const pinnedHiddenId = agent?.display_to_user === false ? agentId : null;
  const frozenAgentId = useMemo(() => {
    if (!frozenChat || selectedId === null) return null;
    const numeric = legacyConversationId(selectedId);
    if (numeric !== null) return numeric;
    const matched = live?.agents.find((row) => row.agent === selectedId);
    if (matched?.alias == null) return null;
    const parsed = Number(matched.alias);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }, [frozenChat, selectedId, live?.agents]);
  const presentedAgentId = frozenChat ? frozenAgentId : agentId;
  return (
    <AgentEventStreamProvider timeline visible pinnedAgentId={pinnedHiddenId} presentedAgentId={agentId}>
      <ViewportAnomalyDiagnostic />
      <FocusReporter presentedAgentId={presentedAgentId} />
      <PresentedAgentContext value={agentId}>
        <HomePageWiring
          bfcacheId={bfcacheId}
          agentId={agentId}
          agent={agent}
          selectedAddress={selectedId}
          switchingConversation={agentId !== archiveId}
        />
      </PresentedAgentContext>
    </AgentEventStreamProvider>
  );
}

// meiva:note
// The wiring sits under <AgentEventStreamProvider>: the timeline, token usage and pending-message
// reads subscribe to the active agent's event stream, and a provider cannot supply a read its own
// component makes.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
function HomePageWiring({ bfcacheId, agentId, agent, selectedAddress, switchingConversation }: {
  bfcacheId: string;
  agentId: number | null;
  agent: AgentRow | undefined;
  selectedAddress: ConversationAddress | null;
  switchingConversation: boolean;
}) {
  const frozenChat = useFrozenChat();
  const showToast = useStore((state) => state.showToast);
  const focusComposer = useStore((state) => state.focusComposer);
  const composerFocusToken = useStore((state) => state.composerFocusToken);
  const setMobileSidebarOpen = useStore((state) => state.setMobileSidebarOpen);
  const showError = useCallback((msg: string) => showToast(msg), [showToast]);
  const breakpoint = useBreakpoint();
  const sidebar = useSidebarCollapsed();
  const live = useLiveChatView();
  const agents = useAgents(showError, live?.agents);
  const liveAgents = live?.agents.filter((row) => !agents.agents.some((archived) =>
    archived.agent_uuid === row.agent && String(archived.agent_id) === row.alias));
  const inspector = useInspectorOpen();
  const settings = useUserSettings();
  const [contextPanelOpen, setContextPanelOpen] = useContextPanelOpen();
  const alerts = useFiringAlerts();
  useRuntimeTimelinePoolStream(true);
  const timeline = useRuntimeTimeline(agentId, {
    isVisible: agent?.display_to_user !== false,
    showError,
  });
  useRuntimeTimelinePrewarm({
    enabled: agentId !== null && (timeline.sourceReady || timeline.prewarming),
    roster: agents.agents,
    requireLiveSse: true,
  });
  useTokenUsage(frozenChat ? null : agentId, showError);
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
      agents={{ ...agents, activeId: agentId, activeAgent: agent }}
      switchingConversation={switchingConversation}
      continuation={live?.continuation}
      selectedAddress={selectedAddress}
      liveAgents={liveAgents}
      liveRoster={live ?? undefined}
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
