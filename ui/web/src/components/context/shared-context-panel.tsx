"use client";

import { ArrowLeft, ScanSearch } from "lucide-react";
import { FLEX, FLEX_1, FLEX_COL, ICON_SIZE_CLASS, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { useTranslations } from "next-intl";
import { useCallback, useRef, useState, type ReactNode } from "react";

import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { attachNativeTitlebar } from "@/components/app/bridge";
import { type CurrentInspectorProps, CurrentInspector, InspectorPanel } from "@/components/inspector/inspector-panel";
import { FileTree, HostFileTree } from "./file-tree";
import { ClosableFileTab, ContextTab, ContextTabs, fileName, PanelBar, PanelBarChrome } from "./panel-bar";
import { FixedDocumentPath, HostWorkspacePathBar, PathBar } from "./path-bar";
import { ToUserDocumentView } from "./to-user-document";
import { WorkspaceFileView } from "./workspace-file-view";
import { workspaceTabKey } from "@/lib/context/live-workspace-tab";
import { isOngoingTab, machineOf, useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { useLiveWorkspaceDocument, useOngoing, type useToUser } from "@/lib/context/use-to-user";
import { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import type { LiveInspectorMetadata } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { ApiError } from "@/lib/transport/api";
import { useFrozenChat, type LiveContinuationView } from "@/lib/transport/transport-context";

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
  const frozenChat = useFrozenChat();
  const { open: inspecting, toggle: toggleInspector } = useInspectorOpen();
  const ongoing = useOngoing(agentId);
  const activeFile = useWorkspaceFileStore((s) => s.activeFile);
  const maximized = useWorkspaceFileStore((s) => s.maximized) && !mobile;
  const isViewingFile = activeFile !== null && activeFile.agentId === agentId;
  const showingOngoing = isOngoingTab(activeFile, agentId);
  const shownDocument = showingOngoing ? ongoing : document;
  const documentKey = `${agentId}:${showingOngoing}`;
  const readingPositions = useRef(new Map<string, number>());
  const trackReadingPosition = useCallback((viewport: HTMLDivElement) => {
    viewport.scrollTop = readingPositions.current.get(documentKey) ?? 0;
    return () => {
      readingPositions.current.set(documentKey, viewport.scrollTop);
    };
  }, [documentKey]);
  // meiva:note
  // The tree browses another agent's workspace only for the conversation that chose it.
  const [workspaceChoice, setWorkspaceChoice] = useState<{ conversation: number; workspace: number } | null>(null);
  const workspaceAgentId = workspaceChoice?.conversation === agentId ? workspaceChoice.workspace : agentId;
  return (
    <ContextFrame mobile={mobile} onClose={onClose} inspecting={inspecting} onInspect={toggleInspector}>
      <PanelBar
        agentId={agentId}
        mobile={mobile}
        inspecting={inspecting}
        hasOngoing={!ongoing.isError && Boolean(ongoing.data?.content)}
        onInspect={mobile ? undefined : toggleInspector}
        onCollapse={onCollapse}
        onOpenSidebar={onOpenSidebar}
      />
      {inspecting || (maximized && !frozenChat) ? null : (
        <PathBar agentId={agentId} documentModifiedAt={shownDocument.data?.modified_at}
          ongoing={showingOngoing} readOnly={frozenChat} />
      )}
      <div className={cn(MIN_H_0, FLEX_1, FLEX)}>
        {maximized && !inspecting && !frozenChat ? (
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
              key={documentKey}
              agentId={agentId}
              document={shownDocument.data}
              failure={shownDocument.error}
              pending={shownDocument.isFetching}
              ongoing={showingOngoing}
              onViewportMount={trackReadingPosition}
            />
          )}
        </div>
      </div>
    </ContextFrame>
  );
}


export function CurrentSharedContextPanel({ metadata, conversation, mobile, onClose, onOpenSidebar, ongoing, inspecting, onDocument, onInspect, focusSection, onSectionFocused }: {
  metadata: LiveInspectorMetadata;
  conversation: Pick<LiveContinuationView, "agent" | "generation" | "readDocument" | "workspace" | "workspaceFile" | "workspaceTabs" | "closeWorkspaceTab" | "openWorkspaceFile">;
  mobile: boolean;
  onClose: () => void;
  onOpenSidebar?: () => void;
  ongoing: boolean;
  inspecting: boolean;
  onDocument: (ongoing: boolean) => void;
  onInspect: () => void;
} & Pick<CurrentInspectorProps, "focusSection" | "onSectionFocused">) {
  const t = useTranslations("toUser");
  const maximized = useWorkspaceFileStore((state) => state.maximized) && !mobile;
  const [browsing, setBrowsing] = useState(false);
  const operatorScope = `${conversation.agent}:${metadata.node}:${conversation.generation}`;
  const currentFile = conversation.workspaceFile;
  const openWorkspace = conversation.openWorkspaceFile;
  const workspace = conversation.workspace;
  const sharedContextAvailable = workspace !== undefined || conversation.readDocument !== undefined;
  const effectiveInspecting = inspecting || !sharedContextAvailable;
  const showFiles = currentFile === undefined && browsing;
  const showTree = !effectiveInspecting && (maximized || showFiles);
  const showDocument = (value: boolean) => {
    setBrowsing(false);
    openWorkspace?.(undefined);
    onDocument(value);
  };
  const kind = ongoing ? "ongoing" : "to-user";
  const sharedQuery = useLiveWorkspaceDocument(conversation, metadata.node, "to-user", sharedContextAvailable);
  const ongoingQuery = useLiveWorkspaceDocument(conversation, metadata.node, "ongoing", sharedContextAvailable);
  const docQuery = ongoing ? ongoingQuery : sharedQuery;
  const failure = docQuery.error;
  const rejected = failure instanceof ApiError && !failure.retryable;
  const document = rejected ? undefined : docQuery.data;
  const documentKey = `${operatorScope}:${kind}`;
  const readingPositions = useRef(new Map<string, number>());
  const trackReadingPosition = useCallback((viewport: HTMLDivElement) => {
    viewport.scrollTop = readingPositions.current.get(documentKey) ?? 0;
    return () => { readingPositions.current.set(documentKey, viewport.scrollTop); };
  }, [documentKey]);
  const sourceItemId = `host-doc:${conversation.agent}:${conversation.generation}:${kind}`;
  const choose: NonNullable<typeof openWorkspace> = (path, lines, source, via) => {
    setBrowsing(false);
    openWorkspace?.(path, lines, source, via);
  };
  return (
    <ContextFrame mobile={mobile} onClose={onClose} inspecting={effectiveInspecting} onInspect={sharedContextAvailable ? onInspect : undefined}>
      <PanelBarChrome
        mobile={mobile}
        inspecting={effectiveInspecting}
        onInspect={sharedContextAvailable && !mobile ? onInspect : undefined}
        onCollapse={onClose}
        onOpenSidebar={onOpenSidebar}
        maximized={maximized}
        onMaximize={() => useWorkspaceFileStore.getState().setMaximized(!maximized)}
        tabs={(
          <ContextTabs>
            <ContextTab selected={!showFiles && !currentFile && !ongoing} onSelect={() => showDocument(false)}>{t("filesSharedContext")}</ContextTab>
            <ContextTab selected={!showFiles && !currentFile && ongoing} onSelect={() => showDocument(true)}
              marker={ongoingQuery.data?.content?.trim() && !ongoingQuery.isError
                ? <span role="img" aria-label={t("ongoingPresent")} className="size-1.5 rounded-full bg-current opacity-60" /> : undefined}
            >{t("ongoing")}</ContextTab>
            {workspace && <ContextTab selected={showFiles} onSelect={() => {
              setBrowsing(true);
              openWorkspace?.(undefined);
            }}>{t("workspaceFiles")}</ContextTab>}
            {conversation.workspaceTabs?.map((file) => {
              const key = workspaceTabKey(file);
              let name = fileName(file.path.split("#", 1)[0]);
              try { name = decodeURIComponent(name); } catch { name = fileName(file.path); }
              return <ClosableFileTab key={key} path={file.path} name={name}
                selected={currentFile !== undefined && workspaceTabKey(currentFile) === key}
                onSelect={() => choose(file.path, file.lineRange, file.sourceItemId, file.via)}
                onClose={() => conversation.closeWorkspaceTab?.(file)} />;
            })}
          </ContextTabs>
        )}
      />
      {!effectiveInspecting && !maximized && !showFiles && (workspace && openWorkspace ? (
        <HostWorkspacePathBar key={JSON.stringify([operatorScope, currentFile?.path, kind])}
          workspace={workspace} scope={operatorScope} file={currentFile} ongoing={ongoing}
          documentModifiedAt={document?.modified_at} choose={choose} />
      ) : <FixedDocumentPath ongoing={ongoing} documentModifiedAt={document?.modified_at} />)}
      <div className={cn(MIN_H_0, MIN_W_0, FLEX_1, FLEX)}>
        {workspace && openWorkspace && (
          <div hidden={!showTree} className={cn(showTree && FLEX, MIN_H_0)}>
            <HostFileTree workspace={workspace} scope={operatorScope} visible={showTree} selected={currentFile?.path} choose={choose} />
          </div>
        )}
        {effectiveInspecting ? <CurrentInspector metadata={metadata} focusSection={focusSection} onSectionFocused={onSectionFocused} /> : (
          <div className={cn(MIN_W_0, MIN_H_0, FLEX_1, FLEX, FLEX_COL)}>
            {currentFile && workspace && openWorkspace ? <WorkspaceFileView
              key={JSON.stringify([operatorScope, currentFile])} target={currentFile}
              operator={{ workspace, scope: operatorScope, choose }} />
              : !showFiles && <ToUserDocumentView key={documentKey} agentId={null} ongoing={ongoing} document={document}
                failure={failure} pending={docQuery.isPending || docQuery.isFetching} onViewportMount={trackReadingPosition}
                operator={workspace && openWorkspace ? { workspace, scope: operatorScope, base: "", sourceItemId, replyReference: true } : undefined}
                onOpenFile={(path, lines) => choose(path, lines, sourceItemId)} />}
          </div>
        )}
      </div>
    </ContextFrame>
  );
}

function ContextFrame({ mobile, inspecting, onClose, onInspect, children }: {
  mobile: boolean;
  inspecting: boolean;
  onClose: () => void;
  onInspect?: () => void;
  children: ReactNode;
}) {
  const t = useTranslations("toUser");
  const tInspector = useTranslations("inspector");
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
        {onInspect ? (
          <SidebarIconButton
            label={tInspector(inspecting ? "closeInspector" : "openInspector")}
            aria-pressed={inspecting}
            onClick={onInspect}
            className={inspecting ? "bg-foreground/20 text-foreground" : undefined}
          >
            <ScanSearch aria-hidden className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
        ) : null}
      </header>}
      {children}
    </aside>
  );
}
