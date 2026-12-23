"use client";

import { ArrowLeft, ScanSearch } from "lucide-react";
import { BAR_HEIGHT_CLASS, FLEX, FLEX_1, FLEX_COL, ICON_SIZE_CLASS, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";

import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { attachNativeTitlebar } from "@/components/app/bridge";
import { type CurrentInspectorProps, CurrentInspector } from "@/components/inspector/inspector-panel";
import { HostFileTree } from "./file-tree";
import { ClosableFileTab, ContextTab, ContextTabs, fileName, PanelBarChrome } from "./panel-bar";
import { FixedDocumentPath, HostWorkspacePathBar } from "./path-bar";
import { ToUserDocumentView } from "./to-user-document";
import { WorkspaceFileView } from "./workspace-file-view";
import {
  clampFileTreeWidth,
  FILE_TREE_MAX_WIDTH,
  FILE_TREE_MIN_WIDTH,
  useFileTreeWidth,
} from "@/lib/context/file-tree-width";
import { workspaceTabKey } from "@/lib/context/live-workspace-tab";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { liveWorkspaceQueryKey, useLiveWorkspaceDocument } from "@/lib/context/use-to-user";
import { useWatchFile } from "@/lib/context/watched-files";
import type { LiveInspectorMetadata } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { ApiError } from "@/lib/transport/api";
import type { LiveContinuationView } from "@/lib/transport/transport-context";
import { FILES_SHARED_CONTEXT } from "@/lib/shared-copy";

const RESIZE_STEP_PX = 16;

// meiva:note
// The right panel is an Antigravity-style file viewer: one bar of tabs and controls aligned with
// the conversation's header, a unified address/info bar beneath it, then the file preview on the
// left and a resizable workspace file tree on the right: open on Files, folded away while a file or
// document is on show until the path bar's toggle opens it (a right-side drawer on mobile).
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function CurrentSharedContextPanel({ metadata, conversation, mobile, onClose, onOpenSidebar, inspecting, onDocument, onInspect, focusSection, onSectionFocused, onInspectDescendantActivity }: {
  metadata: LiveInspectorMetadata;
  conversation: Pick<LiveContinuationView, "agent" | "readDocument" | "workspace" | "workspaceFile" | "workspaceTabs" | "closeWorkspaceTab" | "openWorkspaceFile">;
  mobile: boolean;
  onClose: () => void;
  onOpenSidebar?: () => void;
  inspecting: boolean;
  onDocument: () => void;
  onInspect: () => void;
} & Pick<CurrentInspectorProps, "focusSection" | "onSectionFocused" | "onInspectDescendantActivity">) {
  const maximized = useWorkspaceFileStore((state) => state.maximized) && !mobile;
  const userScope = `${conversation.agent}:${metadata.node}`;
  const [browsingScopes, setBrowsingScopes] = useState<ReadonlySet<string>>(() => new Set());
  const [storedTreeWidth, setStoredTreeWidth] = useFileTreeWidth();
  const [draggingWidth, setDraggingWidth] = useState<number | null>(null);
  const splitContainerRef = useRef<HTMLDivElement>(null);
  const treeWrapperRef = useRef<HTMLDivElement>(null);
  const dragCleanupRef = useRef<(() => void) | null>(null);
  useEffect(() => () => dragCleanupRef.current?.(), []);

  const browsing = browsingScopes.has(userScope);
  const setBrowsing = (value: boolean) => {
    setBrowsingScopes((previous) => {
      if (previous.has(userScope) === value) return previous;
      const next = new Set(previous);
      if (value) next.add(userScope);
      else next.delete(userScope);
      return next;
    });
  };
  const currentFile = conversation.workspaceFile;
  const openWorkspace = conversation.openWorkspaceFile;
  const workspace = conversation.workspace;
  const sharedContextAvailable = workspace !== undefined || conversation.readDocument !== undefined;
  const effectiveInspecting = inspecting || !sharedContextAvailable;
  const showFiles = currentFile === undefined && browsing;
  const treeAvailable = Boolean(workspace && openWorkspace && !effectiveInspecting && (showFiles || currentFile !== undefined || maximized));
  // The tree is open by default on Files only. The toggle flips that for what is on show, and
  // anything else put on show starts from the default again.
  const view = currentFile ? `${userScope}:${workspaceTabKey(currentFile)}` : `${userScope}:${showFiles ? "files" : "document"}`;
  const [tree, setTree] = useState({ view, toggled: false });
  if (tree.view !== view) setTree({ view, toggled: false });
  const treeToggled = tree.view === view && tree.toggled;
  // A phone's Files tab has nothing but the tree.
  const treeVisible = treeAvailable && ((mobile && showFiles) || showFiles !== treeToggled);
  const activeTreeWidth = draggingWidth ?? storedTreeWidth;

  const startResize = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    dragCleanupRef.current?.();
    const containerWidth = splitContainerRef.current?.getBoundingClientRect().width ?? 0;
    const measuredTreeWidth = treeWrapperRef.current?.getBoundingClientRect().width ?? 0;
    const startX = event.clientX;
    const startWidth = measuredTreeWidth > 0 ? measuredTreeWidth : storedTreeWidth;
    let latestWidth = clampFileTreeWidth(startWidth, containerWidth);
    const pointerId = event.pointerId;
    const handle = event.currentTarget;
    try {
      handle.setPointerCapture(pointerId);
    } catch {
      // Synthetic or detached pointers may not support capture.
    }
    setDraggingWidth(latestWidth);

    const onMove = (moveEvent: PointerEvent) => {
      if (moveEvent.pointerId !== pointerId) return;
      latestWidth = clampFileTreeWidth(startWidth + (startX - moveEvent.clientX), containerWidth);
      setDraggingWidth(latestWidth);
    };
    const cleanup = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      try {
        handle.releasePointerCapture(pointerId);
      } catch {
        // Capture may already have been released.
      }
      dragCleanupRef.current = null;
    };
    const onUp = (upEvent: PointerEvent) => {
      if (upEvent.pointerId !== pointerId) return;
      cleanup();
      setDraggingWidth(null);
      setStoredTreeWidth(latestWidth);
    };
    const onCancel = (cancelEvent: PointerEvent) => {
      if (cancelEvent.pointerId !== pointerId) return;
      cleanup();
      setDraggingWidth(null);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
    dragCleanupRef.current = cleanup;
  };

  const handleResizeKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const containerWidth = splitContainerRef.current?.getBoundingClientRect().width ?? 0;
    let next: number | undefined;
    if (event.key === "ArrowLeft") next = activeTreeWidth + RESIZE_STEP_PX;
    else if (event.key === "ArrowRight") next = activeTreeWidth - RESIZE_STEP_PX;
    else if (event.key === "Home") next = FILE_TREE_MIN_WIDTH;
    else if (event.key === "End") next = FILE_TREE_MAX_WIDTH;
    if (next === undefined) return;
    event.preventDefault();
    setStoredTreeWidth(clampFileTreeWidth(next, containerWidth));
  };

  const toggleTree = () => setTree({ view, toggled: !treeToggled });
  const showDocument = () => {
    setBrowsing(false);
    openWorkspace?.(undefined);
    onDocument();
  };
  const kind = "to-user";
  const docQuery = useLiveWorkspaceDocument(conversation, metadata.node, kind, sharedContextAvailable);
  const failure = docQuery.error;
  const rejected = failure instanceof ApiError && !failure.retryable;
  const document = rejected ? undefined : docQuery.data;
  const documentKey = `${userScope}:${kind}`;
  const readingPositions = useRef(new Map<string, number>());
  const trackReadingPosition = useCallback((viewport: HTMLDivElement) => {
    viewport.scrollTop = readingPositions.current.get(documentKey) ?? 0;
    return () => { readingPositions.current.set(documentKey, viewport.scrollTop); };
  }, [documentKey]);
  useWatchFile(
    userScope,
    !effectiveInspecting && currentFile === undefined && !showFiles && docQuery.isFetched ? { document: kind } : undefined,
    [...liveWorkspaceQueryKey(conversation.agent, metadata.node), kind],
  );
  const sourceItemId = `host-doc:${conversation.agent}:0:${kind}`;
  // Preserve browsing intent per agent scope so closing the last file tab opened from Files returns to Files.
  const choose: NonNullable<typeof openWorkspace> = (path, lines, source, via) => {
    // Picking the file already on show folds the tree away too.
    if (path) setTree({ view, toggled: false });
    openWorkspace?.(path, lines, source, via);
  };
  return (
    <ContextFrame mobile={mobile} onClose={onClose} inspecting={effectiveInspecting} onInspect={sharedContextAvailable ? onInspect : undefined}>
      <PanelBarChrome
        mobile={mobile}
        inspecting={effectiveInspecting}
        onInspect={sharedContextAvailable && !mobile ? onInspect : undefined}
        onCollapse={onClose}
        onOpenSidebar={maximized ? onOpenSidebar : undefined}
        maximized={maximized}
        onMaximize={() => useWorkspaceFileStore.getState().setMaximized(!maximized)}
        tabs={(
          <ContextTabs>
            <ContextTab selected={!showFiles && !currentFile} onSelect={showDocument}>{FILES_SHARED_CONTEXT}</ContextTab>
            {workspace && <ContextTab selected={showFiles} onSelect={() => {
              setBrowsing(true);
              openWorkspace?.(undefined);
            }}>Files</ContextTab>}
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
      {!effectiveInspecting && (workspace && openWorkspace ? (
        <HostWorkspacePathBar
          key={JSON.stringify([userScope, currentFile?.path, currentFile?.sourceItemId, showFiles, kind])}
          workspace={workspace}
          scope={userScope}
          file={currentFile}
          browsingRoot={showFiles}
          documentModifiedAt={document?.modified_at}
          choose={choose}
          treeVisible={treeVisible}
          onToggleTree={treeAvailable && !(mobile && showFiles) ? toggleTree : undefined}
          onRefreshDocument={!showFiles && !currentFile ? () => docQuery.refetch() : undefined}
        />
      ) : <FixedDocumentPath documentModifiedAt={document?.modified_at} />)}
      <div ref={splitContainerRef} className={cn("relative", MIN_H_0, MIN_W_0, FLEX_1, FLEX)}>
        {effectiveInspecting ? (
          <CurrentInspector metadata={metadata} focusSection={focusSection} onSectionFocused={onSectionFocused} onInspectDescendantActivity={onInspectDescendantActivity} />
        ) : (
          <>
            {!(mobile && showFiles) && (
              <div className={cn(MIN_W_0, MIN_H_0, FLEX_1, FLEX, FLEX_COL)}>
                {currentFile && workspace && openWorkspace ? <WorkspaceFileView
                  key={JSON.stringify([userScope, currentFile])} target={currentFile}
                  user={{ workspace, scope: userScope, choose }} />
                  : showFiles ? (
                    <div
                      data-testid="files-empty-state"
                      className={cn("items-center justify-center px-8 py-20 text-center text-[13px] text-muted-foreground", FLEX, FLEX_1)}
                    >
                      Select a file to preview
                    </div>
                  ) : <ToUserDocumentView key={documentKey} document={document}
                    failure={failure} pending={docQuery.isPending || docQuery.isFetching} onViewportMount={trackReadingPosition}
                    user={workspace && openWorkspace ? { workspace, scope: userScope, base: "", sourceItemId, replyReference: true } : undefined}
                    onOpenFile={(path, lines) => choose(path, lines, sourceItemId)} />}
              </div>
            )}
            {mobile && !showFiles && treeVisible && (
              <button
                type="button"
                aria-label="Close file tree"
                onClick={toggleTree}
                className="absolute inset-0 z-20 bg-background/60"
              />
            )}
          </>
        )}
        {workspace && openWorkspace && !mobile && treeVisible && (
          // WAI-ARIA window splitter widget: focusable separator supports pointer drag and arrow keys.
          // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize file tree"
            aria-valuemin={FILE_TREE_MIN_WIDTH}
            aria-valuemax={FILE_TREE_MAX_WIDTH}
            aria-valuenow={activeTreeWidth}
            data-testid="file-tree-resizer"
            data-dragging={draggingWidth !== null ? "true" : undefined}
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
            tabIndex={0}
            onPointerDown={startResize}
            onKeyDown={handleResizeKeyDown}
            className={cn(
              "relative z-10 w-0 shrink-0 cursor-col-resize select-none touch-none focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              "before:absolute before:inset-y-0 before:-left-1 before:w-2",
              "after:absolute after:inset-y-0 after:left-0 after:w-px after:bg-transparent after:transition-colors hover:after:bg-primary/40 data-[dragging=true]:after:bg-primary/60",
            )}
          />
        )}
        {workspace && openWorkspace && (
          <div
            ref={treeWrapperRef}
            hidden={!treeVisible}
            style={!mobile ? { width: `${activeTreeWidth}px` } : undefined}
            className={cn(
              treeVisible && FLEX,
              MIN_H_0,
              mobile
                ? (showFiles ? "w-full" : "absolute inset-y-0 right-0 z-30 w-64 max-w-[85%] bg-background shadow-lg")
                : "max-w-[55%] shrink-0",
            )}
          >
            <HostFileTree
              workspace={workspace}
              scope={userScope}
              visible={treeVisible}
              selected={currentFile?.path}
              choose={choose}
              className={cn("w-full", mobile && showFiles && "border-l-0")}
            />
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
      aria-label="To user"
    >
      {mobile && <header ref={attachNativeTitlebar} data-window-leading-header className={cn("shrink-0 items-center justify-between border-b px-3 text-xs", BAR_HEIGHT_CLASS, FLEX)}>
        <SidebarIconButton label="Back to messages" onClick={onClose} className={cn("items-center gap-2", FLEX)}>
          <ArrowLeft aria-hidden className={ICON_SIZE_CLASS} />Back to messages
        </SidebarIconButton>
        {onInspect ? (
          <SidebarIconButton
            label={inspecting ? "Close inspector" : "Open inspector"}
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
