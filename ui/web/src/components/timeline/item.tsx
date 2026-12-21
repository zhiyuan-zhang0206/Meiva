"use client";

// meiva:note
// Per-item body renderer (ItemView). Human user messages render inside a clean
// right-aligned bubble with its display-ready payload,
// Meiva's agent_chat replies render as direct unboxed prose on the canvas, and
// secondary steps (thinking, code, output, inter-agent messages, notes) render
// inside collapsible TurnBlocks / the Live Activity Window through `./card` and
// `./row`.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
// meiva:note
//
// -- Color mapping -- lives entirely in `./card`:messageCardConfig. ItemView
// carries no per-kind border / background; it just emits the inner content
// (markdown / code / envelope / marker payload).
//
// system_marker renders inside a collapsible MessageCard for every non-silent
// family: lifecycle / memory / note render Markdown bodies,
// background_task / system_notice strip a leading status: prefix into
// MarkerBody, error renders ErrorMarkerBody, and unrecognized renders
// UnknownMarkerChip.

import { FileText } from "lucide-react";
import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { ChatMarkdown } from "@/components/content/markdown";
import { PythonCode } from "@/components/content/python-code";
import { Spinner } from "@/components/ui/spinner";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { useHostFileSave, useHostFileUrl } from "@/lib/context/host-file-url";
import type { BackendTimelineItem, TimelineUploadFile } from "@/lib/contracts/types";
import {
  getCachedImageDimensions,
  normalizeImageDimensions,
  setCachedImageDimensions,
  type ImageDimensions,
} from "@/lib/timeline/image-dimensions-cache";
import { repairStreamingMarkdown } from "@/lib/markdown/streaming-repair";
import { useMediaQuery } from "@/lib/layout/use-media-query";
import { useEdgeFadeHost, useStreamEdgeFade } from "@/lib/timeline/reveal/use-stream-edge-fade";
import { useStreamReveal } from "@/lib/timeline/reveal/use-stream-reveal";
import { cn, formatFileSize, isRasterImageType } from "@/lib/format/utils";

import { TimelineItemImageBatch } from "./model/image-loading";
import { ErrorMarkerBody, harnessSwitchBody, MarkerBody, UnknownMarkerChip } from "./markers";
import { peerSenderBadge, resolveSystemNoteVisual } from "./model/note-registry";
import { classifyMarker, isSilentMarker, stripStatusPrefix } from "./model/marker-classify";
import { isLiveReasoning } from "./model/reasoning-clock";
import { displayPayloadFor } from "./model/visibility";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";

// Cap how often a streaming item re-parses its content (markdown / Prism).
// One re-parse per 40ms window (~25 FPS) reads as live while removing the
// per-chunk parse storm that pegs the mobile main thread. The reveal hook
// (use-stream-reveal.ts) commits to React no more often than this.
//
// A FIXED window is not enough: the parse is O(payload length), so as a code
// block streams, each flush re-highlights the whole accumulated text — total
// work is quadratic and the main thread saturates (bench: a 33-line
// block ≈ 69ms/highlight ≈ 1.7s of main-thread work per streaming second at
// 25Hz, a 300-line block ≈ 11.8s/s). The window therefore widens linearly with
// payload length — one extra SSE window per 2400 bytes, capped at 1s — so a
// 300-line block re-parses ~1x/s while chat/reasoning keep the live 40ms
// cadence. Once the stream has settled and the reveal has flushed (<=250ms), the
// final text renders in full.
const STREAM_PARSE_INTERVAL_BASE_MS = 40;
const STREAM_PARSE_INTERVAL_MAX_MS = 1000;
const STREAM_PARSE_INTERVAL_BYTES_PER_STEP = 2400;

export function streamingParseIntervalMs(payloadLength: number): number {
  const steps = Math.ceil(payloadLength / STREAM_PARSE_INTERVAL_BYTES_PER_STEP);
  return Math.min(
    STREAM_PARSE_INTERVAL_MAX_MS,
    Math.max(STREAM_PARSE_INTERVAL_BASE_MS, steps * STREAM_PARSE_INTERVAL_BASE_MS),
  );
}

// meiva:note
// Raw `assistant_message` payloads preserve visibility markers in storage; Copy emits the
// stateless read-time display text (leaving External Bridge messages untouched verbatim).
export function copyPayloadFor(item: BackendTimelineItem): string {
  return displayPayloadFor(item);
}

