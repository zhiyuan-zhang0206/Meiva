"use client";

import { useQueryClient } from "@tanstack/react-query";
import { PanelLeft, Search, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useMemo, useState } from "react";

import { useApi } from "@/lib/transport/transport-context";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { AGENTS_QUERY_KEY, AGENT_DETAIL_QUERY_KEY, AGENT_DIRECTORY_QUERY_KEY } from "@/lib/fold/agents";
import { inspectLiveQueryKey } from "@/lib/inspector/inspector-queries";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { errMsg } from "@/lib/contracts/errors";
import { useSidebarCollapsed } from "@/lib/agents/sidebar";
import { useStore } from "@/lib/state/store";
import { useUserSettings } from "@/lib/state/use-user-settings";

import type { AgentRow, ConversationAddress, ManualUnreadCommand } from "@/lib/contracts/types";

import { SidebarBody } from "./body";
import { useSidebarDirectory } from "./directory";
import { SidebarFooter } from "./footer";
import { SidebarHeader } from "./header";
import { SearchOverlay } from "./search-overlay";
import { SidebarIconButton } from "./icon-button";
import { SpawnPopover } from "./spawn-popover";
import type { DesktopProps, MobileProps, Props } from "./types";
import { FLEX, FLEX_COL, ICON_SIZE_CLASS } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

