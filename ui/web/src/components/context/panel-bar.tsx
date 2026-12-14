"use client";

import { Maximize2, Minimize2, PanelLeft, PanelRight, ScanSearch, X } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { isOngoingTab, machineOf, ongoingTab, sameFile, useWorkspaceFileStore, type WorkspaceFileTarget } from "@/lib/context/workspace-file-store";
import { cn } from "@/lib/format/utils";
import { ScrollArea } from "@/components/ui/scroll-area";
import { COLUMN_TITLE_BAR_CLASS, FLEX, ICON_SIZE_CLASS, MIN_W_0 } from "@/lib/layout/layout";

const EMPTY: WorkspaceFileTarget[] = [];

export function fileName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

const tabClass = (active: boolean) => cn(
  "group h-7 shrink-0 items-center gap-1 rounded-md px-2 text-[11px]",
  active ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  FLEX,
);

// meiva:note
// The panel's one bar, the height of the conversation's header bar so both rules meet in one line
// (user report 2026-11-21: the edges did not line up). Left: the files as tabs, the conversation's
// to-user document first and always there (it is the panel's home), then each opened file,
// closable; or the inspector's title while it is on. Right: fill the page, the inspector, and
// collapsing the panel. Selecting a tab is a history entry like opening a file; Back and Forward
// are the browser's.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function PanelBar({ agentId, mobile, inspecting, hasOngoing = false, onInspect, onCollapse, onOpenSidebar }: {
  agentId: number;
  mobile: boolean;
  inspecting: boolean;
  hasOngoing?: boolean;
  onInspect?: () => void;
  onCollapse?: () => void;
  onOpenSidebar?: () => void;
}) {
  const t = useTranslations("toUser");
  const tabs = useWorkspaceFileStore((s) => s.tabs[agentId] ?? EMPTY);
  const activeFile = useWorkspaceFileStore((s) => s.activeFile);
  const maximized = useWorkspaceFileStore((s) => s.maximized);
  const { selectTab, closeTab, setMaximized } = useWorkspaceFileStore.getState();
  const shownFile = activeFile?.agentId === agentId ? activeFile : null;
  const ongoing = ongoingTab(agentId);
  const showingOngoing = isOngoingTab(shownFile, agentId);
  return (
    <PanelBarChrome mobile={mobile} inspecting={inspecting} onInspect={onInspect}
      onCollapse={onCollapse} onOpenSidebar={onOpenSidebar}
      maximized={maximized} onMaximize={() => setMaximized(!maximized)}
      tabs={(
        <ContextTabs>
            <ContextTab selected={shownFile === null} onSelect={() => selectTab(null)}>{t("filesSharedContext")}</ContextTab>
            <ContextTab selected={showingOngoing} onSelect={() => selectTab(ongoing)} marker={hasOngoing
              ? <span role="img" aria-label={t("ongoingPresent")} className="size-1.5 rounded-full bg-current opacity-60" />
              : undefined}
            >
              {t("ongoing")}
            </ContextTab>
            {tabs.map((tab) => {
              const active = !showingOngoing && sameFile(shownFile, tab);
              const name = fileName(tab.path);
              return (
                <ClosableFileTab key={`${machineOf(tab)}:${tab.path}`} selected={active} name={name} path={tab.path}
                  onSelect={() => selectTab(tab)} onClose={() => closeTab(tab)} />
              );
            })}
        </ContextTabs>
      )}
    />
  );
}

export function ClosableFileTab({ selected, name, path, onSelect, onClose }: {
  selected: boolean; name: string; path: string; onSelect: () => void; onClose: () => void;
}) {
  const t = useTranslations("toUser");
  return (
    <div className={cn(tabClass(selected), "pr-0")}>
      <button type="button" role="tab" aria-selected={selected} onClick={onSelect} className={cn("items-center self-stretch", MIN_W_0, FLEX)}>
        <span className="max-w-40 truncate" title={path}>{name}</span>
      </button>
      <SidebarIconButton label={t("filesClose", { name })} onClick={onClose}>
        <X aria-hidden className={ICON_SIZE_CLASS} />
      </SidebarIconButton>
    </div>
  );
}

export function ContextTabs({ children }: { children: ReactNode }) {
  const t = useTranslations("toUser");
  return (
    <ScrollArea className={MIN_W_0} showVerticalScrollbar={false} showHorizontalScrollbar>
      <div role="tablist" aria-label={t("filesSharedContext")} className={cn("w-max items-center gap-0.5", FLEX)}>
        {children}
      </div>
    </ScrollArea>
  );
}

export function ContextTab({ selected, onSelect, children, marker }: {
  selected: boolean;
  onSelect: () => void;
  children: ReactNode;
  marker?: ReactNode;
}) {
  return (
    <button type="button" role="tab" aria-selected={selected} onClick={onSelect} className={tabClass(selected)}>
      <span className="whitespace-nowrap">{children}</span>
      {marker}
    </button>
  );
}

export function PanelBarChrome({ mobile, inspecting, tabs, onInspect, onCollapse, onOpenSidebar, maximized, onMaximize }: {
  mobile: boolean;
  inspecting: boolean;
  tabs: ReactNode;
  onInspect?: () => void;
  onCollapse?: () => void;
  onOpenSidebar?: () => void;
  maximized?: boolean;
  onMaximize?: () => void;
}) {
  const tNav = useTranslations("nav");
  const t = useTranslations("toUser");
  const tInspector = useTranslations("inspector");
  return (
    <div
      ref={mobile ? undefined : attachNativeTitlebar}
      data-testid="panel-bar"
      data-window-leading-header={onOpenSidebar ? "" : undefined}
      className={cn("shrink-0 items-center gap-1 px-2", COLUMN_TITLE_BAR_CLASS, FLEX)}
    >
      {onOpenSidebar ? (
        <SidebarIconButton label={tNav("openSidebar")} onClick={onOpenSidebar}>
          <PanelLeft aria-hidden className={ICON_SIZE_CLASS} />
        </SidebarIconButton>
      ) : null}
      {inspecting ? (
        <span className="px-1 text-[11px] text-muted-foreground">{tInspector("title")}</span>
      ) : tabs}
      <div className={cn("ml-auto shrink-0 items-center gap-0.5", FLEX)}>
        {mobile || inspecting || !onMaximize ? null : (
          <SidebarIconButton
            label={t(maximized ? "filesRestore" : "filesMaximize")}
            aria-pressed={maximized}
            onClick={onMaximize}
          >
            {maximized ? <Minimize2 aria-hidden className={ICON_SIZE_CLASS} /> : <Maximize2 aria-hidden className={ICON_SIZE_CLASS} />}
          </SidebarIconButton>
        )}
        {onInspect ? (
          <SidebarIconButton
            testid="open-inspector"
            label={tInspector(inspecting ? "closeInspector" : "openInspector")}
            aria-pressed={inspecting}
            onClick={onInspect}
            className={inspecting ? "bg-foreground/20 text-foreground" : undefined}
          >
            <ScanSearch aria-hidden className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        ) : null}
        {onCollapse && !mobile ? (
          <SidebarIconButton testid="context-panel-collapse" label={t("hideContextPanel")} onClick={onCollapse}>
            <PanelRight aria-hidden className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        ) : null}
      </div>
    </div>
  );
}
