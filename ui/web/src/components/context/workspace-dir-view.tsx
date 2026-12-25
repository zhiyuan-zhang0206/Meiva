"use client";

import { useQuery } from "@tanstack/react-query";
import { CornerLeftUp, File, Folder } from "lucide-react";
import { useEffect } from "react";

import { InlineError } from "@/components/ui/inline-error";
import { ScrollArea } from "@/components/ui/scroll-area";
import { encodeFile } from "@/lib/context/reference-url";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn, formatFileSize } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { FILES_EMPTY_FOLDER, LOADING, RETRY, filesTruncated } from "@/lib/shared-copy";
import type { HostWorkspace } from "@/lib/transport/host/host-files";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";
import { DELAYED_LOADING_MS, type FileRoot, workspaceDirQueryOptions } from "./workspace-dir";

export interface WorkspaceDirViewProps {
  target: LiveWorkspaceFile;
  workspace: HostWorkspace;
  scope: string;
  onResolved?: (info: { root: FileRoot; path: string }) => void;
  choose: (
    path: string,
    lineRange?: string,
    sourceItemId?: string,
    via?: readonly string[],
    kind?: "dir",
  ) => void;
}

// meiva:note
// Main-pane monochrome directory listing inside the Workbench. Follows the three-tier error
// contract: cached entries remain visible on background refresh failure, and only a cold failure
// renders InlineError with Retry.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function WorkspaceDirView({ target, workspace, scope, onResolved, choose }: WorkspaceDirViewProps) {
  const now = useWallDate();
  const listing = useQuery({
    ...workspaceDirQueryOptions(workspace, scope, target.path, target.sourceItemId, target.via),
  });
  const data = listing.data;

  useEffect(() => {
    if (!data || !onResolved) return;
    onResolved({ root: data.root, path: data.path });
  }, [data, onResolved]);

  const openDir = (dirPath: string) => {
    const normalized = dirPath ? (dirPath.endsWith("/") ? dirPath : `${dirPath}/`) : "";
    choose(normalized ? encodeFile(normalized) : "", undefined, undefined, undefined, "dir");
  };

  if (listing.isLoading && !data) {
    return (
      <section
        data-testid="workspace-dir-view"
        aria-label={target.path}
        className={cn(FLEX, MIN_H_0, FLEX_COL, FLEX_1)}
      >
        <div
          role="status"
          data-delay-ms={DELAYED_LOADING_MS}
          className={cn("items-center justify-center px-8 py-20 text-[13px] text-muted-foreground", FLEX, FLEX_1)}
        >
          {LOADING}
        </div>
      </section>
    );
  }

  if (listing.error && !data) {
    return (
      <section
        data-testid="workspace-dir-view"
        aria-label={target.path}
        className={cn("p-6", FLEX, MIN_H_0, FLEX_COL, FLEX_1)}
      >
        <div className="space-y-3 text-center">
          <InlineError>{listing.error instanceof Error ? listing.error.message : "Failed to list directory"}</InlineError>
          <div>
            <button
              type="button"
              onClick={() => void listing.refetch()}
              className="cursor-pointer text-xs text-primary underline hover:opacity-80"
            >
              {RETRY}
            </button>
          </div>
        </div>
      </section>
    );
  }

  if (!data) return null;

  return (
    <section
      data-testid="workspace-dir-view"
      aria-label={data.path || "Workspace"}
      className={cn(FLEX, MIN_H_0, FLEX_COL, FLEX_1)}
    >
      <ScrollArea className={cn(MIN_H_0, FLEX_1)}>
        <div className="py-1">
          {data.parent !== null && (
            <button
              type="button"
              data-testid="dir-parent-row"
              onClick={() => openDir(data.parent ?? "")}
              className={cn(
                "h-8 w-full cursor-pointer items-center gap-2 px-4 text-left text-[12.5px] text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                FLEX,
              )}
            >
              <CornerLeftUp aria-hidden className="size-3.5 shrink-0 opacity-70" />
              <span className="font-mono">..</span>
            </button>
          )}
          {data.entries.length === 0 ? (
            <div
              data-testid="dir-empty-state"
              className={cn("items-center justify-center px-8 py-20 text-center text-[13px] text-muted-foreground", FLEX, FLEX_1)}
            >
              {FILES_EMPTY_FOLDER}
            </div>
          ) : (
            <ul aria-label={data.path || "Workspace"}>
              {data.entries.map((entry) => {
                const isDir = entry.kind === "dir";
                return (
                  <li key={entry.path}>
                    <button
                      type="button"
                      onClick={() => {
                        if (isDir) openDir(entry.path);
                        else choose(encodeFile(entry.path));
                      }}
                      className={cn(
                        "h-8 w-full cursor-pointer items-center gap-2.5 px-4 text-left text-[12.5px] text-foreground/90 hover:bg-accent/60",
                        FLEX,
                      )}
                    >
                      {isDir ? (
                        <Folder aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
                      ) : (
                        <File aria-hidden className="size-3.5 shrink-0 text-muted-foreground/80" />
                      )}
                      <span className={cn("truncate", MIN_W_0, FLEX_1)}>{entry.name}</span>
                      {!isDir && entry.size !== null && (
                        <span className="shrink-0 whitespace-nowrap font-mono text-[11px] tabular-nums text-muted-foreground">
                          {formatFileSize(entry.size)}
                        </span>
                      )}
                      <span className="w-20 shrink-0 whitespace-nowrap text-right text-[11px] text-muted-foreground">
                        {formatRelative(entry.modified_at, now)}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
          {data.truncated && (
            <div className="px-4 py-2 text-[11px] text-muted-foreground">
              {filesTruncated(data.entries.length)}
            </div>
          )}
        </div>
      </ScrollArea>
    </section>
  );
}