const THUMBNAIL_MAX_WIDTH = 256;
const THUMBNAIL_MAX_HEIGHT = 192;

function computeThumbnailBox(dims: ImageDimensions): ImageDimensions {
  const scale = Math.min(1, THUMBNAIL_MAX_WIDTH / dims.width, THUMBNAIL_MAX_HEIGHT / dims.height);
  return {
    width: Math.max(1, Math.round(dims.width * scale)),
    height: Math.max(1, Math.round(dims.height * scale)),
  };
}

// meiva:note
// Attach items (attachMode) render through AttachContent: the backend caption
// lines interleave with their thumbnails (label → image → label → image), the
// leading notice line renders dimmed, and every thumbnail opens a lightbox on
// click instead of navigating away. Multimodal inbound_chat shares the same
// lightbox thumbnails.
// meiva:link meiva_harness/agent/messages/docs/message-format.md
function Thumbnail({
  src,
  alt,
  dimensions,
  onError,
}: {
  src: string;
  alt: string;
  dimensions?: { readonly width: number; readonly height: number } | null;
  onError?: () => void;
}) {
  // Click-to-zoom overlay: no navigation (the old
  // <a target="_blank"> opened the raw data-URI in a new tab). Click anywhere
  // on the backdrop (or the image) or press Escape to close. While open the
  // dialog holds focus (Tab is trapped — the dialog is the only focusable
  // node), background scroll is locked, and closing returns focus to the
  // trigger button.
  const [open, setOpen] = useState(false);
  const [lockedLayout, setLockedLayout] = useState<{ src: string; dims: ImageDimensions | null }>(
    () => ({
      src,
      dims: normalizeImageDimensions(dimensions) ?? getCachedImageDimensions(src),
    }),
  );
  const [loadedSrc, setLoadedSrc] = useState<string | null>(null);
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement | null>(null);

  let resolvedDims = lockedLayout.dims;
  if (lockedLayout.src !== src) {
    resolvedDims = normalizeImageDimensions(dimensions) ?? getCachedImageDimensions(src);
    setLockedLayout({ src, dims: resolvedDims });
  }

  const loaded = loadedSrc === src;
  const failed = failedSrc === src;

  const attachImgRef = useCallback(
    (node: HTMLImageElement | null) => {
      imgRef.current = node;
      if (node && node.complete && node.naturalWidth > 0 && node.naturalHeight > 0) {
        setCachedImageDimensions(src, node.naturalWidth, node.naturalHeight);
        setLoadedSrc((prev) => (prev === src ? prev : src));
      }
    },
    [src],
  );

  useEffect(() => {
    if (!open) return;
    const prevOverflow = document.body.style.overflow;
    const trigger = buttonRef.current;
    document.body.style.overflow = "hidden";
    dialogRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
      } else if (e.key === "Tab") {
        // meiva:note
        // Focus trap: keep Tab inside the modal instead of escaping to the
        // background content behind the overlay.
        e.preventDefault();
        dialogRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = prevOverflow;
      trigger?.focus();
    };
  }, [open]);

  // meiva:note
  // Lock the thumbnail frame on first paint so network decode causes 0px vertical
  // shift: known dimensions (server metadata or session cache) reserve the exact
  // scaled aspect box; legacy uploads without dimensions stay inside a fixed
  // 256x192 box for the current mount while caching natural dimensions for later mounts.
  const box = resolvedDims ? computeThumbnailBox(resolvedDims) : null;
  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        onClick={() => setOpen(true)}
        aria-label={alt}
        data-testid="attach-thumbnail"
        style={
          box && resolvedDims
            ? { width: `${box.width}px`, aspectRatio: `${resolvedDims.width} / ${resolvedDims.height}` }
            : undefined
        }
        className={
          box
            ? cn(
                "relative block max-w-[min(16rem,100%)] max-h-48 self-start rounded border border-border cursor-zoom-in p-0",
                !loaded && !failed && "bg-muted/30",
                OVERFLOW_HIDDEN,
              )
            : cn(
                "relative block h-48 w-64 max-w-[min(16rem,100%)] self-start rounded border border-border cursor-zoom-in p-0",
                !loaded && !failed && "bg-muted/25",
                OVERFLOW_HIDDEN,
              )
        }
      >
        {!loaded && !failed ? (
          <span
            data-testid="timeline-image-placeholder"
            aria-hidden="true"
            className={cn("pointer-events-none absolute inset-0 items-center justify-center", FLEX)}
          >
            <Spinner className="size-4" />
          </span>
        ) : null}
        {/* eslint-disable-next-line @next/next/no-img-element -- user upload / attach media, not a static asset */}
        <img
          ref={attachImgRef}
          src={src}
          alt={alt}
          width={resolvedDims?.width}
          height={resolvedDims?.height}
          crossOrigin="use-credentials"
          loading="eager"
          onLoad={(event) => {
            const el = event.currentTarget;
            if (el.naturalWidth > 0 && el.naturalHeight > 0) {
              setCachedImageDimensions(src, el.naturalWidth, el.naturalHeight);
            }
            setLoadedSrc(src);
          }}
          onError={() => {
            setFailedSrc(src);
            onError?.();
          }}
          className={cn(
            "block h-full w-full object-contain transition-opacity duration-150",
            loaded ? "opacity-100" : "opacity-0",
          )}
        />
      </button>
      {open
        ? createPortal(
            // meiva:note
            // Full-page image viewer: the
            // overlay must cover the whole viewport and sit above every
            // interactive control, and the enlarged image takes 60-80% of the
            // screen (big images scale down to fit, small ones keep their
            // natural size — contain, never stretched). It is mounted at
            // document.body (same pattern the Radix dialogs use), outside the
            // timeline's scroll container and its stacking contexts: inline,
            // the backdrop was once clipped to the row's box (~440x861 vs the
            // 1182x839 viewport) and the z-30 scroll-to-bottom button painted
            // above the z-50 backdrop.
            <div
              ref={dialogRef}
              role="dialog"
              aria-modal="true"
              aria-label={alt}
              data-testid="attach-lightbox"
              tabIndex={-1}
              onClick={() => setOpen(false)}
              className={cn("fixed inset-0 z-50 cursor-zoom-out items-center justify-center bg-black/80 p-4 outline-none", FLEX)}
            >
              {/* eslint-disable-next-line @next/next/no-img-element -- user upload / attach media, not a static asset */}
              <img
                src={src}
                alt={alt}
                crossOrigin="use-credentials"
                loading="lazy"
                className="max-h-[80vh] max-w-[80vw] rounded object-contain shadow-2xl"
              />
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

// meiva:note
// Attach item body: the caption lines rendered one per row, each delivered image's


// caption line of each image (1:1 with `images`), so a line matches at most one image and
// skipped entries (no image, "not delivered" reason) fall through as plain rows. The
// leading notice line renders dimmed and small.
// meiva:link meiva_harness/agent/messages/docs/message-format.md
function AttachContent({
  payload,
  images,
  imageDimensions,
  imageCaptions,
}: {
  payload: string;
  images: string[] | null;
  imageDimensions: (ImageDimensions | null)[] | null;
  imageCaptions: string[] | null;
}) {
  const lines = payload.split("\n");
  let imgIdx = 0;
  const rows = lines.map((line, i) => {
    const currentIdx = imgIdx;
    const hasImage = imageCaptions?.[currentIdx] === line;
    const src = hasImage && images != null ? images[imgIdx++] : null;
    const dims = hasImage ? (imageDimensions?.[currentIdx] ?? null) : null;
    // meiva:note
    // The backend always opens the payload with its notice line, and the envelope framing
    // is stripped before it reaches the timeline.
    // meiva:link meiva_harness/agent/messages/docs/message-format.md
    const isNotice = i === 0;
    return (
      <Fragment key={i}>
        <div
          className={cn(
            "whitespace-pre-wrap [overflow-wrap:anywhere] font-mono leading-relaxed m-0",
            isNotice
              ? "text-[11px] text-muted-foreground/70"
              : "text-[13px] text-foreground/90",
          )}
        >
          {line}
        </div>
        {src ? (
          <div className="mt-1">
            <Thumbnail src={src} alt={"attached image"} dimensions={dims} />
          </div>
        ) : null}
      </Fragment>
    );
  });
  // Safety net: an image whose caption never matched a line (defensive — the
  // backend contract guarantees alignment) still renders, so no thumbnail is
  // ever dropped.
  const trailingStart = imgIdx;
  const trailing = images?.slice(trailingStart) ?? [];
  return (
    <div className="space-y-1.5">
      {rows}
      {trailing.length ? (
        <div className={cn("items-start flex-wrap gap-2", FLEX)}>
          {trailing.map((src, offset) => (
            <Thumbnail
              key={src}
              src={src}
              alt={"attached image"}
              dimensions={imageDimensions?.[trailingStart + offset] ?? null}
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}

const MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024;

function HostUploadedFileCard({ file }: { file: TimelineUploadFile }) {
  const current = useLiveChatView()?.continuation;
  const key = String(current?.agent);
  const prefix = `host-attachment:${key}:`;
  const id = file.url.startsWith(prefix) ? file.url.slice(prefix.length) : "";
  const fetch = current?.readAttachment;
  const [requested, setRequested] = useState(false);
  const inline = isRasterImageType(file.content_type) && file.size <= MAX_INLINE_IMAGE_BYTES;
  const preview = useHostFileUrl(key, id, fetch && id && (inline || requested) ? (signal) => fetch(id, signal) : undefined);
  const save = useHostFileSave(preview.url);
  function download() {
    save.wait();
    if (preview.error) void preview.retry();
    else setRequested(true);
  }
  return (
    <>
      {preview.url && !inline && <a ref={(anchor) => save.connect(anchor)} href={preview.url} download={file.name} hidden>{file.name}</a>}
      <UploadedFileCard file={{ ...file, url: preview.url ?? "" }} download
        onDownload={fetch && id && !inline && preview.url === null ? download : undefined} />
    </>
  );
}

function UploadedFileCard({ file, onDownload, download }: {
  file: TimelineUploadFile;
  onDownload?: () => void;
  download?: boolean;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  const canPreviewImage =
    Boolean(file.url) && isRasterImageType(file.content_type) && file.size <= MAX_INLINE_IMAGE_BYTES;
  if (canPreviewImage && !imgFailed) {
    const dims = normalizeImageDimensions({ width: file.width, height: file.height });
    return (
      <Thumbnail
        src={file.url}
        alt={file.name}
        dimensions={dims}
        onError={() => setImgFailed(true)}
      />
    );
  }
  return (
    <div
      data-testid="timeline-upload-file"
      className={cn(
        "items-center gap-2 rounded-md border border-border/70 bg-background/60 px-2.5 py-1.5 text-xs",
        FLEX,
      )}
    >
      <FileText className="size-3.5 shrink-0 text-muted-foreground" />
      {file.url ? <a
        href={file.url}
        download={download ? file.name : undefined}
        target="_blank"
        rel="noopener noreferrer"
        className="truncate font-mono font-medium text-foreground underline-offset-2 hover:underline"
      >
        {file.name}
      </a> : onDownload ? <button type="button" onClick={onDownload} className="truncate font-mono font-medium hover:underline">{file.name}</button>
        : <span className="truncate font-mono font-medium">{file.name}</span>}
      <span className="shrink-0 text-[11px] text-muted-foreground">
        {formatFileSize(file.size)} · {file.content_type}
      </span>
    </div>
  );
}

function EnvelopeContent({
  payload,
  images,
  imageDimensions = null,
  files,
  source = null,
  attachMode = false,
  codeSurface = false,
  markdown = false,
  imageCaptions = null,
  imagesFirst = false,
}: {
  payload: string;
  images?: string[] | null;
  imageDimensions?: (ImageDimensions | null)[] | null;
  files?: TimelineUploadFile[] | null;
  source?: string | null;
  /** Attach items render their caption lines interleaved with thumbnails. */
  attachMode?: boolean;
  codeSurface?: boolean;
  /** The body is model-authored Markdown (compact summary, inter-agent message): render it through ChatMarkdown. */
  markdown?: boolean;
  /** Backend caption line per image (1:1 with `images`) — attach items only. */
  imageCaptions?: string[] | null;
  imagesFirst?: boolean;
}) {
  const body = payload;
  const showBody =
    Boolean(body) &&
    !(images?.length && (body === "[image]" || body === "[files]")) &&
    !((Boolean(files?.length) || source === "user") && body === "[files]");
  // Attach items render through AttachContent: per-image captions interleave
  // label → thumbnail; without captions (legacy checkpoints, caption-only
  // attaches) every image falls to the trailing row and the lines stay plain
  // rows — the old layout, minus the navigating <a> wrappers.
  if (attachMode) {
    return (
      <AttachContent
        payload={payload}
        images={images ?? null}
        imageDimensions={imageDimensions ?? null}
        imageCaptions={imageCaptions?.length ? imageCaptions : null}
      />
    );
  }
  const imageRow = images?.length ? (
    <div className={cn(!imagesFirst && showBody && "mt-2", "items-start flex-wrap gap-2", FLEX)}>
      {images.map((src, idx) => (
        <Thumbnail
          key={src}
          src={src}
          alt={"attached image"}
          dimensions={imageDimensions?.[idx] ?? null}
        />
      ))}
    </div>
  ) : null;
  return (
    <>
      {imagesFirst ? imageRow : null}
      {showBody ? (
        markdown ? (
          <div className={cn(imagesFirst && images?.length && "mt-2")}>
            <ChatMarkdown content={body} />
          </div>
        ) : (
          <pre
            className={cn(
              "whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[12px] leading-relaxed text-foreground/85 m-0",
              codeSurface && "rounded-md border border-border/50 bg-muted/45 dark:bg-black/20 px-2.5 py-2",
            )}
          >
            {body}
          </pre>
        )
      ) : null}
      {files?.length ? (
        <div className={cn("items-start flex-wrap gap-2", showBody && "mt-2", FLEX)}>
          {files.map((file, idx) => (
            file.url.startsWith("host-attachment:")
              ? <HostUploadedFileCard key={`${idx}:${file.url}`} file={file} />
              : <UploadedFileCard key={`${idx}:${file.url}`} file={file} />
          ))}
        </div>
      ) : null}
      {!imagesFirst ? imageRow : null}
    </>
  );
}

export const ItemView = memo(function ItemView({
  item,
}: {
  item: BackendTimelineItem;
}) {
  const liveChat = useLiveChatView();
  const current = liveChat?.continuation;
  const replySource = current && !item.partial && item.kind === "assistant_message"
    ? item.item_id
    : undefined;
  const openReplyFile = replySource || item.partial ? current?.openWorkspaceFile : undefined;
  // Display what the reveal has uncovered, not what has arrived: the store keeps
  // every received byte, this hook paces what the reader sees (see
  // reveal/controller.ts) and throttles React commits to the markdown / Prism parse
  // budget. The hook is called unconditionally (rules of hooks); `live` is false
  // for every other kind, so the text passes through untouched.
  const live =
    (item.kind === "assistant_message" && Boolean(item.partial) && !item.interrupted) ||
    isLiveReasoning(item);
  const renderPayload = displayPayloadFor(item);
  const { text: streamingPayload, revealing, caughtUp } = useStreamReveal(
    renderPayload,
    live,
    streamingParseIntervalMs(renderPayload.length),
  );
  const markdownPayload = useMemo(
    () => (revealing ? repairStreamingMarkdown(streamingPayload) : streamingPayload),
    [revealing, streamingPayload],
  );
  const bodyRef = useRef<HTMLDivElement>(null);
  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const edgeFadeHost = useEdgeFadeHost();
  useStreamEdgeFade(bodyRef, caughtUp, streamingPayload, reducedMotion ? null : edgeFadeHost);

  switch (item.kind) {
    case "user_message":
      return (
        <TimelineItemImageBatch>
          <EnvelopeContent
            payload={item.payload}
            images={item.images}
            imageDimensions={item.image_dimensions}
            files={item.files}
            source={item.source}
            imagesFirst
            markdown
          />
        </TimelineItemImageBatch>
      );
    case "assistant_message":
      return (
        <TimelineItemImageBatch>
          <div ref={bodyRef} data-quote-body className={cn("text-[14px] leading-[1.65]", OVERFLOW_HIDDEN)}>
            <ChatMarkdown
              content={markdownPayload}
              onOpenFile={openReplyFile ?
                (href, lineRange) => openReplyFile(href, lineRange, replySource) : undefined}
              userImages={liveChat ? {
                scope: `${current?.agent}:${current?.inspector?.node}`,
                workspace: openReplyFile ? current?.workspace : undefined,
                base: "", replyReference: true, sourceItemId: replySource,
              } : undefined}
            />
          </div>
          {item.files && item.files.length > 0 ? (
            <EnvelopeContent payload="" files={item.files} />
          ) : null}
        </TimelineItemImageBatch>
      );
    case "tool_call":
      return (
        <div ref={bodyRef} className="rounded-md border border-border/50 bg-muted/45 dark:bg-black/20 px-2.5 py-2">
          {item.source && item.source !== "execute_code" ? (
            <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[12px] leading-relaxed m-0 text-foreground/90 [--stream-edge-color:color-mix(in_oklab,var(--foreground)_90%,transparent)]">
              {streamingPayload}
            </pre>
          ) : (
            <PythonCode code={streamingPayload} copy={false} />
          )}
        </div>
      );
    case "reasoning":
      return (
        <TimelineItemImageBatch>
          <div
            ref={bodyRef}
            className="text-[12.5px] leading-relaxed text-muted-foreground/90 [--stream-edge-color:color-mix(in_oklab,var(--muted-foreground)_90%,transparent)]"
          >
            <ChatMarkdown content={markdownPayload} />
          </div>
        </TimelineItemImageBatch>
      );
    case "tool_call_output":
      return <EnvelopeContent payload={item.payload} codeSurface />;
    case "system_note": {
      if (item.note_type === "attach") {
        return (
          <EnvelopeContent
            payload={item.payload}
            images={item.images}
            imageDimensions={item.image_dimensions}
            attachMode
            imageCaptions={item.image_captions}
          />
        );
      }
      if (item.note_type === "compact_summary" || item.note_type === "compact_request") {
        return (
          <TimelineItemImageBatch>
            <EnvelopeContent
              payload={item.payload}
              images={item.images}
              imageDimensions={item.image_dimensions}
              markdown
            />
          </TimelineItemImageBatch>
        );
      }
      if (item.note_type === "peer_message") {
        const badge = peerSenderBadge(item);
        return (
          <TimelineItemImageBatch>
            <div className="space-y-1.5">
              {badge ? (
                <div
                  data-testid="peer-sender-badge"
                  className="inline-flex items-center rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground"
                >
                  {badge}
                </div>
              ) : null}
              <EnvelopeContent
                payload={item.payload}
                images={item.images}
                imageDimensions={item.image_dimensions}
                files={item.files}
                source={item.source}
                markdown
              />
            </div>
          </TimelineItemImageBatch>
        );
      }
      if (item.note_type === "question_answer" || item.note_type === "background_task") {
        return (
          <TimelineItemImageBatch>
            <MarkerBody payload={item.payload} markdown />
          </TimelineItemImageBatch>
        );
      }
      if (item.note_type && item.note_type !== "platform_notice") {
        const visual = resolveSystemNoteVisual(item);
        return (
          <TimelineItemImageBatch>
            <div data-testid={`system-note-${visual.descriptor.note_type}`}>
              <MarkerBody payload={item.payload} markdown />
            </div>
          </TimelineItemImageBatch>
        );
      }
      if (isSilentMarker(item.source, item.payload)) return null;
      if (item.source === "system:upload" || (item.files && item.files.length > 0)) {
        return (
          <TimelineItemImageBatch>
            <EnvelopeContent
              payload={item.payload}
              images={item.images}
              imageDimensions={item.image_dimensions}
              files={item.files}
              source={item.source}
              markdown
            />
          </TimelineItemImageBatch>
        );
      }
      const cls = classifyMarker(item.source, item.payload);
      if (cls.kind === "error") return <ErrorMarkerBody payload={item.payload} />;
      if (cls.kind === "unrecognized") {
        return <UnknownMarkerChip source={item.source} payload={item.payload} showHeading={false} />;
      }
      if (cls.kind === "background_task" || cls.kind === "system_notice") {
        return <MarkerBody payload={stripStatusPrefix(item.payload)} />;
      }
      return (
        <TimelineItemImageBatch>
          <MarkerBody
            payload={cls.kind === "harness_switch" ? harnessSwitchBody(item.payload) : item.payload}
            markdown
          />
        </TimelineItemImageBatch>
      );
    }
  }
  /* v8 ignore next 3 */
  const _exhaustive: never = item.kind;
  console.warn("[timeline] ItemView: unknown item kind", _exhaustive);
  return null;
},
// Custom comparator: ItemView is a pure function of its item, so the same item
// reference renders the same output. While a reply streams, only the last item
// changes and every preceding item skips re-render.
(prev, next) => prev.item === next.item,
);