export function AgentSidebar(props: Props) {
  const client = useApi();
  const t = useTranslations("agentRow");
  // R4 layer 4: one responsive mechanism — breakpoint + conditional render.
  // The desktop rail and the mobile drawer are mutually exclusive surfaces;
  // only the active one mounts (the old always-mounted pair hid the inactive
  // one with CSS media queries). Switch point preserved from the old CSS
  // `md` rule: the rail shows at >= 768px, the drawer below it.
  const { isNarrow } = useBreakpoint();
  const { collapsed: collapsedSetting, setCollapsed } = useSidebarCollapsed();
  // meiva:note
  // The rail stays mounted in inspector mode: the mode changes what the right
  // column shows, not whether the agent tree is reachable (user 2026-10-20,
  // reversing the earlier mode-hides-the-rail rule). `display.sidebar_collapsed`
  // remains the only thing that collapses it.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  const collapsed = collapsedSetting;
  const { settings } = useUserSettings();
  const showHiddenLiveAgents = useStore((s) => s.showHiddenLiveAgents);
  const live = props.liveAgents !== undefined;
  const showHidden = live ? showHiddenLiveAgents : settings["display.show_hidden_agents"] === true;
  const queryClient = useQueryClient();

  const activeId = useStore((s) => s.activeId);
  const setActiveId = useStore((s) => s.setActiveId);
  const mobileSidebarOpen = useStore((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useStore((s) => s.setMobileSidebarOpen);
  const searchQuery = useStore((s) => s.searchQuery);
  const setSearchQuery = useStore((s) => s.setSearchQuery);
  const showToast = useStore((s) => s.showToast);
  const [searchOpen, setSearchOpen] = useState(false);
  const openSearch = useCallback(() => setSearchOpen(true), []);
  const closeSearch = useCallback(() => setSearchOpen(false), []);

  const { agents, pendingActions, pendingSpawnCount } = props;

  const sidebarOpen = isNarrow ? mobileSidebarOpen : !collapsed;
  // meiva:note
  // Hidden cards are paged only while the preference is enabled and the sidebar is open.
  // Search runs its own directory query for an explicit label or ID.
  // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
  const directory = useSidebarDirectory(
    !live && showHidden && !props.isLoading && sidebarOpen,
    { displayToUser: false },
  );
  const pages = showHidden ? directory.data?.pages : undefined;
  const sidebarAgents = useMemo(() => {
    const cards = new Map<number, AgentRow>();
    for (const page of pages ?? []) {
      for (const agent of page.agents) cards.set(agent.agent_id, agent);
    }
    for (const agent of agents) cards.set(agent.agent_id, agent);
    return [...cards.values()];
  }, [agents, pages]);

  // Mobile: auto-close the drawer after selecting an agent.
  const selectAgent = useCallback(
    (id: ConversationAddress) => {
      setActiveId(id);
      setMobileSidebarOpen(false);
    },
    [setActiveId, setMobileSidebarOpen],
  );

  const updateManualUnread = useCallback(async (uuid: string, id: number, command: ManualUnreadCommand) => {
    try {
      const outcome = await client.writePublicationReadState(uuid, command, client.newOperationKey());
      if (outcome.state === "queued") return;
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: AGENT_DIRECTORY_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: [...AGENT_DETAIL_QUERY_KEY, id] }),
      ]);
    } catch {
      showToast(t(command.action === "mark" ? "markUnreadFailed" : "clearUnreadFailed"));
    }
  }, [client, queryClient, showToast, t]);

  const handleSelect = useCallback((agent: AgentRow) => {
    selectAgent(agent.agent_id);
    if (agent.agent_uuid && agent.manual_unread_revision != null) {
      void updateManualUnread(agent.agent_uuid, agent.agent_id, { action: "clear", observed_revision: agent.manual_unread_revision });
    }
  }, [selectAgent, updateManualUnread]);

  const markUnread = (uuid: string, id: number) => updateManualUnread(uuid, id, { action: "mark" });
  const { setOpen: setInspectorOpen } = useInspectorOpen();
  const onInspect: NonNullable<DesktopProps["onInspect"]> = (id, section) => {
    selectAgent(id);
    void queryClient.invalidateQueries({ queryKey: inspectLiveQueryKey(id) });
    useStore.getState().setInspectorFocus({ agentId: id, section });
    setInspectorOpen(true, id);
    props.onOpenInspector();
  };
  const inspectLiveActivity = props.onInspectLiveActivity;
  const onInspectLiveActivity: DesktopProps["onInspectLiveActivity"] = inspectLiveActivity && ((id, agent, section) => {
    selectAgent(id);
    inspectLiveActivity(agent, section);
  });
  const handleRename = (id: number, label: string) => {
    client
      .patchAgentLabel(id, label)
      .then(() => Promise.all([
        queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: AGENT_DIRECTORY_QUERY_KEY }),
      ]))
      .catch((err: unknown) => {
        // Rename is a user-initiated action — a silent console.error left the
        // user thinking the new label stuck (Task #1051).
        showToast(`Failed to rename agent: ${errMsg(err)}`);
      });
  };

  return (
    <>
      {!isNarrow ? (
      <DesktopSidebar
        agents={sidebarAgents}
        liveAgents={props.liveAgents}
        onSelectLive={selectAgent}
        onInspectLiveActivity={onInspectLiveActivity}
        ancestors={props.ancestors}
        directory={directory}
        activeId={activeId}
        onSelect={handleSelect}
        onMarkUnread={markUnread}
        onInspect={onInspect}
        onVisibility={props.onVisibility}
        onSpawn={props.onSpawn}
        onRestart={props.onRestart}
        onFork={props.onFork}
        onCompact={props.onCompact}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        isLoading={props.isLoading}
        onRename={handleRename}
        showHidden={showHidden}
        collapsed={collapsed}
        onToggleCollapsed={() => setCollapsed(!collapsedSetting)}
        onSearchOpen={openSearch}
      />
      ) : (
      <MobileSidebar
        agents={sidebarAgents}
        liveAgents={props.liveAgents}
        onSelectLive={selectAgent}
        onInspectLiveActivity={onInspectLiveActivity}
        ancestors={props.ancestors}
        directory={directory}
        activeId={activeId}
        onSelect={handleSelect}
        onMarkUnread={markUnread}
        onInspect={onInspect}
        onVisibility={props.onVisibility}
        onSpawn={props.onSpawn}
        onRestart={props.onRestart}
        onFork={props.onFork}
        onCompact={props.onCompact}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        isLoading={props.isLoading}
        onRename={handleRename}
        showHidden={showHidden}
        mobileOpen={mobileSidebarOpen}
        onMobileClose={() => setMobileSidebarOpen(false)}
        onSearchOpen={openSearch}
      />
      )}
      <SearchOverlay
        open={searchOpen}
        onClose={closeSearch}
        searchQuery={searchQuery}
        onSearchQueryChange={setSearchQuery}
        agents={sidebarAgents}
        liveAgents={props.liveAgents}
        onSelectLive={selectAgent}
        onSelect={handleSelect}
      />
    </>
  );
}


