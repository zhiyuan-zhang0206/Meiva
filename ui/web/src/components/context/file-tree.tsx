"use client";

import { encodeFile } from "@/lib/context/reference-url";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, File, Folder } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { sameFile, useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { cn } from "@/lib/format/utils";
import { BAR_DIVIDER_CLASS, FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { useApi } from "@/lib/transport/transport-context";
import type { OwnerWorkspace } from "@/lib/transport/frozen-chat/live";

// meiva:note
// One folder of the tree, read when it is first opened. Entries come back folders first.
type TreeScope =
  | { kind: "hosted"; agentId: number; workspaceAgentId: number }
  | { kind: "owner"; key: string; workspace: OwnerWorkspace; visible: boolean; selected?: string; choose: (path: string) => void };

function TreeFolder({ scope, path, depth }: {
  scope: TreeScope;
  path: string | undefined;
  depth: number;
}) {
  const t = useTranslations("toUser");
  const client = useApi();
  const activeFile = useWorkspaceFileStore((s) => s.activeFile);
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const listing = useQuery({
    queryKey: ["workspace-dir", scope.kind === "owner" ? scope.key : scope.workspaceAgentId, path ?? ""],
    queryFn: ({ signal }) => scope.kind === "owner"
      ? scope.workspace.list(path === undefined ? undefined : encodeFile(path), signal)
      : client.listWorkspaceDir(scope.workspaceAgentId, path, signal),
    enabled: scope.kind !== "owner" || scope.visible,
    staleTime: 10_000,
  });
  const indent = { paddingLeft: `${8 + depth * 12}px` };
  if (listing.isLoading) {
    return <div style={indent} className="py-1"><Spinner className="size-3" label={t("loading")} /></div>;
  }
  if (listing.error || !listing.data) {
    return <div style={indent} className="py-1 text-[11px] text-destructive">{t("unreadable")}</div>;
  }
  if (listing.data.entries.length === 0) {
    return <div style={indent} className="py-1 text-[11px] text-muted-foreground">{t("filesEmptyFolder")}</div>;
  }
  return (
    <ul role={depth === 0 ? "tree" : "group"} aria-label={depth === 0 ? (scope.kind === "owner" ? t("filesPath") : t("filesWorkspace", { id: scope.workspaceAgentId })) : undefined}>
      {listing.data.entries.map((entry) => {
        const isDir = entry.kind === "dir";
        const expanded = open.has(entry.path);
        const selected = !isDir && (scope.kind === "owner" ? scope.selected?.split("#", 1)[0] === encodeFile(entry.path) :
          sameFile(activeFile, { agentId: scope.agentId, machineAgentId: scope.workspaceAgentId, path: entry.path }));
        return (
          <li key={entry.path} role="treeitem" aria-expanded={isDir ? expanded : undefined} aria-selected={selected}>
            <button
              type="button"
              style={indent}
              onClick={() => {
                if (isDir) {
                  setOpen((state) => {
                    const next = new Set(state);
                    if (expanded) next.delete(entry.path);
                    else next.add(entry.path);
                    return next;
                  });
                }
                else if (scope.kind === "owner") scope.choose(encodeFile(entry.path));
                else useWorkspaceFileStore.getState().openFile({ agentId: scope.agentId, machineAgentId: scope.workspaceAgentId, path: entry.path });
              }}
              className={cn(
                "w-full items-center gap-1 rounded-sm py-0.5 pr-2 text-left text-[12px] hover:bg-accent/60",
                selected ? "bg-accent text-foreground" : "text-foreground/80",
                FLEX,
              )}
            >
              {isDir ? (
                <ChevronRight aria-hidden className={cn("size-3 shrink-0 opacity-60 transition-transform", expanded && "rotate-90")} />
              ) : (
                <span aria-hidden className="w-3 shrink-0" />
              )}
              {isDir ? <Folder aria-hidden className="size-3.5 shrink-0 opacity-60" /> : <File aria-hidden className="size-3.5 shrink-0 opacity-50" />}
              <span className={cn("truncate", MIN_W_0)}>{entry.name}</span>
            </button>
            {isDir && expanded ? (
              <TreeFolder scope={scope} path={entry.path} depth={depth + 1} />
            ) : null}
          </li>
        );
      })}
      {listing.data.truncated ? (
        <li style={indent} className="py-1 text-[10px] text-muted-foreground">{t("filesTruncated", { count: listing.data.entries.length })}</li>
      ) : null}
    </ul>
  );
}

// meiva:note
// The workspace as a tree beside the open file. It starts at this conversation's agent; typing
// another agent's number browses that agent's workspace, with the same read access as opening a
// linked file (user ruling 2026-11-20). Files open in this conversation's tabs.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function FileTree({ agentId, workspaceAgentId, onWorkspaceChange }: {
  agentId: number;
  workspaceAgentId: number;
  onWorkspaceChange: (agentId: number) => void;
}) {
  const t = useTranslations("toUser");
  const [draft, setDraft] = useState(String(workspaceAgentId));
  return (
    <nav data-testid="file-tree" aria-label={t("filesWorkspace", { id: workspaceAgentId })} className={cn("w-56 shrink-0 border-r", MIN_H_0, FLEX, FLEX_COL)}>
      <form
        className={cn("relative h-8 shrink-0 items-center gap-1 px-2 text-[11px] text-muted-foreground", BAR_DIVIDER_CLASS, FLEX)}
        onSubmit={(event) => {
          event.preventDefault();
          const id = Number(draft.replace(/^#/, ""));
          if (Number.isInteger(id) && id > 0) onWorkspaceChange(id);
          else setDraft(String(workspaceAgentId));
        }}
      >
        <span aria-hidden>#</span>
        <input
          aria-label={t("filesSwitchWorkspace")}
          inputMode="numeric"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onBlur={() => setDraft(String(workspaceAgentId))}
          className="w-16 bg-transparent font-mono text-foreground outline-none"
        />
      </form>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        <div className="py-1">
          <TreeFolder key={workspaceAgentId} scope={{ kind: "hosted", agentId, workspaceAgentId }} path={undefined} depth={0} />
        </div>
      </ScrollArea>
    </nav>
  );
}

export function OwnerFileTree({ workspace, scope, selected, choose, visible = true }: {
  workspace: OwnerWorkspace;
  scope: string;
  visible?: boolean;
  selected?: string;
  choose: (path: string) => void;
}) {
  const t = useTranslations("toUser");
  return (
    <nav data-testid="file-tree" aria-label={t("filesPath")} className={cn("w-56 max-w-full shrink-0 border-r", MIN_H_0, FLEX, FLEX_COL)}>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        <div className="py-1">
          <TreeFolder key={scope} scope={{ kind: "owner", workspace, key: scope, selected, choose, visible }} path={undefined} depth={0} />
        </div>
      </ScrollArea>
    </nav>
  );
}
