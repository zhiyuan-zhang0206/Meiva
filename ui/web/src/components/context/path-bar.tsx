"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { Fragment, useEffect, useRef, useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { encodeFile } from "@/lib/context/reference-url";
import type { HostWorkspace } from "@/lib/transport/frozen-chat/host-files";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn, formatFileSize } from "@/lib/format/utils";
import { BAR_DIVIDER_CLASS, FLEX, FLEX_1, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useApi } from "@/lib/transport/transport-context";

interface Folder {
  machineAgent: number;
  // meiva:note
  // An absolute directory on the machine of `machineAgent`.
  path: string;
}

// meiva:note
// One height whether the bar shows the path or edits it, so clicking it does not move the file below
// (user report 2026-11-21); its rule is the panel's divider, inset at both ends like every other.
const BAR_CLASS = cn("relative h-8 shrink-0 items-center px-2", BAR_DIVIDER_CLASS, FLEX);
// meiva:note
// One folder's entries under a segment, like an address bar's drop-down: a folder opens in place
// (with a way back up), a file opens as a tab.
function FolderMenu({ agentId, start, onClose, host }: {
  agentId: number; start: Folder; onClose: () => void;
  host?: { workspace: HostWorkspace; scope: string; choose: (path: string) => void };
}) {
  const t = useTranslations("toUser");
  const client = useApi();
  const [trail, setTrail] = useState<Folder[]>([start]);
  const folder = trail[trail.length - 1];
  const listing = useQuery({
    queryKey: ["workspace-dir", host?.scope ?? folder.machineAgent, folder.path],
    queryFn: ({ signal }) => host ? host.workspace.list(encodeFile(folder.path), signal) :
      client.listWorkspaceDir(folder.machineAgent, folder.path, signal),
    staleTime: 10_000,
  });
  const parent = host ? listing.data?.parent : undefined;
  return (
    <div data-testid="path-menu" role="menu" className="absolute left-0 top-full z-40 mt-1 w-72 rounded-lg border border-border bg-background py-1 font-sans shadow-lg">
      {trail.length > 1 || typeof parent === "string" ? (
        <button type="button" role="menuitem" onClick={() => setTrail(trail.length > 1
          ? trail.slice(0, -1)
          : typeof parent === "string" ? [{ ...folder, path: parent }] : trail)} className={cn("w-full items-center gap-1 px-3 py-1 text-left text-[12px] text-muted-foreground hover:bg-accent", FLEX)}>
          <ChevronLeft aria-hidden className="size-3" />..
        </button>
      ) : null}
      <ScrollArea viewportClassName="max-h-72 overscroll-y-contain">
        {listing.isLoading ? <div className="px-3 py-1.5"><Spinner className="size-3" label={t("loading")} /></div> : null}
        {listing.error ? <div className="px-3 py-1.5 text-[11px] text-destructive">{t("unreadable")}</div> : null}
        {listing.data?.entries.length === 0 ? <div className="px-3 py-1.5 text-[11px] text-muted-foreground">{t("filesEmptyFolder")}</div> : null}
        {listing.data?.entries.map((entry) => (
          <button
            key={entry.path}
            type="button"
            role="menuitem"
            onClick={() => {
              if (entry.kind === "dir") {
                setTrail([...trail, { machineAgent: folder.machineAgent, path: entry.path }]);
                return;
              }
              if (host) host.choose(encodeFile(entry.path));
              else useWorkspaceFileStore.getState().openFile({ agentId, machineAgentId: folder.machineAgent, path: entry.path });
              onClose();
            }}
            className={cn("w-full items-center justify-between gap-2 px-3 py-1 text-left text-[12px] hover:bg-accent", FLEX)}
          >
            <span className={cn("truncate", MIN_W_0)}>{entry.name}</span>
            {entry.kind === "dir" ? <ChevronRight aria-hidden className="size-3 shrink-0 opacity-50" /> : null}
          </button>
        ))}
        {listing.data?.truncated ? <div className="px-3 py-1 text-[10px] text-muted-foreground">{t("filesTruncated", { count: listing.data.entries.length })}</div> : null}
      </ScrollArea>
    </div>
  );
}

export function FixedDocumentPath({ documentModifiedAt }: { documentModifiedAt: string | null | undefined }) {
  const t = useTranslations("toUser");
  const now = useWallDate();
  return (
    <div data-testid="path-bar" className={cn(BAR_CLASS, "font-mono text-[11px] text-muted-foreground", MIN_W_0)}>
      <span className={cn("px-0.5 text-foreground", FLEX_1)}>to_user.md</span>
      {documentModifiedAt && (
        <span className="shrink-0 whitespace-nowrap pl-2 font-sans text-[10px]">
          {t("updated", { time: formatRelative(documentModifiedAt, now) })}
        </span>
      )}
    </div>
  );
}

