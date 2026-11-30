"use client";

// The sidebar renders one live tree with minimal ancestry. Opening history
// mounts an independent, bounded directory page; selected conversations remain
// addressable by ID regardless of directory membership.

import { useQueryClient } from "@tanstack/react-query";
import { PanelLeft, Search, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useRef, useState } from "react";

import { useApi } from "@/lib/transport/transport-context";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { AGENTS_QUERY_KEY, AGENT_DIRECTORY_QUERY_KEY, AGENT_DETAIL_QUERY_KEY } from "@/lib/fold/agents";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { errMsg } from "@/lib/contracts/errors";
import { useSidebarCollapsed, useSidebarViewMode } from "@/lib/agents/sidebar";
import { useStore } from "@/lib/state/store";
import { useUserSettings } from "@/lib/state/use-user-settings";

import { SidebarBody } from "./body";
import { SidebarFooter } from "./footer";
import { SidebarHeader } from "./header";
import { SearchOverlay } from "./search-overlay";
import { SidebarIconButton } from "./icon-button";
import { SidebarSettingsPopover } from "./settings-popover";
import { SpawnPopover } from "./spawn-popover";
import type { DesktopProps, MobileProps, Props } from "./types";
import { FLEX, FLEX_COL, ICON_SIZE_CLASS } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

export function AgentSidebar(props: Props) {
  const client = useApi();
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
  const { viewMode, setViewMode } = useSidebarViewMode();
  // Show-terminated is a DB-backed user setting (display.show_terminated), the
  // single source of truth shared with the Display settings page — toggling
  // either place updates the same ["user-settings"] cache, so they stay in
  // lockstep across the sidebar and settings. Default false
  // (USER_SETTING_DEFAULTS); opaque non-boolean DB values remain opt-out.
  // This setting opens the bounded archive; live ancestry is a separate read.
  const { settings: userSettings, setSetting } = useUserSettings();
  const showTerminated = userSettings["display.show_terminated"] === true;
  const setShowTerminated = (v: boolean) => setSetting("display.show_terminated", v);
  const queryClient = useQueryClient();

  // -- Read UI state from the store --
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

  // Mobile: auto-close the drawer after selecting an agent.
  const handleSelect = useCallback(
    (id: number) => {
      setActiveId(id);
      setMobileSidebarOpen(false);
    },
    [setActiveId, setMobileSidebarOpen],
  );

  const { setOpen: setInspectorOpen } = useInspectorOpen();
  const onInspect: NonNullable<DesktopProps["onInspect"]> = (id, section) => {
    handleSelect(id);
    useStore.getState().setInspectorFocus(section);
    setInspectorOpen(true);
  };
  const t = useTranslations("agentRow");
  const pendingVisibility = useRef(new Set<number>());
  const onVisibility = async (id: number, visible: boolean) => {
    if (pendingVisibility.current.has(id)) return;
    pendingVisibility.current.add(id);
    try {
      const result = await client.patchAgentVisibility(id, visible);
      if (!result.supported) showToast(t("visibilityUnsupported"));
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: AGENT_DIRECTORY_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: [...AGENT_DETAIL_QUERY_KEY, id] }),
      ]);
    } catch (error) {
      showToast(t("visibilityFailed", { error: errMsg(error) }));
    } finally {
      pendingVisibility.current.delete(id);
    }
  };

  const handleRename = (id: number, label: string) => {
    client
      .patchAgentLabel(id, label)
      .then(() => queryClient.invalidateQueries({ queryKey: ["agents"] }))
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
        agents={agents}
        ancestors={props.ancestors}
        activeId={activeId}
        onSelect={handleSelect}
        onInspect={onInspect}
        onVisibility={onVisibility}
        onSpawn={props.onSpawn}
        onTerminate={props.onTerminate}
        onRestart={props.onRestart}
        onResurrect={props.onResurrect}
        onFork={props.onFork}
        onCompact={props.onCompact}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        isLoading={props.isLoading}
        onRename={handleRename}
        showTerminated={showTerminated}
        onToggleTerminated={() => setShowTerminated(!showTerminated)}
        collapsed={collapsed}
        onToggleCollapsed={() => setCollapsed(!collapsedSetting)}
        onSearchOpen={openSearch}
        setCollapsed={setCollapsed}
        viewMode={viewMode}
        onToggleViewMode={() => setViewMode(viewMode === "tree" ? "flat" : "tree")}
      />
      ) : (
      <MobileSidebar
        agents={agents}
        ancestors={props.ancestors}
        activeId={activeId}
        onSelect={handleSelect}
        onInspect={onInspect}
        onVisibility={onVisibility}
        onSpawn={props.onSpawn}
        onTerminate={props.onTerminate}
        onRestart={props.onRestart}
        onResurrect={props.onResurrect}
        onFork={props.onFork}
        onCompact={props.onCompact}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        isLoading={props.isLoading}
        onRename={handleRename}
        showTerminated={showTerminated}
        onToggleTerminated={() => setShowTerminated(!showTerminated)}
        viewMode={viewMode}
        onToggleViewMode={() => setViewMode(viewMode === "tree" ? "flat" : "tree")}
        mobileOpen={mobileSidebarOpen}
        onMobileClose={() => setMobileSidebarOpen(false)}
        onSearchOpen={openSearch}
      />
      )}
      {/* Search spans the live roster. The archive has its own server search. */}
      <SearchOverlay
        open={searchOpen}
        onClose={closeSearch}
        searchQuery={searchQuery}
        onSearchQueryChange={setSearchQuery}
        agents={agents}
        onSelect={handleSelect}
      />
    </>
  );
}