function DesktopSidebar(props: DesktopProps) {
  const t = useTranslations("sidebar");
  const { collapsed, onSearchOpen, onToggleCollapsed } = props;
  if (collapsed) return null;

  return (
    <aside
      // FLEX + FLEX_COL: this aside is the I6-class vertical chain's sidebar
      // member — display:flex (R4-PR3 regression, Task #1053: `hidden md:flex`
      // was removed and only flex-col survived, so the aside fell back to
      // block layout, the agent-list ScrollArea's flex-1/min-h-0 stopped
      // bounding, and the WHOLE aside — header, spawn/toolbar bars and the
      // fixed footer — scrolled together). overflow-x-hidden is a hard
      // backstop for the horizontal scrollbar. h-full +
      // w-full let react-resizable-panels own the outer column dimensions.
      className={cn("relative h-full w-full bg-sidebar overflow-x-hidden", FLEX, FLEX_COL)}
    >
      <SidebarHeader
        trailing={
          <>
            {/* Search in the header (not inline in the body) — opens the
                floating overlay, #723. */}
            <SidebarIconButton label={t("searchAgents")} onClick={onSearchOpen}>
              <Search className={ICON_SIZE_CLASS} />
            </SidebarIconButton>
            <SpawnPopover variant="icon" onSpawn={props.onSpawn} />
            <SidebarIconButton
              label={t("hideSidebar")}
              onClick={onToggleCollapsed}
              testid="sidebar-collapse"
            >
              <PanelLeft className={ICON_SIZE_CLASS} />
            </SidebarIconButton>
          </>
        }
      />
      <SidebarBody {...props} />
      <SidebarFooter />
    </aside>
  );
}


function MobileSidebar(props: MobileProps) {
  const t = useTranslations("sidebar");
  const { mobileOpen, onMobileClose, onSearchOpen } = props;
  if (!mobileOpen) return null;
  return (
    <div
      className={cn(
        "fixed inset-x-0 top-0 z-50 w-[var(--visual-viewport-width,100%)] h-[var(--visual-viewport-height,100dvh)] pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]",
        FLEX,
      )}
    >
      <div
        className="absolute inset-0 bg-black/40"
        onClick={onMobileClose}
        aria-hidden="true"
      />
      <aside className={cn("relative w-full bg-sidebar", FLEX, FLEX_COL)}>
        <SidebarHeader
          trailing={
            <>
              <SidebarIconButton label={t("searchAgents")} onClick={onSearchOpen}>
                <Search className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
              <SpawnPopover variant="icon" onSpawn={props.onSpawn} />
              <SidebarIconButton label={t("closeSidebar")} onClick={onMobileClose}>
                <X className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
            </>
          }
        />
        <SidebarBody {...props} />
        <SidebarFooter />
      </aside>
    </div>
  );
}


// meiva:note
// Collapsed means "I looked away — tell me nothing": no mini agent list, no status
// dots, no spinners. The one exception is the unresolved-alert count, which rides the
// restore button in HeaderBar instead of a badge in this rail: an unreviewed P0 must
// not be invisible for as long as the reader keeps the rail closed (user 2026-10-21).
// Every other opted-in signal still lives behind the deliberate pull of expanding.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md