// meiva:note
// The side panel's address bar (user rulings 2026-11-21). Its root is the workspace the file lies
// in, else the home directory (`~`), else the machine's root (`/`), each shown by its path, and the
// path reads as one (`/`, not arrows, between its parts: user ruling 2026-11-21 03:09). Each folder
// drops down its entries (the last, the file's neighbours); clicking the bar's empty end turns it
// into a text field holding the path, where Enter opens what was typed (a folder opens its
// drop-down, a file opens as a tab) and Escape gives up. The full-page viewer shows the tree on the
// left instead.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function HostWorkspacePathBar({ workspace, scope, file, documentModifiedAt, choose }: {
  workspace: HostWorkspace;
  scope: string;
  file?: LiveWorkspaceFile;
  documentModifiedAt?: string | null;
  choose: (path: string, lineRange?: string, sourceItemId?: string, via?: readonly string[]) => void;
}) {
  const t = useTranslations("toUser");
  const now = useWallDate();
  const [editing, setEditing] = useState<string | null>(null);
  const [folder, setFolder] = useState<string | null>(null);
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
    if (folder === null) return;
    const close = (event: MouseEvent | KeyboardEvent) => {
      if (event instanceof KeyboardEvent ? event.key === "Escape" :
        event.target instanceof Node && !bar.current?.contains(event.target)) setFolder(null);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [folder]);

  const content = useQuery({
    queryKey: ["workspace-file", scope, file?.path, ...(file?.sourceItemId ? [file.sourceItemId, file.via] : [])],
    queryFn: ({ signal }) => {
      if (!file) throw new Error("A workspace file is required.");
      return workspace.content(file.path, signal, file.sourceItemId, file.via);
    },
    enabled: file !== undefined,
    refetchOnMount: file?.sourceItemId ? "always" : true,
  });
  const data = content.isError || (file?.sourceItemId && content.isFetching && !content.isFetchedAfterMount)
    ? undefined : content.data;
  const canonical = data?.path;
  const writablePath = file?.path ?? "to_user.md";
  const inside = data?.root.kind === "workspace" && canonical !== undefined
    ? data.root.path ? canonical.slice(data.root.path.length + 1) : canonical
    : undefined;
  const parts = (inside ?? canonical ?? writablePath.split("#", 1)[0]).split("/").filter(Boolean);
  const canBrowse = !file || inside !== undefined || !file.sourceItemId;
  const updated = file ? data?.modified_at : documentModifiedAt;
  async function go(value: string) {
    setEditing(null);
    setFolder(null);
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
      if (!request.signal.aborted) setFolder(listing.path);
    } catch {
      if (!request.signal.aborted) choose(value);
    }
  }

  return (
    <div ref={bar} data-testid="path-bar" className={cn(BAR_CLASS, "font-mono text-[11px] text-muted-foreground", MIN_W_0)}>
      {editing !== null ? (
        <input ref={input} aria-label={t("filesPath")} value={editing}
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
            <button type="button" aria-haspopup="menu" aria-expanded={folder === ""} onClick={() => setFolder(folder === "" ? null : "")}
              className="shrink-0 rounded px-0.5 hover:bg-accent">Workspace</button>
            {parts.slice(0, -1).map((name, index) => {
              const path = parts.slice(0, index + 1).join("/");
              return <Fragment key={path}>
                <span aria-hidden>/</span>
                {canBrowse ? <button type="button" aria-haspopup="menu" aria-expanded={folder === path} title={name}
                  className={cn(MIN_W_0, "truncate rounded px-0.5 hover:bg-accent")}
                  onClick={() => setFolder(folder === path ? null : path)}>{name}</button>
                  : <span className={cn(MIN_W_0, "truncate")} title={name}>{name}</span>}
              </Fragment>;
            })}
            <span aria-hidden>/</span>
            <span className="max-w-[55%] truncate px-0.5 text-foreground" title={parts.at(-1)}>{parts.at(-1)}</span>
            {file?.lineRange && <span data-testid="file-line-range-badge" className="shrink-0 rounded bg-primary/20 px-1.5 text-[10px] text-primary">#L{file.lineRange}</span>}
            <button type="button" aria-label={t("filesEditPath")} onClick={() => setEditing(canonical ? encodeFile(canonical) : writablePath)}
              className={cn("h-5 min-w-5 cursor-text self-stretch", FLEX_1)} />
          </div>
          {data && <span className="shrink-0 pl-2 font-sans text-[10px]">{formatFileSize(data.size)}</span>}
          {updated && <span className="shrink-0 pl-2 font-sans text-[10px]">{t("updated", { time: formatRelative(updated, now) })}</span>}
        </>
      )}
      {folder !== null && <FolderMenu key={folder} start={{ machineAgent: 0, path: folder }} agentId={0}
        host={{ workspace, scope, choose }} onClose={() => setFolder(null)} />}
    </div>
  );
}
