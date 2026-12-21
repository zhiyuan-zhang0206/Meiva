"use client";

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { ChevronRight, File, Folder } from "lucide-react";
import { Fragment, useEffect, useState } from "react";

import { encodeFile } from "@/lib/context/reference-url";
import type { WorkspaceDirListing } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";
import { FILES_EMPTY_FOLDER, FILES_PATH, LOADING, UNREADABLE_FILE, filesTruncated } from "@/lib/shared-copy";
import type { HostWorkspace } from "@/lib/transport/host/host-files";

export const WORKSPACE_DIR_QUERY_PREFIX = "workspace-dir";
export const WORKSPACE_DIR_STALE_TIME_MS = 2 * 60_000;
export const WORKSPACE_DIR_GC_TIME_MS = 10 * 60_000;
export const PREFETCH_CHILD_DIR_LIMIT = 10;
export const PREFETCH_CONCURRENCY = 3;
export const DELAYED_LOADING_MS = 250;
const MAX_ANCESTOR_PREFETCH = 12;

export function workspaceDirScopeKey(scope: string) {
  return [WORKSPACE_DIR_QUERY_PREFIX, scope] as const;
}

export function workspaceDirQueryKey(scope: string, path: string | undefined) {
  return [WORKSPACE_DIR_QUERY_PREFIX, scope, path ?? ""] as const;
}

