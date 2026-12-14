// meiva:note
// Workspace file viewer in SharedContextPanel for source code, Markdown, images, video, audio and PDF:
// line range highlighting (#L10 or #L10-L20), scrolling to the first highlighted line, copy controls.
"use client";

import { useQuery } from "@tanstack/react-query";
import { Download } from "lucide-react";
import { useTranslations } from "next-intl";
import { Highlight, type PrismTheme } from "prism-react-renderer";
import { useEffect, useMemo, useRef, useState } from "react";

import { CopyButton } from "@/components/content/copy-button";
import { isAudioExtension, isImageExtension, isVideoExtension, parseLineRange } from "@/components/content/file-path-utils";
import { ChatMarkdown } from "@/components/content/markdown";
import {
  markdownImageUrl,
  resolveWorkspaceFile,
  resolveWorkspaceReference,
} from "@/components/content/markdown-image-url";
import { ZoomableImage } from "@/components/content/zoomable-image";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { ScrollArea } from "@/components/ui/scroll-area";
import { isOngoingPath, useWorkspaceFileStore, type WorkspaceFileTarget } from "@/lib/context/workspace-file-store";
import { cn, formatFileSize } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { API_BASE } from "@/lib/transport/api-base";
import { useApi, type LiveWorkspaceFile } from "@/lib/transport/transport-context";
import { useOwnerFileSave, useOwnerFileUrl } from "@/lib/context/owner-file-url";
import type { OwnerWorkspace } from "@/lib/transport/frozen-chat/live";

const theme: PrismTheme = {
  plain: {
    color: "var(--foreground)",
    backgroundColor: "transparent",
  },
  styles: [
    { types: ["keyword"], style: { color: "var(--syntax-keyword)" } },
    { types: ["string", "char"], style: { color: "var(--syntax-string)" } },
    {
      types: ["comment"],
      style: { color: "var(--syntax-comment)", fontStyle: "italic" },
    },
    { types: ["number", "boolean"], style: { color: "var(--syntax-number)" } },
    { types: ["function", "decorator"], style: { color: "var(--syntax-function)" } },
    {
      types: ["builtin", "class-name"],
      style: { color: "var(--syntax-builtin)" },
    },
    { types: ["punctuation", "operator"], style: { color: "var(--syntax-punct)" } },
  ],
};

const EXTENSION_LANGUAGE_MAP: Record<string, string> = {
  ".py": "python",
  ".ts": "typescript",
  ".tsx": "tsx",
  ".js": "javascript",
  ".jsx": "jsx",
  ".mjs": "javascript",
  ".cjs": "javascript",
  ".json": "json",
  ".sql": "sql",
  ".sh": "bash",
  ".bash": "bash",
  ".zsh": "bash",
  ".toml": "toml",
  ".yaml": "yaml",
  ".yml": "yaml",
  ".css": "css",
  ".scss": "scss",
  ".html": "markup",
  ".htm": "markup",
  ".xml": "markup",
  ".svg": "markup",
  ".diff": "diff",
  ".patch": "diff",
  ".rs": "rust",
  ".go": "go",
};

type WorkspaceFileViewProps =
  | { agentId: number; target: WorkspaceFileTarget; operator?: undefined }
  | { agentId?: undefined; target: LiveWorkspaceFile;
      operator: { workspace: OwnerWorkspace; scope: string; choose: (file: string, lineRange?: string, sourceItemId?: string, via?: readonly string[]) => void } };

// meiva:note
// An open file follows its changes on its own (user ruling 2026-11-20: no refresh button): the file
// on show is read again on this interval while the page is visible, and media are not re-read.
export const FILE_REFRESH_MS = 10_000;

