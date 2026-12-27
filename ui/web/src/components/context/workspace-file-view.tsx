// meiva:note
// Workspace file viewer in CurrentSharedContextPanel for source code, Markdown, images, video, audio and PDF:
// line range highlighting (#L10 or #L10-L20), scrolling to the first highlighted line, copy controls.
"use client";

import { useQuery } from "@tanstack/react-query";
import { Highlight, type PrismTheme } from "prism-react-renderer";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { CopyButton } from "@/components/content/copy-button";
import { isAudioExtension, isImageExtension, isVideoExtension, parseLineRange } from "@/components/content/file-path-utils";
import { ChatMarkdown } from "@/components/content/markdown";
import { ZoomableImage } from "@/components/content/zoomable-image";
import { codeQuoteFromRange } from "@/components/quote/code-selection";
import { HtmlQuotePopover, RangeQuotePopover } from "@/components/quote/quote-popover";
import { parentElement, quoteExcluded, selectionMarkdown } from "@/components/quote/selection-markdown";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { AgentUuid, ChatQuote } from "@/lib/contracts/types";
import { cn, formatFileSize } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { useSvgImageUrl } from "@/lib/context/host-file-url";
import { useWatchFile } from "@/lib/context/watched-files";
import { ApiError } from "@/lib/transport/api";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";
import type { HostWorkspace } from "@/lib/transport/host/live";
import { LOADING } from "@/lib/shared-copy";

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

interface WorkspaceFileViewProps {
  target: LiveWorkspaceFile;
  agentId?: AgentUuid;
  onQuote?: (quote: ChatQuote) => void;
  onIsDirectory?: () => void;
  user: { workspace: HostWorkspace; scope: string; choose: (file: string, lineRange?: string, sourceItemId?: string, via?: readonly string[]) => void };
}

// meiva:note
// A media element says only that it failed. Reading the file's details over the Chat API gets the
// node's reason; when that works, the bytes themselves could not be loaded or played. The failure
// belongs to one address and one read of the file: a later read tries the media again.
interface MediaFailure {
  url: string | undefined;
  readAt: number;
  reason: string;
}

// meiva:note
// Separate top-level cache key for HTML preview bearer grants so file metadata refreshes
// (`["workspace-file", ...]`) and file watches never mint a new token and reload the iframe.
// Margin below the gateway's 30-minute idle timeout.
export const HTML_PREVIEW_STALE_TIME_MS = 25 * 60 * 1000;

export function htmlPreviewQueryKey(
  scope: string,
  path: string,
  sourceItemId?: string,
  via?: readonly string[],
) {
  return [
    "workspace-html-preview",
    scope,
    path,
    ...(sourceItemId === undefined ? [] : [sourceItemId, via]),
  ] as const;
}

