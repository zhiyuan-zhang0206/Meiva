"use client";

import { useRouter } from "next/navigation";
import { useCallback, useMemo } from "react";

import { AgentSidebar } from "@/components/agent-sidebar";
import { Composer } from "@/components/conversation/composer";
import { UploadButton } from "@/components/conversation/upload-button";
import { NewAgentView } from "@/components/new-agent";
import { HeaderBar } from "@/components/shell/header-bar";
import { useShowHiddenAgents } from "@/lib/agents/show-hidden";
import { FocusReporter } from "@/lib/focus/focus-reporter";
import type { AgentUuid } from "@/lib/contracts/types";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { TimelineView } from "@/components/timeline";
import { useConversationSelection } from "@/lib/agents/use-conversation-selection";
import { useContextPanelOpen } from "@/lib/context/context-panel-open";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { useSidebarOpen } from "@/lib/layout/sidebar-open";
import { useStore } from "@/lib/state/store";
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
  const live = useLiveChatView();
  const selectedId = useStore((state) => state.activeId);
  const presentedAgentId = useMemo(() => {
    if (selectedId === null) return null;
    if (typeof selectedId === "number") return selectedId;
    const matched = live?.agents.find((row) => row.agent === selectedId);
    if (matched?.alias == null) return null;
    const parsed = Number(matched.alias);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }, [selectedId, live?.agents]);
  return (
    <>
      <FocusReporter presentedAgentId={presentedAgentId} />
      <HomePageWiring bfcacheId={bfcacheId} selectedAddress={selectedId} />
    </>
  );
}

function HomePageWiring({ bfcacheId, selectedAddress }: {
  bfcacheId: string;
  selectedAddress: ReturnType<typeof useStore.getState>["activeId"];
}) {
  const focusComposer = useStore((state) => state.focusComposer);
  const composerFocusToken = useStore((state) => state.composerFocusToken);
  const setMobileSidebarOpen = useStore((state) => state.setMobileSidebarOpen);
  const [showHiddenLiveAgents] = useShowHiddenAgents();
  const creatingAgent = useStore((state) => state.creatingAgent);
  const setActiveId = useStore((state) => state.setActiveId);
  const selectAgent = useCallback((agent: AgentUuid) => {
    setActiveId(agent);
    setMobileSidebarOpen(false);
  }, [setActiveId, setMobileSidebarOpen]);
  const breakpoint = useBreakpoint();
  const live = useLiveChatView();
  useConversationSelection(live?.agents);
  const [sidebarOpen, setSidebarOpen] = useSidebarOpen();
  const [contextPanelOpen, setContextPanelOpen] = useContextPanelOpen();
  const store = useMemo(
    () => ({ focusComposer, composerFocusToken, setMobileSidebarOpen, showHiddenLiveAgents, selectAgent, creatingAgent, setActiveId }),
    [focusComposer, composerFocusToken, setMobileSidebarOpen, showHiddenLiveAgents, selectAgent, creatingAgent, setActiveId],
  );
  const sidebar = useMemo(
    () => ({ open: sidebarOpen, setOpen: setSidebarOpen }),
    [sidebarOpen, setSidebarOpen],
  );
  const contextPanel = useMemo(
    () => ({ open: contextPanelOpen, setOpen: setContextPanelOpen }),
    [contextPanelOpen, setContextPanelOpen],
  );
  return (
    <HomePageView
      store={store}
      breakpoint={breakpoint}
      continuation={live?.continuation}
      selectedAddress={selectedAddress}
      liveAgents={live?.agents}
      liveRoster={live ?? undefined}
      refreshRoster={live?.refreshRoster}
      bfcacheId={bfcacheId}
      sidebar={sidebar}
      contextPanel={contextPanel}
      AgentSidebar={AgentSidebar}
      HeaderBar={HeaderBar}
      NewAgentView={NewAgentView}
      TimelineView={TimelineView}
      Composer={Composer}
      UploadButton={UploadButton}
    />
  );
}
