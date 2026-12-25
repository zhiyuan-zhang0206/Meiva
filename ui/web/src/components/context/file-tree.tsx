"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { FILES_PATH } from "@/lib/shared-copy";
import type { HostWorkspace } from "@/lib/transport/host/live";
import {
  ancestorDirPaths,
  type FileRoot,
  prefetchDirPaths,
  rootBasePath,
  rootLabelOf,
  WorkspaceDirBranch,
} from "./workspace-dir";

export function HostFileTree({ workspace, scope, root, selected, choose, visible = true, className }: {
  workspace: HostWorkspace;
  scope: string;
  root?: FileRoot;
  visible?: boolean;
  selected?: string;
  choose: (path: string) => void;
  className?: string;
}) {
  const queryClient = useQueryClient();
  const mountPath = root && root.kind !== "workspace" ? rootBasePath(root) : undefined;
  const branchKey = root && root.kind !== "workspace"
    ? `${scope}:${root.kind}:${mountPath}`
    : `${scope}:workspace`;
  const ancestors = useMemo(
    () => (selected ? ancestorDirPaths(selected, root) : []),
    [selected, root],
  );
  const expandPaths = useMemo(() => new Set(ancestors), [ancestors]);
  const expandToken = selected ? `${branchKey}:${selected.replace(/\/+$/, "")}` : undefined;

  useEffect(() => {
    if (!visible || ancestors.length === 0) return;
    void prefetchDirPaths(queryClient, workspace, scope, ancestors);
  }, [visible, ancestors, queryClient, workspace, scope]);

  const showRootHeader = root !== undefined && root.kind !== "workspace";

  return (
    <nav data-testid="file-tree" aria-label={FILES_PATH} className={cn("w-56 max-w-full shrink-0 border-l border-border", className, MIN_H_0, FLEX, FLEX_COL)}>
      {showRootHeader && (
        <div
          data-testid="file-tree-root-label"
          title={root.path || "/"}
          className="shrink-0 truncate border-b border-border/60 px-2.5 py-1 font-mono text-[10.5px] text-muted-foreground"
        >
          {rootLabelOf(root)}
        </div>
      )}
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        <div className="py-1.5">
          <WorkspaceDirBranch
            key={branchKey}
            workspace={workspace}
            scope={scope}
            path={mountPath}
            depth={0}
            visible={visible}
            selected={selected}
            expandPaths={expandPaths}
            expandToken={expandToken}
            variant="tree"
            choose={choose}
          />
        </div>
      </ScrollArea>
    </nav>
  );
}
