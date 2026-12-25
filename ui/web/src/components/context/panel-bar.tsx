"use client";

import { Folder, Maximize2, Minimize2, PanelLeft, PanelRight, ScanSearch, X } from "lucide-react";
import { useEffect, useRef, type ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { SidebarOpenButton } from "@/components/agent-sidebar/sidebar-open-button";
import { cn } from "@/lib/format/utils";
import { COLUMN_TITLE_BAR_CLASS, FLEX, ICON_SIZE_CLASS, MIN_W_0 } from "@/lib/layout/layout";
import { HIDE_SHARED_CONTEXT } from "@/lib/shared-copy";

export function fileName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

const tabFrameClass = (active: boolean) => cn(
  "group h-7 shrink-0 items-center rounded-md text-[11px]",
  active ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  FLEX,
);

function scrollTabIntoView(element: HTMLElement | null) {
  if (element && typeof element.scrollIntoView === "function") {
    element.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
}

export function ClosableFileTab({ selected, name, path, isDir, onSelect, onClose }: {
  selected: boolean; name: string; path: string; isDir?: boolean; onSelect: () => void; onClose: () => void;
}) {
  const tabRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (selected) scrollTabIntoView(tabRef.current);
  }, [selected]);
  return (
    <div className={tabFrameClass(selected)}>
      <button
        ref={tabRef}
        type="button"
        role="tab"
        aria-selected={selected}
        onClick={() => {
          if (selected) scrollTabIntoView(tabRef.current);
          onSelect();
        }}
        className={cn("h-full cursor-pointer scroll-mr-8 items-center gap-1 rounded-l-md pl-2 pr-1", MIN_W_0, FLEX)}
      >
        {isDir && <Folder aria-hidden className="size-3 shrink-0 opacity-70" />}
        <span className="max-w-40 truncate" title={path}>{name}</span>
      </button>
      <SidebarIconButton label={`Close ${name}`} onClick={onClose}>
        <X aria-hidden className={ICON_SIZE_CLASS} />
      </SidebarIconButton>
    </div>
  );
}

export function ContextTabs({ children }: { children: ReactNode }) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = scrollerRef.current;
    if (!el) return;
    const handleWheel = (event: WheelEvent) => {
      if (el.scrollWidth <= el.clientWidth) return;
      if (event.deltaY !== 0 && Math.abs(event.deltaY) > Math.abs(event.deltaX)) {
        el.scrollLeft += event.deltaY;
        event.preventDefault();
      }
    };
    el.addEventListener("wheel", handleWheel, { passive: false });
    return () => el.removeEventListener("wheel", handleWheel);
  }, []);
  return (
    <div
      ref={scrollerRef}
      data-testid="context-tabs-scroller"
      className={cn(
        "overflow-x-auto overscroll-x-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden",
        MIN_W_0,
      )}
    >
      <div role="tablist" aria-label="Workbench tabs" className={cn("w-max items-center gap-0.5 py-1", FLEX)}>
        {children}
      </div>
    </div>
  );
}

export function ContextTab({ selected, onSelect, children }: {
  selected: boolean;
  onSelect: () => void;
  children: ReactNode;
}) {
  const tabRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (selected) scrollTabIntoView(tabRef.current);
  }, [selected]);
  return (
    <button
      ref={tabRef}
      type="button"
      role="tab"
      aria-selected={selected}
      onClick={() => {
        if (selected) scrollTabIntoView(tabRef.current);
        onSelect();
      }}
      className={cn(tabFrameClass(selected), "cursor-pointer px-2")}
    >
      <span className="whitespace-nowrap">{children}</span>
    </button>
  );
}

// meiva:note
// The Workbench's single bar, matching the Conversation header bar's height so both rules meet in
// one line. Left: the files as tabs, the conversation's to-user document first and always there
// (it is the Workbench's home), then the workspace browser and each opened file, closable; or the
// Inspector's title while it is on. Right: fill the page, the Inspector toggle, and collapsing the
// Workbench.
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
        <SidebarOpenButton label="Show sidebar" onClick={onOpenSidebar} testid="sidebar-toggle">
          <PanelLeft aria-hidden className={ICON_SIZE_CLASS} />
        </SidebarOpenButton>
      ) : null}
      {inspecting ? (
        <span className="px-1 text-[11px] text-muted-foreground">Inspector</span>
      ) : tabs}
      <div className={cn("ml-auto shrink-0 items-center gap-0.5", FLEX)}>
        {mobile || inspecting ? null : (
          <SidebarIconButton
            label={maximized ? "Back to Workbench" : "Fill the page"}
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
