"use client";

import { ArrowLeft, ScanSearch } from "lucide-react";
import { FLEX, FLEX_1, FLEX_COL, ICON_SIZE_CLASS, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";

import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { attachNativeTitlebar } from "@/components/app/bridge";
import { InspectorPanel } from "@/components/inspector/inspector-panel";
import { FileTree } from "./file-tree";
import { PanelBar } from "./panel-bar";
import { PathBar } from "./path-bar";
import { ToUserDocumentView } from "./to-user-document";
import { WorkspaceFileView } from "./workspace-file-view";
import { isOngoingTab, machineOf, useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { useOngoing, type useToUser } from "@/lib/context/use-to-user";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { cn } from "@/lib/format/utils";

// meiva:note
// The right panel is a file viewer (user rulings 2026-11-20 / 2026-11-21): one bar of tabs and
// controls aligned with the conversation's header, then the file picker — a path bar in the side
// panel, a tree on the left once the viewer fills the page — then the file on show, or the
// inspector while that mode is on.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function SharedContextPanel({ agentId, document, mobile, onClose, onCollapse, onOpenSidebar }: {
  agentId: number;
  document: ReturnType<typeof useToUser>;
  mobile: boolean;
  onClose: () => void;
  onCollapse?: () => void;
  onOpenSidebar?: () => void;
}) {
  const t = useTranslations("toUser");
  const tInspector = useTranslations("inspector");
  const { open: inspectorOpen, setOpen: setInspectorOpen } = useInspectorOpen();
  const ongoing = useOngoing(agentId);
  const activeFile = useWorkspaceFileStore((s) => s.activeFile);
  const maximized = useWorkspaceFileStore((s) => s.maximized) && !mobile;
  const isViewingFile = activeFile !== null && activeFile.agentId === agentId;
  const inspecting = inspectorOpen && !isViewingFile;
  const closeInspector = useEffectEvent(() => setInspectorOpen(false));
  const requestedInspectorClose = useRef(false);
  useEffect(() => {
    if (!isViewingFile) {
      requestedInspectorClose.current = false;
    } else if (inspectorOpen && !requestedInspectorClose.current) {
      requestedInspectorClose.current = true;
      closeInspector();
    }
  }, [isViewingFile, inspectorOpen]);
  const showingOngoing = isOngoingTab(activeFile, agentId);
  const shownDocument = showingOngoing ? ongoing : document;
  const documentScroll = useRef<HTMLDivElement>(null);
  const readingPosition = useRef(0);
  const toggleInspection = () => {
    if (isViewingFile) {
      useWorkspaceFileStore.getState().home();
    } else if (!inspecting) {
      readingPosition.current = documentScroll.current?.scrollTop ?? 0;
    }
    setInspectorOpen(!inspecting);
  };
  useEffect(() => {
    if (!inspecting && documentScroll.current) documentScroll.current.scrollTop = readingPosition.current;
  }, [inspecting]);
  // meiva:note
  // The tree browses another agent's workspace only for the conversation that chose it.
  const [workspaceChoice, setWorkspaceChoice] = useState<{ conversation: number; workspace: number } | null>(null);
  const workspaceAgentId = workspaceChoice?.conversation === agentId ? workspaceChoice.workspace : agentId;
  return (
    <aside
      className={cn(
        "relative w-full bg-background",
        FLEX,
        MIN_H_0,
        FLEX_COL,
        mobile
          ? "fixed inset-x-0 top-0 z-50 w-[var(--visual-viewport-width,100%)] h-[var(--visual-viewport-height,100dvh)] pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] pb-[var(--safe-area-bottom,env(safe-area-inset-bottom,0px))]"
          : "h-full",
      )}
      aria-label={t("title")}
    >
      {mobile && <header ref={attachNativeTitlebar} data-window-leading-header className={cn("h-11 shrink-0 items-center justify-between border-b px-3 text-xs", FLEX)}>
        <SidebarIconButton label={t("backToMessages")} onClick={onClose} className={cn("items-center gap-2", FLEX)}>
          <ArrowLeft aria-hidden className={ICON_SIZE_CLASS} />{t("backToMessages")}
        </SidebarIconButton>
        <SidebarIconButton
          label={tInspector(inspecting ? "closeInspector" : "openInspector")}
          aria-pressed={inspecting}
          onClick={toggleInspection}
          className={inspecting ? "bg-foreground/20 text-foreground" : undefined}
        >
          <ScanSearch aria-hidden className={ICON_SIZE_CLASS} />
        </SidebarIconButton>
      </header>}
      <PanelBar
        agentId={agentId}
        mobile={mobile}
        inspecting={inspecting}
        hasOngoing={!ongoing.isError && Boolean(ongoing.data?.content)}
        onInspect={mobile ? undefined : toggleInspection}
        onCollapse={onCollapse}
        onDismissPreview={mobile ? onClose : onCollapse}
        onOpenSidebar={onOpenSidebar}
      />
      {inspecting || maximized ? null : <PathBar agentId={agentId} documentModifiedAt={shownDocument.data?.modified_at} ongoing={showingOngoing} />}
      <div className={cn(MIN_H_0, FLEX_1, FLEX)}>
        {maximized && !inspecting ? (
          <FileTree
            agentId={agentId}
            workspaceAgentId={workspaceAgentId}
            onWorkspaceChange={(workspace) => setWorkspaceChoice({ conversation: agentId, workspace })}
          />
        ) : null}
        <div className={cn(MIN_W_0, MIN_H_0, FLEX_1, FLEX, FLEX_COL)}>
          {inspecting ? (
            <div data-testid="shared-inspector" data-agent-id={agentId} className={cn(MIN_H_0, FLEX_1, FLEX)}>
              <InspectorPanel
                agentId={agentId}
                onWorkerNavigate={mobile ? onClose : maximized
                  ? () => useWorkspaceFileStore.getState().setMaximized(false)
                  : undefined}
              />
            </div>
          ) : isViewingFile && !showingOngoing ? (
            <WorkspaceFileView key={`${agentId}:${machineOf(activeFile)}:${activeFile.path}:${activeFile.lineRange ?? ""}`} agentId={agentId} target={activeFile} />
          ) : (
            <ToUserDocumentView
              key={`${agentId}:${showingOngoing}`}
              agentId={agentId}
              document={shownDocument.data}
              failure={shownDocument.error}
              pending={shownDocument.isFetching}
              ongoing={showingOngoing}
              viewportRef={documentScroll}
            />
          )}
        </div>
      </div>
    </aside>
  );
}
