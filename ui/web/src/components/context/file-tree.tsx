"use client";

import { encodeFile } from "@/lib/context/reference-url";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, File, Folder } from "lucide-react";
import { useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import type { HostWorkspace } from "@/lib/transport/host/live";
import { FILES_EMPTY_FOLDER, FILES_PATH, LOADING, UNREADABLE_FILE, filesTruncated } from "@/lib/shared-copy";

// meiva:note
// One folder of the tree, read when it is first opened. Entries come back folders first.
interface TreeScope {
  key: string;
  workspace: HostWorkspace;
  visible: boolean;
  selected?: string;
  choose: (path: string) => void;
}

function TreeFolder({ scope, path, depth }: {
  scope: TreeScope;
  path: string | undefined;
  depth: number;
}) {
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const listing = useQuery({
    queryKey: ["workspace-dir", scope.key, path ?? ""],
    queryFn: ({ signal }) => scope.workspace.list(path === undefined ? undefined : encodeFile(path), signal),
    enabled: scope.visible,
    staleTime: 10_000,
    refetchOnWindowFocus: true,
  });
  const indent = { paddingLeft: `${8 + depth * 12}px` };
  if (listing.isLoading) {
    return <div style={indent} className="py-1"><Spinner className="size-3" label={LOADING} /></div>;
  }
  if (listing.error || !listing.data) {
    return <div style={indent} className="py-1 text-[11px] text-destructive">{UNREADABLE_FILE}</div>;
  }
  if (listing.data.entries.length === 0) {
    return <div style={indent} className="py-1 text-[11px] text-muted-foreground">{FILES_EMPTY_FOLDER}</div>;
  }
  return (
    <ul role={depth === 0 ? "tree" : "group"} aria-label={depth === 0 ? FILES_PATH : undefined}>
      {listing.data.entries.map((entry) => {
        const isDir = entry.kind === "dir";
        const expanded = open.has(entry.path);
        const selected = !isDir && scope.selected?.replace(/^\.\//, "").split("#", 1)[0] === encodeFile(entry.path);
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
                else scope.choose(encodeFile(entry.path));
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
        <li style={indent} className="py-1 text-[10px] text-muted-foreground">{filesTruncated(listing.data.entries.length)}</li>
      ) : null}
    </ul>
  );
}

export function HostFileTree({ workspace, scope, selected, choose, visible = true, className }: {
  workspace: HostWorkspace;
  scope: string;
  visible?: boolean;
  selected?: string;
  choose: (path: string) => void;
  className?: string;
}) {
  return (
    <nav data-testid="file-tree" aria-label={FILES_PATH} className={cn("w-56 max-w-full shrink-0 border-l border-border", className, MIN_H_0, FLEX, FLEX_COL)}>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        <div className="py-1.5">
          <TreeFolder key={scope} scope={{ workspace, key: scope, selected, choose, visible }} path={undefined} depth={0} />
        </div>
      </ScrollArea>
    </nav>
  );
}
