"use client";

import { Maximize2, Minimize2, PanelLeft, PanelRight, ScanSearch, X } from "lucide-react";
import type { ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { cn } from "@/lib/format/utils";
import { ScrollArea } from "@/components/ui/scroll-area";
import { COLUMN_TITLE_BAR_CLASS, FLEX, ICON_SIZE_CLASS, MIN_W_0 } from "@/lib/layout/layout";
import { FILES_SHARED_CONTEXT, HIDE_SHARED_CONTEXT } from "@/lib/shared-copy";

export function fileName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

const tabFrameClass = (active: boolean) => cn(
  "group h-7 shrink-0 items-center rounded-md text-[11px]",
  active ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  FLEX,
);

export function ClosableFileTab({ selected, name, path, onSelect, onClose }: {
  selected: boolean; name: string; path: string; onSelect: () => void; onClose: () => void;
}) {
  return (
    <div className={tabFrameClass(selected)}>
      <button type="button" role="tab" aria-selected={selected} onClick={onSelect} className={cn("h-full cursor-pointer items-center rounded-l-md pl-2 pr-1", MIN_W_0, FLEX)}>
        <span className="max-w-40 truncate" title={path}>{name}</span>
      </button>
      <SidebarIconButton label={`Close ${name}`} onClick={onClose}>
        <X aria-hidden className={ICON_SIZE_CLASS} />
      </SidebarIconButton>
    </div>
  );
}

export function ContextTabs({ children }: { children: ReactNode }) {
  return (
    <ScrollArea
      className={MIN_W_0}
      scrollbarClassName="data-[orientation=horizontal]:h-1 data-[orientation=horizontal]:p-0 data-[orientation=horizontal]:border-t-0"
      showVerticalScrollbar={false}
      showHorizontalScrollbar
    >
      <div role="tablist" aria-label={FILES_SHARED_CONTEXT} className={cn("w-max items-center gap-0.5 py-1", FLEX)}>
        {children}
      </div>
    </ScrollArea>
  );
}

export function ContextTab({ selected, onSelect, children }: {
  selected: boolean;
  onSelect: () => void;
  children: ReactNode;
}) {
  return (
    <button type="button" role="tab" aria-selected={selected} onClick={onSelect} className={cn(tabFrameClass(selected), "cursor-pointer px-2")}>
      <span className="whitespace-nowrap">{children}</span>
    </button>
  );
}

// meiva:note
// The panel's one bar, the height of the conversation's header bar so both rules meet in one line
// (the edges did not line up). Left: the files as tabs, the conversation's
// to-user document first and always there (it is the panel's home), then the workspace browser
// and each opened file, closable; or the inspector's title while it is on. Right: fill the page,
// the inspector, and collapsing the panel.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function PanelBarChrome({ mobile, inspecting, tabs, onInspect, onCollapse, onOpenSidebar, maximized, onMaximize }: {
  mobile: boolean;
  inspecting: boolean;
  tabs: ReactNode;
  onInspect?: () => void;
  onCollapse: () => void;
  onOpenSidebar?: () => void;
  maximized: boolean;
  onMaximize: () => void;
}) {
  return (
    <div
      ref={mobile ? undefined : attachNativeTitlebar}
      data-testid="panel-bar"
      data-window-leading-header={onOpenSidebar ? "" : undefined}
      className={cn("shrink-0 items-center gap-1 px-2", COLUMN_TITLE_BAR_CLASS, FLEX)}
    >
      {onOpenSidebar ? (
        <SidebarIconButton label="Show sidebar" onClick={onOpenSidebar} testid="sidebar-toggle">
          <PanelLeft aria-hidden className={ICON_SIZE_CLASS} />
        </SidebarIconButton>
      ) : null}
      {inspecting ? (
        <span className="px-1 text-[11px] text-muted-foreground">Inspector</span>
      ) : tabs}
      <div className={cn("ml-auto shrink-0 items-center gap-0.5", FLEX)}>
        {mobile || inspecting ? null : (
          <SidebarIconButton
            label={maximized ? "Back to the side panel" : "Fill the page"}
            aria-pressed={maximized}
            onClick={onMaximize}
          >
            {maximized ? <Minimize2 aria-hidden className={ICON_SIZE_CLASS} /> : <Maximize2 aria-hidden className={ICON_SIZE_CLASS} />}
          </SidebarIconButton>
        )}
        {onInspect ? (
          <SidebarIconButton
            testid="open-inspector"
            label={inspecting ? "Close inspector" : "Open inspector"}
            aria-pressed={inspecting}
            onClick={onInspect}
            className={inspecting ? "bg-foreground/20 text-foreground" : undefined}
          >
            <ScanSearch aria-hidden className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        ) : null}
        {mobile ? null : (
          <SidebarIconButton testid="context-panel-collapse" label={HIDE_SHARED_CONTEXT} onClick={onCollapse}>
            <PanelRight aria-hidden className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        )}
      </div>
    </div>
  );
}