function DesktopSidebar(props: DesktopProps) {
  const t = useTranslations("sidebar");
  const { collapsed, onSearchOpen, onToggleCollapsed, viewMode, onToggleViewMode, showTerminated, onToggleTerminated } = props;
  if (collapsed) return null;

  return (
    <aside
      // FLEX + FLEX_COL: this aside is the I6-class vertical chain's sidebar
      // member — display:flex (R4-PR3 regression, Task #1053: `hidden md:flex`
      // was removed and only flex-col survived, so the aside fell back to
      // block layout, the agent-list ScrollArea's flex-1/min-h-0 stopped
      // bounding, and the WHOLE aside — header, spawn/toolbar bars and the
      // fixed footer — scrolled together). overflow-x-hidden is a hard
      // backstop: SidebarBody's own controls (spawn selects, sort buttons)
      // truncate to fit the available panel width, but this guarantees no
      // horizontal scrollbar can ever appear even if a control slips past that. h-full +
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
            <SidebarSettingsPopover
              viewMode={viewMode}
              onToggleViewMode={onToggleViewMode}
              showTerminated={showTerminated}
              onToggleTerminated={onToggleTerminated}
            />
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
      <SidebarFooter activeAgentId={props.activeId} />
    </aside>
  );
}


function MobileSidebar(props: MobileProps) {
  const t = useTranslations("sidebar");
  // meiva:note
  // The drawer keeps the same four controls as the rail: the body is a list, so
  // create and the display settings live in its header on every width. Without
  // this the drawer lost both when the body's spawn bar and toolbar went away.
  // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
  const { mobileOpen, onMobileClose, onSearchOpen, viewMode, onToggleViewMode, showTerminated, onToggleTerminated } = props;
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
              <SidebarSettingsPopover
                viewMode={viewMode}
                onToggleViewMode={onToggleViewMode}
                showTerminated={showTerminated}
                onToggleTerminated={onToggleTerminated}
              />
              <SpawnPopover variant="icon" onSpawn={props.onSpawn} />
              <SidebarIconButton label={t("closeSidebar")} onClick={onMobileClose}>
                <X className={ICON_SIZE_CLASS} />
              </SidebarIconButton>
            </>
          }
        />
        <SidebarBody {...props} />
        <SidebarFooter activeAgentId={props.activeId} />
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