// meiva:note
// One file's reading area. The panel bar above owns the tabs and controls; the path bar its name.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function WorkspaceFileView({ agentId, target, operator }: WorkspaceFileViewProps) {
  const t = useTranslations("toUser");
  const client = useApi();
  const { openFile } = useWorkspaceFileStore();

  const hosted = operator === undefined && "agentId" in target;
  const ownerAgentId = hosted ? resolveWorkspaceFile(target.path, target.machineAgentId ?? agentId,
    { preserveExplicit: isOngoingPath(target, agentId) }).ownerAgentId : null;
  const requestPath = hosted ? resolveWorkspaceFile(target.path, target.machineAgentId ?? agentId,
    { preserveExplicit: isOngoingPath(target, agentId) }).requestPath : target.path;

  const sourceItemId = operator === undefined ? undefined : target.sourceItemId;
  const via = operator === undefined ? undefined : target.via;
  const nestedVia = sourceItemId ? [...(via ?? []), requestPath] : undefined;
  const fileKey = ["workspace-file", operator?.scope ?? ownerAgentId, requestPath];
  const query = useQuery({
    queryKey: sourceItemId === undefined ? fileKey : [...fileKey, sourceItemId, via],
    queryFn: ({ signal }) => {
      if (operator) return operator.workspace.content(requestPath, signal, sourceItemId, via);
      if (ownerAgentId === null) throw new Error("Missing workspace scope.");
      return client.getWorkspaceFile(ownerAgentId, requestPath, signal);
    },
    refetchInterval: (query) => (query.state.data?.binary === true ? false : FILE_REFRESH_MS),
    refetchOnMount: sourceItemId === undefined ? true : "always",
  });
  const { error, refetch } = query;
  const checkPending = sourceItemId !== undefined && !query.isFetchedAfterMount && query.isFetching;
  const isLoading = query.isLoading || checkPending;
  const data = checkPending || (sourceItemId !== undefined && error !== null) ? undefined : query.data;

  const parsedRange = useMemo(() => parseLineRange(target.lineRange), [target.lineRange]);
  const firstHighlightedLineRef = useRef<HTMLDivElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const namedAnchor = operator === undefined ? undefined : target.anchor;

  // meiva:note
  // The highlighted lines are brought into view once, when the file first arrives: the periodic
  // re-read must not pull a reader who scrolled away back to them.
  const scrolledToRange = useRef(false);
  const hasData = data !== undefined;
  useEffect(() => {
    if (scrolledToRange.current || !hasData) return;
    const anchor = namedAnchor && sectionRef.current ?
      [...sectionRef.current.querySelectorAll("[id]")].find((element) => element.id === namedAnchor) : undefined;
    const focus = parsedRange ? firstHighlightedLineRef.current : anchor;
    if (!focus) return;
    scrolledToRange.current = true;
    focus.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [parsedRange, namedAnchor, hasData]);

  const fallbackName = requestPath.split("/").pop() ?? requestPath;
  const fallbackDot = fallbackName.lastIndexOf(".");
  const ext =
    data?.extension ?? (fallbackDot >= 0 ? fallbackName.slice(fallbackDot).toLowerCase() : "");
  const isMarkdown = ext === ".md" || ext === ".markdown";
  const isImage = isImageExtension(ext);
  const isVideo = isVideoExtension(ext);
  const isAudio = isAudioExtension(ext);
  const isPdf = ext === ".pdf";
  const binary = data?.binary === true || isImage || isVideo || isAudio || isPdf;
  const [download, setDownload] = useState(false);
  const preview = useOwnerFileUrl(operator?.scope ?? "", JSON.stringify([requestPath, sourceItemId, via, data?.modified_at]),
    operator && data && (binary || download) ?
      (signal) => operator.workspace.file(requestPath, signal, sourceItemId, via) : undefined);
  const save = useOwnerFileSave(preview.url);
  function requestDownload() {
    save.wait();
    if (preview.error) void preview.retry();
    else setDownload(true);
  }
  const rawUrl = operator ? preview.url ?? undefined :
    `${API_BASE}/api/agents/${ownerAgentId}/files/raw?path=${encodeURIComponent(data?.path ?? requestPath)}`;

  const language = EXTENSION_LANGUAGE_MAP[ext] || "text";

  return (
    <section
      ref={sectionRef}
      id={operator ? "workspace-file-view" : undefined}
      data-testid="workspace-file-view"
      className={cn(FLEX, MIN_H_0, FLEX_COL, FLEX_1)}
      aria-label={operator ? data?.path ?? fallbackName : target.path}
    >
      <ScrollArea className={cn(MIN_H_0, FLEX_1)}>
        {isLoading ? (
          <div className={cn("items-center justify-center px-8 py-20", FLEX, FLEX_1)}>
            <Spinner className="size-4" label={t("loading")} />
          </div>
        ) : error ? (
          <div className="p-6 space-y-3 text-center">
            <InlineError>{error instanceof Error ? error.message : "Failed to read file"}</InlineError>
            <div>
              <button
                type="button"
                onClick={() => void refetch()}
                className="text-xs text-primary underline hover:opacity-80"
              >
                {t("refresh")}
              </button>
            </div>
          </div>
        ) : !data ? null : binary && operator && !rawUrl ? (
          <div className="p-6 text-center text-sm">
            {preview.error ? <InlineError>{errText(preview.error)}</InlineError> : <Spinner className="size-4" label={t("loading")} />}
          </div>
        ) : isMarkdown && !data.binary && (sourceItemId === undefined || parsedRange === null) ? (
          <div className="px-5 py-3.5 text-[13px] leading-[21px] text-foreground/90 dark:text-[#dfdcd6] [&>.chat-md>:first-child]:mt-0">
            <ChatMarkdown
              content={data.content}
              resolveImageUrl={operator ? undefined : (src) =>
                markdownImageUrl(resolveWorkspaceReference(target.path, src), ownerAgentId, API_BASE)
              }
              operatorImages={operator ? { scope: operator.scope, workspace: operator.workspace, base: data.path, sourceItemId, via: nestedVia, replyReference: true } : undefined}
              onOpenFile={(nextPath, nextLines) => {
                const path = operator ? nextPath : resolveWorkspaceReference(target.path, nextPath);
                if (operator) operator.choose(path, nextLines, sourceItemId, nestedVia);
                else if (ownerAgentId !== null) openFile({
                  agentId, machineAgentId: ownerAgentId, path, lineRange: nextLines,
                });
              }}
            />
          </div>
        ) : isImage ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            <ZoomableImage
              src={rawUrl ?? ""}
              alt={data.name}
              className="max-w-full max-h-[70vh] rounded border shadow-sm object-contain"
            />
          </div>
        ) : isVideo ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            <video
              controls
              preload="metadata"
              src={rawUrl}
              data-testid="workspace-video-player"
              className="max-w-full max-h-[70vh] rounded border shadow-sm"
            >
              <track kind="captions" />
            </video>
          </div>
        ) : isAudio ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            <audio controls preload="metadata" src={rawUrl} data-testid="workspace-audio-player" aria-label={t("filesAudio")} className="w-full max-w-xl">
              <track kind="captions" />
            </audio>
          </div>
        ) : isPdf ? (
          // meiva:note
          // The browser's own PDF viewer, in a frame the gateway serves under its passive policy.
          <iframe src={rawUrl} title={data.name} data-testid="workspace-pdf" className="h-[calc(100vh-8rem)] w-full border-0" />
        ) : data.binary ? (
          <div className={cn("items-center justify-center p-8 gap-3 text-center", FLEX, FLEX_COL)}>
            <div className="text-sm font-medium">{data.name}</div>
            <div className="text-xs text-muted-foreground">
              Binary file ({formatFileSize(data.size)})
            </div>
            {!operator && <a
              href={rawUrl}
              target="_blank"
              rel="noopener noreferrer"
              download={data.name}
              className="px-3 py-1.5 rounded text-xs bg-primary text-primary-foreground hover:opacity-90 inline-flex items-center gap-1.5"
            >
              <Download className="size-3.5" />
              <span>Download file</span>
            </a>}
          </div>
        ) : (
          <div className="group relative p-2">
            <div className="absolute right-4 top-4 z-10">
              <CopyButton text={data.content} label={data.name} />
            </div>
            <Highlight theme={theme} code={data.content} language={language}>
              {({ tokens, getTokenProps }) => (
                <ScrollArea showVerticalScrollbar={false} showHorizontalScrollbar viewportTestId="workspace-code-content">
                  <div className="w-max min-w-full font-mono text-[12px] leading-relaxed py-2">
                    {tokens.map((line, i) => {
                      const lineNumber = i + 1;
                      const isHighlighted =
                        parsedRange !== null &&
                        lineNumber >= parsedRange.start &&
                        lineNumber <= parsedRange.end;
                      const isFirstHighlighted =
                        parsedRange !== null && lineNumber === parsedRange.start;

                      return (
                        <div
                          key={i}
                          ref={isFirstHighlighted ? firstHighlightedLineRef : undefined}
                          data-line-number={lineNumber}
                          className={cn(
                            "items-stretch px-2 rounded-sm transition-colors",
                            FLEX,
                            isHighlighted && "bg-primary/15 border-l-2 border-primary -ml-2 pl-2",
                          )}
                        >
                          <span className="select-none pr-4 text-right text-muted-foreground/40 w-10 shrink-0 text-[11px]">
                            {lineNumber}
                          </span>
                          <span className="whitespace-pre">
                            {line.map((token, key) => (
                              <span key={key} {...getTokenProps({ token })} />
                            ))}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </ScrollArea>
              )}
            </Highlight>
          </div>
        )}
      </ScrollArea>
      {operator && data && (rawUrl ? (
        <a ref={(anchor) => save.connect(anchor)} className="px-5 pb-2 text-xs underline" href={rawUrl} download={data.name}>{t("downloadFile")}</a>
      ) : (
        <button className="px-5 pb-2 text-left text-xs underline" type="button" onClick={requestDownload}>{t("downloadFile")}</button>
      ))}
    </section>
  );
}

function errText(value: unknown): string {
  return value instanceof Error ? value.message : "Failed to read file";
}
