"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { FILES_PATH } from "@/lib/shared-copy";
import type { HostWorkspace } from "@/lib/transport/host/live";
import { ancestorDirPaths, prefetchDirPaths, WorkspaceDirBranch } from "./workspace-dir";

export function HostFileTree({ workspace, scope, selected, choose, visible = true, className }: {
  workspace: HostWorkspace;
  scope: string;
  visible?: boolean;
  selected?: string;
  choose: (path: string) => void;
  className?: string;
}) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (!visible || !selected) return;
    void prefetchDirPaths(queryClient, workspace, scope, ancestorDirPaths(selected));
  }, [visible, selected, queryClient, workspace, scope]);

  return (
    <nav data-testid="file-tree" aria-label={FILES_PATH} className={cn("w-56 max-w-full shrink-0 border-l border-border", className, MIN_H_0, FLEX, FLEX_COL)}>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        <div className="py-1.5">
          <WorkspaceDirBranch
            key={scope}
            workspace={workspace}
            scope={scope}
            path={undefined}
            depth={0}
            visible={visible}
            selected={selected}
            variant="tree"
            choose={choose}
          />
        </div>
      </ScrollArea>
    </nav>
  );
}