export function ancestorDirPaths(filePath: string): string[] {
  const clean = filePath.split("#", 1)[0].trim();
  if (!clean || clean.includes("://")) return [];
  const absolute = clean.startsWith("/");
  const stripped = absolute ? clean.slice(1) : clean.replace(/^\.\//, "");
  const segments = stripped.split("/").filter(Boolean).map((segment) => {
    try {
      return decodeURIComponent(segment);
    } catch {
      return segment;
    }
  });
  if (segments.some((segment) => segment === "..")) return [];
  const dirs = segments.slice(0, -1);
  const paths: string[] = [absolute ? "/" : ""];
  const prefix = absolute ? "/" : "";
  for (let index = 0; index < dirs.length && paths.length < MAX_ANCESTOR_PREFETCH; index += 1) {
    paths.push(`${prefix}${dirs.slice(0, index + 1).join("/")}`);
  }
  return paths;
}

export function workspaceDirQueryOptions(workspace: HostWorkspace, scope: string, path: string | undefined) {
  const dirKey = path ?? "";
  return {
    queryKey: workspaceDirQueryKey(scope, dirKey),
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      workspace.list(dirKey === "" ? undefined : encodeFile(dirKey), signal),
    staleTime: WORKSPACE_DIR_STALE_TIME_MS,
    gcTime: WORKSPACE_DIR_GC_TIME_MS,
    refetchOnWindowFocus: false as const,
    placeholderData: (previousData: WorkspaceDirListing | undefined, previousQuery: { queryKey: readonly unknown[] } | undefined) => {
      const prevKey = previousQuery?.queryKey;
      if (prevKey?.[0] !== WORKSPACE_DIR_QUERY_PREFIX || prevKey[1] !== scope || prevKey[2] !== dirKey) {
        return undefined;
      }
      return previousData;
    },
  };
}

export function prefetchWorkspaceDir(
  queryClient: QueryClient,
  workspace: HostWorkspace,
  scope: string,
  path: string | undefined,
): Promise<void> {
  return queryClient.query(workspaceDirQueryOptions(workspace, scope, path)).then(
    () => undefined,
    () => undefined,
  );
}

export async function prefetchDirPaths(
  queryClient: QueryClient,
  workspace: HostWorkspace,
  scope: string,
  paths: readonly string[],
): Promise<void> {
  if (paths.length === 0) return;
  let nextIndex = 0;
  const workerCount = Math.min(PREFETCH_CONCURRENCY, paths.length);
  const workers = Array.from({ length: workerCount }, async () => {
    while (nextIndex < paths.length) {
      const path = paths[nextIndex];
      nextIndex += 1;
      await prefetchWorkspaceDir(queryClient, workspace, scope, path);
    }
  });
  await Promise.all(workers);
}

export function prefetchChildDirs(
  queryClient: QueryClient,
  workspace: HostWorkspace,
  scope: string,
  entries: readonly WorkspaceDirListing["entries"][number][],
  limit = PREFETCH_CHILD_DIR_LIMIT,
): Promise<void> {
  const childPaths = entries
    .filter((entry) => entry.kind === "dir")
    .slice(0, limit)
    .map((entry) => entry.path);
  return prefetchDirPaths(queryClient, workspace, scope, childPaths);
}

function useDelayedFlag(active: boolean, delayMs: number): boolean {
  const [elapsed, setElapsed] = useState(false);
  useEffect(() => {
    if (!active) return;
    const timer = window.setTimeout(() => setElapsed(true), delayMs);
    return () => {
      window.clearTimeout(timer);
      setElapsed(false);
    };
  }, [active, delayMs]);
  return active && elapsed;
}

export interface WorkspaceDirBranchProps {
  workspace: HostWorkspace;
  scope: string;
  path: string | undefined;
  depth: number;
  visible: boolean;
  selected?: string;
  variant: "tree" | "menu";
  choose: (path: string) => void;
  onFileChosen?: () => void;
}

// meiva:note
// Shared in-place directory tree used by both the persistent right-hand file tree
// and breadcrumb folder dropdowns. Entries cache generously, prefetch immediate
// children and hovered folders, and suppress immediate spinner flashes on fast loads.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function WorkspaceDirBranch({
  workspace,
  scope,
  path,
  depth,
  visible,
  selected,
  variant,
  choose,
  onFileChosen,
}: WorkspaceDirBranchProps) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const listing = useQuery({
    ...workspaceDirQueryOptions(workspace, scope, path),
    enabled: visible,
  });
  const showDelayedLoading = useDelayedFlag(listing.isLoading, DELAYED_LOADING_MS);

  useEffect(() => {
    if (!visible || !listing.data) return;
    void prefetchChildDirs(queryClient, workspace, scope, listing.data.entries);
  }, [visible, listing.data, queryClient, workspace, scope]);

  const baseIndent = variant === "menu" ? 10 : 8;
  const indent = { paddingLeft: `${baseIndent + depth * 12}px` };

  if (listing.isLoading) {
    if (!showDelayedLoading) return null;
    return (
      <div
        role="status"
        style={indent}
        className={cn("h-6 items-center pr-2 text-[11px] text-muted-foreground", FLEX)}
      >
        {LOADING}
      </div>
    );
  }
  if (listing.error || !listing.data) {
    return (
      <div
        style={indent}
        className={cn("h-6 items-center pr-2 text-[11px] text-destructive", FLEX)}
      >
        {UNREADABLE_FILE}
      </div>
    );
  }
  if (listing.data.entries.length === 0) {
    return (
      <div
        style={indent}
        className={cn("h-6 items-center pr-2 text-[11px] text-muted-foreground", FLEX)}
      >
        {FILES_EMPTY_FOLDER}
      </div>
    );
  }

  const normalizedSelected = selected?.replace(/^\.\//, "").split("#", 1)[0];
  const toggleDir = (entryPath: string) => {
    setOpen((state) => {
      const next = new Set(state);
      if (state.has(entryPath)) next.delete(entryPath);
      else next.add(entryPath);
      return next;
    });
  };
  const warmDir = (entryPath: string) => {
    void prefetchWorkspaceDir(queryClient, workspace, scope, entryPath);
  };

  if (variant === "menu") {
    return (
      <div role={depth === 0 ? "none" : "group"}>
        {listing.data.entries.map((entry) => {
          const isDir = entry.kind === "dir";
          const expanded = open.has(entry.path);
          const isSelected = !isDir && normalizedSelected === encodeFile(entry.path);
          return (
            <Fragment key={entry.path}>
              <button
                type="button"
                role="menuitem"
                aria-expanded={isDir ? expanded : undefined}
                style={indent}
                onMouseEnter={isDir ? () => warmDir(entry.path) : undefined}
                onFocus={isDir ? () => warmDir(entry.path) : undefined}
                onClick={() => {
                  if (isDir) {
                    toggleDir(entry.path);
                    return;
                  }
                  choose(encodeFile(entry.path));
                  onFileChosen?.();
                }}
                className={cn(
                  "h-6 w-full items-center gap-1 pr-2.5 text-left text-[12px] hover:bg-accent",
                  isSelected ? "bg-accent/70 text-foreground" : "text-foreground/85",
                  FLEX,
                )}
              >
                {isDir ? (
                  <ChevronRight aria-hidden className={cn("size-3 shrink-0 opacity-60", expanded && "rotate-90")} />
                ) : (
                  <span aria-hidden className="w-3 shrink-0" />
                )}
                {isDir ? (
                  <Folder aria-hidden className="size-3.5 shrink-0 opacity-60" />
                ) : (
                  <File aria-hidden className="size-3.5 shrink-0 opacity-50" />
                )}
                <span className={cn("truncate", MIN_W_0)}>{entry.name}</span>
              </button>
              {isDir && expanded ? (
                <WorkspaceDirBranch
                  workspace={workspace}
                  scope={scope}
                  path={entry.path}
                  depth={depth + 1}
                  visible={visible}
                  selected={selected}
                  variant="menu"
                  choose={choose}
                  onFileChosen={onFileChosen}
                />
              ) : null}
            </Fragment>
          );
        })}
        {listing.data.truncated ? (
          <div style={indent} className={cn("h-6 items-center pr-2 text-[10px] text-muted-foreground", FLEX)}>
            {filesTruncated(listing.data.entries.length)}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <ul role={depth === 0 ? "tree" : "group"} aria-label={depth === 0 ? FILES_PATH : undefined}>
      {listing.data.entries.map((entry) => {
        const isDir = entry.kind === "dir";
        const expanded = open.has(entry.path);
        const isSelected = !isDir && normalizedSelected === encodeFile(entry.path);
        return (
          <li key={entry.path} role="treeitem" aria-expanded={isDir ? expanded : undefined} aria-selected={isSelected}>
            <button
              type="button"
              style={indent}
              onMouseEnter={isDir ? () => warmDir(entry.path) : undefined}
              onFocus={isDir ? () => warmDir(entry.path) : undefined}
              onClick={() => {
                if (isDir) toggleDir(entry.path);
                else choose(encodeFile(entry.path));
              }}
              className={cn(
                "h-6 w-full items-center gap-1 rounded-sm pr-2 text-left text-[12px] hover:bg-accent/60",
                isSelected ? "bg-accent text-foreground" : "text-foreground/80",
                FLEX,
              )}
            >
              {isDir ? (
                <ChevronRight aria-hidden className={cn("size-3 shrink-0 opacity-60", expanded && "rotate-90")} />
              ) : (
                <span aria-hidden className="w-3 shrink-0" />
              )}
              {isDir ? (
                <Folder aria-hidden className="size-3.5 shrink-0 opacity-60" />
              ) : (
                <File aria-hidden className="size-3.5 shrink-0 opacity-50" />
              )}
              <span className={cn("truncate", MIN_W_0)}>{entry.name}</span>
            </button>
            {isDir && expanded ? (
              <WorkspaceDirBranch
                workspace={workspace}
                scope={scope}
                path={entry.path}
                depth={depth + 1}
                visible={visible}
                selected={selected}
                variant="tree"
                choose={choose}
              />
            ) : null}
          </li>
        );
      })}
      {listing.data.truncated ? (
        <li style={indent} className={cn("h-6 items-center pr-2 text-[10px] text-muted-foreground", FLEX)}>
          {filesTruncated(listing.data.entries.length)}
        </li>
      ) : null}
    </ul>
  );
}
