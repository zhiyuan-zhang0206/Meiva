"use client";

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { ChevronRight, File, Folder } from "lucide-react";
import { Fragment, useEffect, useRef, useState } from "react";

import { encodeFile } from "@/lib/context/reference-url";
import type { WorkspaceDirListing } from "@/lib/contracts/types";

export type FileRoot = WorkspaceDirListing["root"];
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

export function rootLabelOf(root: FileRoot | undefined, absoluteOutside = false): string {
  if (root?.kind === "home") return "~";
  if (root?.kind === "machine" || absoluteOutside) return "/";
  return "Workspace";
}

export function rootBasePath(root: FileRoot | undefined, absoluteOutside = false): string {
  if (root?.kind === "home") return root.path;
  if (root?.kind === "machine") return root.path || "/";
  return absoluteOutside ? "/" : "";
}

export function rootRelativeParts(fullPath: string, root: FileRoot | undefined): string[] {
  const clean = fullPath.split("#", 1)[0];
  if (root?.kind === "home" && root.path) {
    const base = root.path.replace(/\/+$/, "");
    if (clean === base) return [];
    if (clean.startsWith(`${base}/`)) {
      return clean.slice(base.length + 1).split("/").filter(Boolean);
    }
  }
  if (root?.kind === "workspace") {
    if (root.path && clean.startsWith(`${root.path}/`)) {
      return clean.slice(root.path.length + 1).split("/").filter(Boolean);
    }
    return clean.replace(/^\.\//, "").split("/").filter(Boolean);
  }
  return clean.split("/").filter(Boolean);
}

export function workspaceDirQueryKey(
  scope: string,
  path: string | undefined,
  sourceItemId?: string,
  via?: readonly string[],
) {
  const base = [WORKSPACE_DIR_QUERY_PREFIX, scope, path ?? ""] as const;
  if (sourceItemId === undefined && (!via || via.length === 0)) return base;
  return [...base, sourceItemId ?? "", via ?? []] as const;
}

export function ancestorDirPaths(targetPath: string, root?: FileRoot): string[] {
  const clean = targetPath.split("#", 1)[0].trim().replace(/\/+$/, "");
  if (!clean || clean.includes("://")) return [];
  const rootKind = root?.kind ?? (clean.startsWith("/") ? "machine" : "workspace");
  const trimmedRoot = root?.path.replace(/\/+$/, "") ?? "";
  const rootPath = trimmedRoot.length > 0 ? trimmedRoot : rootKind === "machine" ? "/" : "";
  const effectiveRoot: FileRoot = root ?? { kind: rootKind, path: rootPath, agent_id: null };
  const segments = rootRelativeParts(clean, effectiveRoot).map((segment) => {
    try {
      return decodeURIComponent(segment);
    } catch {
      return segment;
    }
  });
  if (segments.some((segment) => segment === "..")) return [];
  const dirs = segments.slice(0, -1);
  const paths: string[] = [rootKind === "workspace" ? "" : rootPath];
  for (let index = 0; index < dirs.length && paths.length < MAX_ANCESTOR_PREFETCH; index += 1) {
    const rel = dirs.slice(0, index + 1).join("/");
    if (rootKind === "workspace") paths.push(rel);
    else if (rootKind === "machine") paths.push(`${rootPath === "/" ? "" : rootPath}/${rel}`);
    else paths.push(`${rootPath}/${rel}`);
  }
  return paths;
}

export function workspaceDirQueryOptions(
  workspace: HostWorkspace,
  scope: string,
  path: string | undefined,
  sourceItemId?: string,
  via?: readonly string[],
) {
  const dirKey = path ?? "";
  const hasSource = sourceItemId !== undefined || Boolean(via?.length);
  return {
    queryKey: workspaceDirQueryKey(scope, dirKey, sourceItemId, via),
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      workspace.list(
        dirKey === "" ? undefined : (hasSource ? dirKey : encodeFile(dirKey)),
        signal,
        sourceItemId,
        via,
      ),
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
): Promise<void> {
  const childPaths = entries
    .filter((entry) => entry.kind === "dir")
    .slice(0, PREFETCH_CHILD_DIR_LIMIT)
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
  expandPaths?: ReadonlySet<string>;
  expandToken?: string;
  variant: "tree" | "menu";
  choose: (path: string) => void;
  onFileChosen?: () => void;
}

// meiva:note
// Shared in-place directory tree used by both the persistent Workbench file tree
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
  expandPaths,
  expandToken,
  variant,
  choose,
  onFileChosen,
}: WorkspaceDirBranchProps) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState<ReadonlySet<string>>(() => (
    visible && expandPaths ? new Set(expandPaths) : new Set()
  ));
  const appliedTokenRef = useRef<string | undefined>(visible ? expandToken : undefined);
  useEffect(() => {
    if (!visible || !expandPaths || !expandToken || appliedTokenRef.current === expandToken) return;
    appliedTokenRef.current = expandToken;
    setOpen((prev) => {
      let next: Set<string> | null = null;
      for (const candidate of expandPaths) {
        if (candidate && !prev.has(candidate)) {
          next ??= new Set(prev);
          next.add(candidate);
        }
      }
      return next ?? prev;
    });
  }, [visible, expandPaths, expandToken]);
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

  const normalizedSelected = selected?.replace(/^\.\//, "").split("#", 1)[0].replace(/\/+$/, "");
  const isEntrySelected = (entryPath: string): boolean => {
    if (!normalizedSelected) return false;
    const cleanEntry = entryPath.replace(/\/+$/, "");
    return normalizedSelected === encodeFile(cleanEntry) || normalizedSelected === cleanEntry;
  };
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
          const isSelected = isEntrySelected(entry.path);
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
        const isSelected = isEntrySelected(entry.path);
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
                expandPaths={expandPaths}
                expandToken={expandToken}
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
