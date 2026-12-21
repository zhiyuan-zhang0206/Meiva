"use client";

import { PanelLeft, Plus, Search, X } from "lucide-react";
import { useCallback, useState } from "react";

import { useBreakpoint } from "@/lib/layout/breakpoint";
import { useStore } from "@/lib/state/store";

import type { ConversationAddress } from "@/lib/contracts/types";

import { SidebarBody } from "./body";
import { SidebarFooter } from "./footer";
import { SidebarHeader } from "./header";
import { SearchOverlay } from "./search-overlay";
import { SidebarIconButton } from "./icon-button";
import type { DesktopProps, MobileProps, Props } from "./types";
import { FLEX, FLEX_COL, ICON_SIZE_CLASS } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { SEARCH_AGENTS } from "@/lib/shared-copy";

export function AgentSidebar(props: Props) {
  // R4 layer 4: one responsive mechanism — breakpoint + conditional render.
  // The desktop rail and the mobile drawer are mutually exclusive surfaces;
  // only the active one mounts. The rail shows at >= 768px, the drawer below it.
  const { isNarrow } = useBreakpoint();
  const showHidden = useStore((s) => s.showHiddenLiveAgents);

  const activeId = useStore((s) => s.activeId);
  const setActiveId = useStore((s) => s.setActiveId);
  const creatingAgent = useStore((s) => s.creatingAgent);
  const setCreatingAgent = useStore((s) => s.setCreatingAgent);
  const mobileSidebarOpen = useStore((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useStore((s) => s.setMobileSidebarOpen);
  const searchQuery = useStore((s) => s.searchQuery);
  const setSearchQuery = useStore((s) => s.setSearchQuery);
  const [searchOpen, setSearchOpen] = useState(false);
  const openSearch = useCallback(() => setSearchOpen(true), []);
  const closeSearch = useCallback(() => setSearchOpen(false), []);

  const openCreate = useCallback(() => {
    setCreatingAgent(true);
    setMobileSidebarOpen(false);
  }, [setCreatingAgent, setMobileSidebarOpen]);

  // Mobile: auto-close the drawer after selecting an agent.
  const selectAgent = useCallback(
    (id: ConversationAddress) => {
      setActiveId(id);
      setMobileSidebarOpen(false);
    },
    [setActiveId, setMobileSidebarOpen],
  );

  const inspectLiveActivity = props.onInspectLiveActivity;
  const onInspectLiveActivity: DesktopProps["onInspectLiveActivity"] = inspectLiveActivity && ((id, agent, section) => {
    selectAgent(id);
    inspectLiveActivity(agent, section);
  });

  const inner = {
    liveAgents: props.liveAgents,
    activeId: creatingAgent ? null : activeId,
    onSelectLive: selectAgent,
    onInspectLiveActivity,
    isLoading: props.isLoading,
    showHidden,
    onSearchOpen: openSearch,
    onCreateOpen: openCreate,
  };

  return (
    <>
      {!isNarrow ? (
        <DesktopSidebar {...inner} onCollapse={props.onCollapse} />
      ) : (
        <MobileSidebar
          {...inner}
          mobileOpen={mobileSidebarOpen}
          onMobileClose={() => setMobileSidebarOpen(false)}
        />
      )}
      <SearchOverlay
        open={searchOpen}
        onClose={closeSearch}
        searchQuery={searchQuery}
        onSearchQueryChange={setSearchQuery}
        liveAgents={props.liveAgents}
        onSelectLive={selectAgent}
      />
    </>
  );
}


function DesktopSidebar(props: DesktopProps) {
  const { onSearchOpen, onCreateOpen, onCollapse } = props;

  return (
    <aside
      // FLEX + FLEX_COL: this aside is the I6-class vertical chain's sidebar
      // member — display:flex (regression: `hidden md:flex`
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
                floating overlay. */}
            <SidebarIconButton label={SEARCH_AGENTS} onClick={onSearchOpen}>
              <Search className={ICON_SIZE_CLASS} />
            </SidebarIconButton>
            <SidebarIconButton label="New agent" onClick={onCreateOpen} testid="sidebar-create">
              <Plus aria-hidden className={ICON_SIZE_CLASS} />
            </SidebarIconButton>
            {onCollapse ? (
              <SidebarIconButton
                label="Hide sidebar"
                onClick={onCollapse}
                testid="sidebar-collapse"
              >
                <PanelLeft aria-hidden className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
            ) : null}
          </>
        }
      />
      <SidebarBody {...props} />
      <SidebarFooter />
    </aside>
  );
}


function MobileSidebar(props: MobileProps) {
  const { mobileOpen, onMobileClose, onSearchOpen, onCreateOpen } = props;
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
              <SidebarIconButton label={SEARCH_AGENTS} onClick={onSearchOpen}>
                <Search className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
              <SidebarIconButton label="New agent" onClick={onCreateOpen} testid="sidebar-create">
                <Plus aria-hidden className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
              <SidebarIconButton label={"Close sidebar"} onClick={onMobileClose}>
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