// meiva:note
// One file's reading area. The panel bar above owns the tabs and controls; the path bar its name.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
export function WorkspaceFileView({ target, agentId, onQuote, onIsDirectory, user }: WorkspaceFileViewProps) {

  const requestPath = target.path;
  const { sourceItemId, via } = target;
  const nestedVia = sourceItemId ? [...(via ?? []), requestPath] : undefined;
  // Synthetic `host-doc:` tags scope frontend cache entries for links from `to_user.md`;
  // only real timeline item IDs go onto durable file quotes.
  const realSourceItemId =
    sourceItemId && !sourceItemId.startsWith("host-doc:") ? sourceItemId : undefined;
  const realVia = realSourceItemId && via?.length ? via : undefined;
  const fileKey = ["workspace-file", user.scope, requestPath];
  const [failure, setFailure] = useState<MediaFailure | null>(null);
  const queryKey = sourceItemId === undefined ? fileKey : [...fileKey, sourceItemId, via];
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => user.workspace.content(requestPath, signal, sourceItemId, via),
    staleTime: 0,
    refetchOnWindowFocus: (query) => query.state.data?.binary !== true,
    refetchOnMount: "always",
  });
  const { error, refetch } = query;
  const isDirectoryError = error instanceof ApiError && error.code === "file_is_directory";
  useEffect(() => {
    if (isDirectoryError) onIsDirectory?.();
  }, [isDirectoryError, onIsDirectory]);
  const checkPending = sourceItemId !== undefined && !query.isFetchedAfterMount && query.isFetching;
  const isLoading = query.isLoading || checkPending;
  const data = checkPending || (sourceItemId !== undefined && error !== null) ? undefined : query.data;

  const parsedRange = useMemo(() => parseLineRange(target.lineRange), [target.lineRange]);
  const firstHighlightedLineRef = useRef<HTMLDivElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const namedAnchor = target.anchor;
  const htmlFileKey = `${user.scope}\0${requestPath}\0${sourceItemId ?? ""}\0${(via ?? []).join("\0")}`;
  const [loadedHtmlKey, setLoadedHtmlKey] = useState<string | null>(null);
  const isHtmlLoaded = loadedHtmlKey === htmlFileKey;

  // meiva:note
  // The highlighted lines are brought into view once, when the file first arrives: a later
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
  const isHtml = ext === ".html" || ext === ".htm";
  const isRenderedHtml = isHtml && parsedRange === null;
  const isImage = isImageExtension(ext);
  const isSvg = ext.toLowerCase() === ".svg";
  const isVideo = isVideoExtension(ext);
  const isAudio = isAudioExtension(ext);
  const isPdf = ext === ".pdf";
  const binary = data?.binary === true || isImage || isVideo || isAudio || isPdf;
  // Keep preview grants outside the file metadata key so Refresh and file watches
  // do not mint a new token (and force an iframe reload) when the file is unchanged
  // or only its ?v= stamp moved. Refresh explicitly refetches stale or failed grants,
  // with a margin below the gateway's 30-minute idle timeout.
  const preview = useQuery({
    queryKey: htmlPreviewQueryKey(user.scope, requestPath, sourceItemId, via),
    queryFn: ({ signal }) => user.workspace.preview(requestPath, signal, sourceItemId, via),
    enabled: isRenderedHtml && !!data && !error,
    staleTime: HTML_PREVIEW_STALE_TIME_MS,
  });
  const site = isRenderedHtml && data ? preview.data : undefined;
  const fragment = namedAnchor ? `#${encodeURIComponent(namedAnchor)}` : "";
  const htmlUrl = site && data ? `${site.url}?v=${encodeURIComponent(data.modified_at)}${fragment}` : undefined;
  useEffect(() => {
    const view = iframeRef.current?.ownerDocument.defaultView;
    if (!view || !site) return;
    const navigate = (event: MessageEvent<unknown>) => {
      const frame = iframeRef.current?.contentWindow;
      if (!frame || event.source !== frame) return;
      const next = htmlDestination(event.data, site.basePath);
      // The bridge has already resolved against the document. Replaying via here
      // would make the workspace path relative to the referring document again.
      if (next) user.choose(next, undefined, sourceItemId);
    };
    view.addEventListener("message", navigate);
    return () => view.removeEventListener("message", navigate);
  }, [site, user, sourceItemId]);

  const rawUrl = data && binary && !isRenderedHtml
    ? `${user.workspace.url(requestPath, sourceItemId, via)}&v=${encodeURIComponent(data.modified_at)}`
    : undefined;
  const svg = useSvgImageUrl(rawUrl, isSvg && Boolean(rawUrl), { staleTime: Infinity });
  const player = useReleasedMedia(rawUrl);
  const mediaReason = failure?.url === rawUrl && failure?.readAt === query.dataUpdatedAt ? failure.reason : null;
  const reportMediaFailure = useCallback(() => {
    const report = (reason: string) => setFailure({ url: rawUrl, readAt: query.dataUpdatedAt, reason });
    void user.workspace.content(requestPath, new AbortController().signal, sourceItemId, via).then(
      () => report("This file could not be loaded or played."),
      (error: unknown) => report(errText(error)),
    );
  }, [rawUrl, query.dataUpdatedAt, user.workspace, requestPath, sourceItemId, via]);
  const svgFailureReportedRef = useRef<string | null>(null);
  const svgAttemptKey = `${rawUrl ?? ""}\0${String(query.dataUpdatedAt)}`;
  useEffect(() => {
    if (!isSvg || !svg.error || svg.fetching || rawUrl === undefined) return;
    if (svgFailureReportedRef.current === svgAttemptKey) return;
    svgFailureReportedRef.current = svgAttemptKey;
    reportMediaFailure();
  }, [isSvg, svg.error, svg.fetching, rawUrl, svgAttemptKey, reportMediaFailure]);

  // meiva:note
  // An open file follows its changes on its own (the path bar also offers manual Refresh): the
  // Agent's Host reports them on the conversation's stream. Media are not re-read. An SVG is text,
  // so it is; after its image failed to load it waits for a Refresh as other media do.
  useWatchFile(
    user.scope,
    query.data?.binary !== true && mediaReason === null
      ? { path: requestPath, source_item_id: sourceItemId, via }
      : undefined,
    queryKey,
    query,
  );

  const language = EXTENSION_LANGUAGE_MAP[ext] || "text";
  const canQuoteFile = Boolean(
    onQuote &&
      agentId &&
      data &&
      mediaReason === null &&
      !isLoading &&
      !error &&
      (realSourceItemId !== undefined || data.root.kind === "workspace"),
  );
  const isMarkdownView =
    !isRenderedHtml &&
    Boolean(data) &&
    isMarkdown &&
    !data?.binary &&
    (sourceItemId === undefined || parsedRange === null);
  const isCodeView =
    !isRenderedHtml &&
    Boolean(data) &&
    !isMarkdownView &&
    !isImage &&
    !isVideo &&
    !isAudio &&
    !isPdf &&
    !data?.binary;

  const buildFileQuote = useCallback(
    (text: string, lineRange?: string): ChatQuote | null => {
      if (!agentId || !data) return null;
      return {
        kind: "file",
        source_agent_id: agentId,
        path: data.path,
        text,
        ...(lineRange ? { line_range: lineRange } : {}),
        ...(realSourceItemId ? { source_item_id: realSourceItemId } : {}),
        ...(realVia ? { via: [...realVia] } : {}),
      };
    },
    [agentId, data, realSourceItemId, realVia],
  );

  const resolveRangeQuote = useCallback(
    (range: Range, root: HTMLElement): ChatQuote | null => {
      const start = parentElement(range.startContainer);
      const end = parentElement(range.endContainer);
      if (!start || !end) return null;
      const mdBody = start.closest("[data-quote-body]");
      if (mdBody && root.contains(mdBody) && mdBody === end.closest("[data-quote-body]")) {
        if (start.closest(quoteExcluded) || end.closest(quoteExcluded)) return null;
        const text = selectionMarkdown(range, mdBody);
        return text ? buildFileQuote(text) : null;
      }
      const codeSnippet = codeQuoteFromRange(range, root, language);
      return codeSnippet ? buildFileQuote(codeSnippet.text, codeSnippet.lineRange) : null;
    },
    [buildFileQuote, language],
  );

  const handleHtmlQuote = useCallback(
    (text: string) => {
      const quote = buildFileQuote(text);
      if (quote) onQuote?.(quote);
    },
    [buildFileQuote, onQuote],
  );

  return (
    <section
      ref={sectionRef}
      id="workspace-file-view"
      data-testid="workspace-file-view"
      className={cn("relative", FLEX, MIN_H_0, FLEX_COL, FLEX_1)}
      aria-label={data?.path ?? fallbackName}
    >
      {isRenderedHtml && canQuoteFile && htmlUrl ? (
        <HtmlQuotePopover
          scope={sectionRef}
          iframeRef={iframeRef}
          resetKey={htmlUrl}
          onSelectText={handleHtmlQuote}
        />
      ) : canQuoteFile && (isMarkdownView || isCodeView) ? (
        <RangeQuotePopover
          scope={sectionRef}
          resolve={resolveRangeQuote}
          onQuote={onQuote}
        />
      ) : null}
      {isRenderedHtml && !isLoading && !error && data && mediaReason === null ? (
        // meiva:note
        // HTML files render in a sandboxed iframe over the scoped site URL (opaque origin CSP
        // on the response itself, plus the matching sandbox attribute here). Placed outside
        // ScrollArea so the embedded page owns its own scrolling at full height. Keep the frame
        // transparent (no bg-white) and hidden behind the theme-matched loading state until its
        // initial load finishes so dark mode never flashes white; same-file version refreshes keep the
        // frame visible. Under `.dark { color-scheme: dark }`, Chromium paints a white canvas for
        // embedded light/bare HTML documents once committed, preserving readable contrast.
        <>
          {preview.error ? (
            <div className="p-6 text-center">
              <InlineError>{errText(preview.error)}</InlineError>
              <button type="button" className="text-xs text-primary underline" onClick={() => void preview.refetch()}>Refresh</button>
            </div>
          ) : !isHtmlLoaded && (
            <div
              data-testid="workspace-html-loading"
              className={cn("pointer-events-none absolute inset-x-0 top-0 items-center justify-center px-8 py-20", FLEX)}
            >
              <Spinner className="size-4" label={LOADING} />
            </div>
          )}
          {htmlUrl && !preview.error && <iframe
            ref={iframeRef}
            src={htmlUrl}
            title={data.name}
            data-testid="workspace-html"
            sandbox="allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox"
            referrerPolicy="no-referrer"
            onLoad={() => setLoadedHtmlKey(htmlFileKey)}
            className={cn(FLEX_1, MIN_H_0, "w-full border-0 bg-transparent", !isHtmlLoaded && "invisible")}
          />}
        </>
      ) : (
        <ScrollArea className={cn(MIN_H_0, FLEX_1)}>
        {isLoading ? (
          <div className={cn("items-center justify-center px-8 py-20", FLEX, FLEX_1)}>
            <Spinner className="size-4" label={LOADING} />
          </div>
        ) : isDirectoryError ? null : error ? (
          <div className="p-6 space-y-3 text-center">
            <InlineError>{error instanceof Error ? error.message : "Failed to read file"}</InlineError>
            <div>
              <button
                type="button"
                onClick={() => void refetch()}
                className="text-xs text-primary underline hover:opacity-80"
              >
                {"Refresh"}
              </button>
            </div>
          </div>
        ) : !data ? null : mediaReason !== null ? (
          <div className="p-6 space-y-3 text-center">
            <InlineError>{mediaReason}</InlineError>
            <div>
              <button
                type="button"
                onClick={() => {
                  svgFailureReportedRef.current = null;
                  void refetch();
                  if (isSvg) void svg.retry();
                }}
                className="text-xs text-primary underline hover:opacity-80"
              >
                {"Refresh"}
              </button>
            </div>
          </div>
        ) : isMarkdown && !data.binary && (sourceItemId === undefined || parsedRange === null) ? (
          <div data-quote-body="" className="px-5 py-3.5 text-[13px] leading-[21px] text-foreground/90 dark:text-[#dfdcd6] [&>.chat-md>:first-child]:mt-0">
            <ChatMarkdown
              content={data.content}
              userImages={{ scope: user.scope, workspace: user.workspace, base: data.path, sourceItemId, via: nestedVia, replyReference: true }}
              onOpenFile={(nextPath, nextLines) => user.choose(nextPath, nextLines, sourceItemId, nestedVia)}
            />
          </div>
        ) : isImage ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            {isSvg && !svg.url ? (
              <div className={cn("items-center justify-center px-8 py-20", FLEX)}>
                <Spinner className="size-4" label={LOADING} />
              </div>
            ) : (
              <ZoomableImage
                src={(isSvg ? svg.url : rawUrl) ?? ""}
                alt={data.name}
                isSvg={isSvg}
                downloadName={data.name}
                onError={reportMediaFailure}
                className="max-w-full max-h-[70vh] rounded border shadow-sm object-contain"
              />
            )}
          </div>
        ) : isVideo ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            <video
              controls
              preload="metadata"
              ref={player}
              onError={reportMediaFailure}
              data-testid="workspace-video-player"
              className="max-w-full max-h-[70vh] rounded border shadow-sm"
            >
              <track kind="captions" />
            </video>
          </div>
        ) : isAudio ? (
          <div className={cn("items-center justify-center p-6", FLEX, FLEX_COL)}>
            <audio ref={player} controls preload="metadata" onError={reportMediaFailure} data-testid="workspace-audio-player" aria-label={"Audio"} className="w-full max-w-xl">
              <track kind="captions" />
            </audio>
          </div>
        ) : isPdf ? (
          // meiva:note
          // The browser's own PDF viewer, in a frame over the node's file URL.
          <iframe src={rawUrl} title={data.name} data-testid="workspace-pdf" className="h-[calc(100vh-8rem)] w-full border-0" />
        ) : data.binary ? (
          <div className={cn("items-center justify-center p-8 gap-3 text-center", FLEX, FLEX_COL)}>
            <div className="text-sm font-medium">{data.name}</div>
            <div className="text-xs text-muted-foreground">
              Binary file ({formatFileSize(data.size)})
            </div>
          </div>
        ) : (
          <div className="group relative p-2">
            <CopyButton text={data.content} label={data.name} position="top" />
            <Highlight theme={theme} code={data.content} language={language}>
              {({ tokens, getTokenProps }) => (
                <ScrollArea showVerticalScrollbar={false} showHorizontalScrollbar viewportTestId="workspace-code-content">
                  <div data-quote-code-body="" className="w-max min-w-full font-mono text-[12px] leading-relaxed py-2">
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
                          <span data-code-line="" className="whitespace-pre">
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
      )}
    </section>
  );
}

function errText(value: unknown): string {
  return value instanceof Error ? value.message : "Failed to read file";
}

// A browser keeps loading a removed player until it is collected, so the player's source is
// taken away with it: that ends the request, and the Hosts stop reading the file.
function useReleasedMedia(url: string | undefined) {
  return useCallback(
    (player: HTMLMediaElement | null) => {
      if (!player || url === undefined) return;
      player.setAttribute("src", url);
      return () => {
        player.removeAttribute("src");
        player.load();
      };
    },
    [url],
  );
}

// The iframe can forge messages. Treat the decoded site path as literal names,
// never as another URL (including a second round of percent-decoding or ~/).
function htmlDestination(message: unknown, base: string): string | undefined {
  if (!message || typeof message !== "object" || !("type" in message) ||
      message.type !== "meiva:html-navigate" || !("path" in message)) return;
  const { path } = message;
  const anchor = "anchor" in message ? message.anchor : undefined;
  if (typeof path !== "string" || !path || path.startsWith("/") || path.startsWith("~") ||
      path.includes("\\") || path.split("/").some((part) => part === "." || part === "..") ||
      (anchor !== undefined && typeof anchor !== "string")) return;
  const full = base ? `${base.replace(/\/$/, "")}/${path}` : path;
  if (/[\p{Cc}\p{Cs}]/u.test(full) || (anchor && /[\p{Cc}\p{Cs}]/u.test(anchor))) return;
  const link = full.split("/").map(encodeURIComponent).join("/");
  return anchor ? `${link}#${encodeURIComponent(anchor)}` : link;
}
