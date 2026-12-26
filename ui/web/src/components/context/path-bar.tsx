"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, Download, FolderTree, RefreshCw } from "lucide-react";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";

import { SIDEBAR_ICON_CLASS, SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { isWorkspaceDirTarget } from "@/lib/context/live-workspace-tab";
import { encodeFile } from "@/lib/context/reference-url";
import type { HostWorkspace } from "@/lib/transport/host/host-files";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn, formatFileSize } from "@/lib/format/utils";
import { BAR_DIVIDER_CLASS, FLEX, FLEX_1, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { FILES_PATH } from "@/lib/shared-copy";
import {
  ancestorDirPaths,
  type FileRoot,
  prefetchDirPaths,
  rootBasePath,
  rootLabelOf,
  rootRelativeParts,
  WorkspaceDirBranch,
  workspaceDirQueryOptions,
  workspaceDirScopeKey,
} from "./workspace-dir";
import { HTML_PREVIEW_STALE_TIME_MS, htmlPreviewQueryKey } from "./workspace-file-view";

// meiva:note
// One height whether the bar shows the path or edits it, so clicking it does not move the file
// below; its rule is the panel's divider, inset at both ends like every other.
const BAR_CLASS = cn("@container relative h-8 shrink-0 items-center px-2", BAR_DIVIDER_CLASS, FLEX);

type PathMenuState = { kind: "folder"; path: string } | { kind: "hidden" } | null;

// meiva:note
// Antigravity-style folder dropdown under a breadcrumb segment: subdirectories expand in place
// with indentation while keeping parent folders visible above; a file opens as a tab and closes
// the menu. No drill-down ".." back row is rendered.
function FolderMenu({ start, onClose, workspace, scope, selected, choose }: {
  start: string;
  onClose: () => void;
  workspace: HostWorkspace;
  scope: string;
  selected?: string;
  choose: (path: string) => void;
}) {
  return (
    <div
      data-testid="path-menu"
      role="menu"
      className="absolute left-0 top-full z-40 mt-1 w-72 max-w-[calc(100%-1rem)] rounded-lg border border-border bg-background py-1 font-sans shadow-lg"
    >
      <ScrollArea viewportClassName="max-h-72 overscroll-y-contain">
        <WorkspaceDirBranch
          workspace={workspace}
          scope={scope}
          path={start}
          depth={0}
          visible
          selected={selected}
          variant="menu"
          choose={choose}
          onFileChosen={onClose}
        />
      </ScrollArea>
    </div>
  );
}

export const DOCUMENT_FILENAME = "to_user.md";

export function FixedDocumentPath({ documentModifiedAt }: { documentModifiedAt: string | null | undefined }) {
  const now = useWallDate();
  return (
    <div data-testid="path-bar" className={cn(BAR_CLASS, "font-mono text-[11px] text-muted-foreground", MIN_W_0)}>
      <span className={cn("px-0.5 text-foreground", FLEX_1)}>{DOCUMENT_FILENAME}</span>
      {documentModifiedAt && (
        <span className="shrink-0 whitespace-nowrap pl-2 font-sans text-[10px]">
          {`Updated ${formatRelative(documentModifiedAt, now)}`}
        </span>
      )}
    </div>
  );
}

// meiva:note
// Unified address and file info bar for both the side panel and maximized view. The breadcrumb
// middle-truncates deep ancestor directories behind an interactive ellipsis while keeping the
// leading segment, parent folder, and complete trailing filename visible (with the full path in a
// tooltip). Clicking a segment opens an in-place expanding folder tree. The right side hosts file
// metadata, the monochrome download, refresh, and tree toggle icons.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function HostWorkspacePathBar({ workspace, scope, file, browsingRoot = false, documentModifiedAt, choose, treeVisible, onToggleTree, onRefreshDocument, onResolved }: {
  workspace: HostWorkspace;
  scope: string;
  file?: LiveWorkspaceFile;
  browsingRoot?: boolean;
  documentModifiedAt?: string | null;
  choose: (path: string, lineRange?: string, sourceItemId?: string, via?: readonly string[], kind?: "dir") => void;
  treeVisible?: boolean;
  onToggleTree?: () => void;
  onRefreshDocument?: () => Promise<unknown>;
  onResolved?: (info: { root: FileRoot; path: string } | undefined) => void;
}) {
  const isDir = isWorkspaceDirTarget(file);
  const queryClient = useQueryClient();
  const now = useWallDate();
  const [editing, setEditing] = useState<string | null>(null);
  const [menu, setMenu] = useState<PathMenuState>(null);
  const [refreshing, setRefreshing] = useState(false);
  const bar = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const navigation = useRef<AbortController | null>(null);
  useEffect(() => () => navigation.current?.abort(), []);
  const isEditing = editing !== null;
  useEffect(() => {
    if (isEditing) {
      input.current?.focus();
      input.current?.select();
    }
  }, [isEditing]);
  useEffect(() => {
    if (menu === null) return;
    const close = (event: MouseEvent | KeyboardEvent) => {
      if (event instanceof KeyboardEvent ? event.key === "Escape" :
        event.target instanceof Node && !bar.current?.contains(event.target)) setMenu(null);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [menu]);

  const fileQueryKey = useMemo(
    () => (file && !isDir
      ? (["workspace-file", scope, file.path, ...(file.sourceItemId ? [file.sourceItemId, file.via] : [])] as const)
      : undefined),
    [scope, file, isDir],
  );
  const previewQueryKey = useMemo(
    () => (file && !isDir
      ? htmlPreviewQueryKey(scope, file.path, file.sourceItemId, file.via)
      : undefined),
    [scope, file, isDir],
  );
  const content = useQuery({
    queryKey: fileQueryKey ?? (["workspace-file", scope, undefined] as const),
    queryFn: ({ signal }) => {
      if (!file) throw new Error("A workspace file is required.");
      return workspace.content(file.path, signal, file.sourceItemId, file.via);
    },
    enabled: file !== undefined && !isDir,
    staleTime: 0,
    refetchOnWindowFocus: true,
    refetchOnMount: file?.sourceItemId ? "always" : true,
  });
  const dirListing = useQuery({
    ...workspaceDirQueryOptions(workspace, scope, file?.path, file?.sourceItemId, file?.via),
    enabled: file !== undefined && isDir,
  });
  const data = isDir || content.isError || (file?.sourceItemId && content.isFetching && !content.isFetchedAfterMount)
    ? undefined : content.data;
  const activeRoot = isDir ? dirListing.data?.root : data?.root;
  const canonical = isDir ? dirListing.data?.path : data?.path;

  useEffect(() => {
    if (!onResolved) return;
    if (!file) {
      onResolved(undefined);
      return;
    }
    if (activeRoot && canonical !== undefined) {
      onResolved({ root: activeRoot, path: canonical });
    }
  }, [file, activeRoot, canonical, onResolved]);

  const writablePath = file?.path ?? DOCUMENT_FILENAME;
  const isWorkspaceRoot = activeRoot?.kind === "workspace";
  const isHomeRoot = activeRoot?.kind === "home";
  const isMachineRoot = activeRoot?.kind === "machine";
  const absoluteOutside = !isWorkspaceRoot && !isHomeRoot && (isMachineRoot || canonical?.startsWith("/") === true);
  const rootLabel = rootLabelOf(activeRoot, absoluteOutside);
  const rootFolder = rootBasePath(activeRoot, absoluteOutside);
  const rawFallback = browsingRoot && !file ? "" : writablePath.split("#", 1)[0];
  const parts = browsingRoot && !file
    ? []
    : canonical !== undefined
      ? rootRelativeParts(canonical, activeRoot)
      : rootRelativeParts(rawFallback, activeRoot);
  const dirs = parts.slice(0, -1);
  const leaf = parts.at(-1);
  const prefix = isHomeRoot && activeRoot.path
    ? `${activeRoot.path.replace(/\/+$/, "")}/`
    : isMachineRoot
      ? `${(activeRoot.path || "/").replace(/\/+$/, "")}/`
      : absoluteOutside ? "/" : "";
  const dirPath = (count: number) => `${prefix}${dirs.slice(0, count).join("/")}`;
  const fullPath = isHomeRoot
    ? (parts.length ? `~/${parts.join("/")}` : "~")
    : `${absoluteOutside ? "/" : ""}${parts.join("/")}`;
  const hiddenDirs = dirs.length > 2 ? dirs.slice(1, -1) : [];
  const updated = isDir ? undefined : file ? data?.modified_at : browsingRoot ? undefined : documentModifiedAt;

  useEffect(() => {
    if (!file || !canonical || !activeRoot || activeRoot.kind === "workspace") return;
    void prefetchDirPaths(queryClient, workspace, scope, ancestorDirPaths(canonical, activeRoot));
  }, [file, canonical, activeRoot, queryClient, workspace, scope]);

  const toggleFolder = (path: string) => setMenu((current) => (
    current?.kind === "folder" && current.path === path ? null : { kind: "folder", path }
  ));

  async function handleRefresh() {
    if (refreshing) return;
    setRefreshing(true);
    try {
      const tasks: Promise<unknown>[] = [
        queryClient.invalidateQueries({ queryKey: workspaceDirScopeKey(scope) }),
      ];
      if (file && fileQueryKey && previewQueryKey) {
        tasks.push(queryClient.invalidateQueries({ queryKey: fileQueryKey }));
        tasks.push(
          queryClient.refetchQueries(
            {
              queryKey: previewQueryKey,
              exact: true,
              type: "active",
              predicate: (query) =>
                query.isStaleByTime(HTML_PREVIEW_STALE_TIME_MS) || query.state.status === "error",
            },
            { cancelRefetch: false },
          ),
        );
      } else if (!browsingRoot && onRefreshDocument) {
        tasks.push(onRefreshDocument());
      }
      await Promise.all(tasks);
    } finally {
      setRefreshing(false);
    }
  }

  function renderDirSegment(name: string, path: string, showSlash = true) {
    return (
      <Fragment key={path}>
        {showSlash && <span aria-hidden className="shrink-0">/</span>}
        <button
          type="button"
          aria-haspopup="menu"
          aria-expanded={menu?.kind === "folder" && menu.path === path}
          title={name}
          className={cn(MIN_W_0, "truncate rounded px-0.5 hover:bg-accent")}
          onClick={() => toggleFolder(path)}
        >
          {name}
        </button>
      </Fragment>
    );
  }
  async function go(value: string) {
    setEditing(null);
    setMenu(null);
    if (file?.sourceItemId && (value === writablePath || (canonical && value === encodeFile(canonical)))) {
      choose(writablePath, file.lineRange, file.sourceItemId, file.via);
      return;
    }
    const range = /#L(\d+)(?:-L?(\d+))?$/i.exec(value);
    if (range) {
      choose(value, range[2] ? `${range[1]}-${range[2]}` : range[1]);
      return;
    }
    navigation.current?.abort();
    const request = new AbortController();
    navigation.current = request;
    try {
      const listing = await workspace.list(value === "." ? "" : value, request.signal);
      if (!request.signal.aborted) setMenu({ kind: "folder", path: listing.path });
    } catch {
      if (!request.signal.aborted) choose(value);
    }
  }

  return (
    <div ref={bar} data-testid="path-bar" className={cn(BAR_CLASS, "font-mono text-[11px] text-muted-foreground", MIN_W_0)}>
      {editing !== null ? (
        <input ref={input} aria-label={FILES_PATH} value={editing}
          onChange={(event) => setEditing(event.target.value)} onBlur={() => setEditing(null)}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Escape") setEditing(null);
            else if (event.key === "Enter") { event.preventDefault(); void go(editing.trim()); }
          }}
          className="h-6 w-full rounded border border-input bg-transparent px-[3px] font-mono text-[11px] text-foreground outline-none focus:border-ring"
        />
      ) : (
        <>
          <div className={cn("items-center", OVERFLOW_HIDDEN, FLEX, FLEX_1, MIN_W_0)}>
            <div data-testid="path-prefix" title={fullPath || rootLabel} className={cn("shrink items-center", OVERFLOW_HIDDEN, FLEX, MIN_W_0)}>
              <button
                type="button"
                aria-haspopup="menu"
                aria-expanded={menu?.kind === "folder" && menu.path === rootFolder}
                onClick={() => toggleFolder(rootFolder)}
                className="shrink-0 rounded px-0.5 hover:bg-accent"
              >
                {rootLabel}
              </button>
              {dirs.length <= 2 ? (
                dirs.map((name, index) => renderDirSegment(name, dirPath(index + 1), isHomeRoot || !absoluteOutside || index > 0))
              ) : (
                <>
                  {renderDirSegment(dirs[0], dirPath(1), isHomeRoot || !absoluteOutside)}
                  <span aria-hidden className="shrink-0">/</span>
                  <button
                    type="button"
                    data-testid="path-ellipsis"
                    aria-haspopup="menu"
                    aria-expanded={menu?.kind === "hidden"}
                    aria-label="Show hidden folders"
                    title={hiddenDirs.join("/")}
                    onClick={() => setMenu((current) => (current?.kind === "hidden" ? null : { kind: "hidden" }))}
                    className="shrink-0 rounded px-1 hover:bg-accent"
                  >
                    …
                  </button>
                  {renderDirSegment(dirs[dirs.length - 1], dirPath(dirs.length))}
                </>
              )}
              {(isHomeRoot || !absoluteOutside || dirs.length > 0) && leaf && <span aria-hidden className="shrink-0">/</span>}
              {(!leaf && !isHomeRoot && (!absoluteOutside || dirs.length > 0)) && <span aria-hidden className="shrink-0">/</span>}
            </div>
            {leaf && (
              <span
                data-testid="path-leaf"
                className="shrink-0 whitespace-nowrap px-0.5 text-foreground"
                title={fullPath}
              >
                {leaf}
              </span>
            )}
            {file?.lineRange && <span data-testid="file-line-range-badge" className="shrink-0 rounded bg-primary/20 px-1.5 text-[10px] text-primary">#L{file.lineRange}</span>}
            <button
              type="button"
              aria-label="Edit the path"
              onClick={() => setEditing(canonical ? encodeFile(canonical) : browsingRoot && !file ? "" : writablePath)}
              className={cn("h-5 min-w-4 cursor-text self-stretch", FLEX_1)}
            />
          </div>
          <div className={cn("shrink-0 items-center gap-1 pl-2", FLEX)}>
            {data && <span className="hidden whitespace-nowrap font-sans text-[10px] @[340px]:inline">{formatFileSize(data.size)}</span>}
            {updated && <span className="hidden whitespace-nowrap font-sans text-[10px] @[460px]:inline">{`Updated ${formatRelative(updated, now)}`}</span>}
            {file && data && !isDir && (
              <a
                href={`${workspace.url(file.path, file.sourceItemId, file.via)}&download=1`}
                download={data.name}
                aria-label="Download file"
                title="Download file"
                data-testid="file-download-button"
                className={cn(SIDEBAR_ICON_CLASS, "p-1")}
              >
                <Download aria-hidden className="size-3.5" />
              </a>
            )}
            <SidebarIconButton
              label="Refresh"
              title="Refresh"
              testid="file-refresh-button"
              disabled={refreshing}
              aria-busy={refreshing || undefined}
              onClick={() => void handleRefresh()}
              className="p-1"
            >
              <RefreshCw aria-hidden className={cn("size-3.5", refreshing && "opacity-60")} />
            </SidebarIconButton>
            {onToggleTree && (
              <SidebarIconButton
                label={treeVisible ? "Hide file tree" : "Show file tree"}
                title={treeVisible ? "Hide file tree" : "Show file tree"}
                aria-pressed={treeVisible}
                testid="file-tree-toggle"
                onClick={onToggleTree}
                className={cn("p-1", treeVisible && "text-foreground")}
              >
                <FolderTree aria-hidden className="size-3.5" />
              </SidebarIconButton>
            )}
          </div>
        </>
      )}
      {menu?.kind === "hidden" && (
        <div data-testid="path-hidden-menu" role="menu" className="absolute left-0 top-full z-40 mt-1 w-64 rounded-lg border border-border bg-background py-1 font-sans shadow-lg">
          {hiddenDirs.map((name, index) => {
            const path = dirPath(index + 2);
            return (
              <button
                key={path}
                type="button"
                role="menuitem"
                title={path}
                onClick={() => setMenu({ kind: "folder", path })}
                className={cn("h-6 w-full items-center justify-between gap-2 px-3 text-left text-[12px] hover:bg-accent", FLEX)}
              >
                <span className={cn("truncate", MIN_W_0)}>{name}</span>
                <ChevronRight aria-hidden className="size-3 shrink-0 opacity-50" />
              </button>
            );
          })}
        </div>
      )}
      {menu?.kind === "folder" && (
        <FolderMenu
          key={menu.path}
          start={menu.path}
          workspace={workspace}
          scope={scope}
          selected={file?.path}
          choose={choose}
          onClose={() => setMenu(null)}
        />
      )}
    </div>
  );
}
