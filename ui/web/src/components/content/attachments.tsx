"use client";

// meiva:note
// How a message's attachments are drawn. The timeline and the pending queue share these, so
// an attachment looks the same before and after it reaches the agent. Every message reads in
// one order: its quote, its attachments as they were added, then its text.

import { FileText } from "lucide-react";
import { useCallback, useRef, useState } from "react";

import { ImageLightbox } from "@/components/content/zoomable-image";
import { Spinner } from "@/components/ui/spinner";
import type { DrawnFile, TimelineUploadFile } from "@/lib/contracts/types";
import { useHostFileSave, useHostFileUrl } from "@/lib/context/host-file-url";
import { cn, formatFileSize, isRasterImageType } from "@/lib/format/utils";
import { FLEX, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import {
  getCachedImageDimensions,
  normalizeImageDimensions,
  setCachedImageDimensions,
  type ImageDimensions,
} from "@/lib/timeline/image-dimensions-cache";

const THUMBNAIL_MAX_WIDTH = 256;
const THUMBNAIL_MAX_HEIGHT = 192;
const COMPACT_FRAME = "relative block size-10 shrink-0 rounded border border-border";
const MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024;

function computeThumbnailBox(dims: ImageDimensions): ImageDimensions {
  const scale = Math.min(1, THUMBNAIL_MAX_WIDTH / dims.width, THUMBNAIL_MAX_HEIGHT / dims.height);
  return {
    width: Math.max(1, Math.round(dims.width * scale)),
    height: Math.max(1, Math.round(dims.height * scale)),
  };
}

function thumbnailFrameClass(compact: boolean, hasBox: boolean, loading: boolean): string {
  if (compact) {
    return cn(COMPACT_FRAME, loading && "bg-muted/30", OVERFLOW_HIDDEN);
  }
  if (hasBox) {
    return cn(
      "relative block max-w-[min(16rem,100%)] max-h-48 self-start rounded border border-border",
      loading && "bg-muted/30",
      OVERFLOW_HIDDEN,
    );
  }
  return cn(
    "relative block h-48 w-64 max-w-[min(16rem,100%)] self-start rounded border border-border",
    loading && "bg-muted/25",
    OVERFLOW_HIDDEN,
  );
}

// meiva:note
// Every thumbnail opens a lightbox on click instead of navigating away. `compact` is the
// fixed square a list row holds; without it the frame follows the image's own dimensions.
export function Thumbnail({
  src,
  alt,
  dimensions,
  downloadName,
  onError,
  compact = false,
}: {
  src: string;
  alt: string;
  dimensions?: { readonly width: number; readonly height: number } | null;
  downloadName?: string;
  onError?: () => void;
  compact?: boolean;
}) {
  // Click-to-zoom overlay: delegates to the shared edge-to-edge ImageLightbox portal
  // (no navigation away, Escape / backdrop / close button dismiss, Tab trapped inside
  // the modal, scroll locked, focus returned to the trigger button).
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const [lockedLayout, setLockedLayout] = useState<{ src: string; dims: ImageDimensions | null }>(
    () => ({
      src,
      dims: normalizeImageDimensions(dimensions) ?? getCachedImageDimensions(src),
    }),
  );
  const [loadedSrc, setLoadedSrc] = useState<string | null>(null);
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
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

  // meiva:note
  // Lock the thumbnail frame on first paint so network decode causes 0px vertical
  // shift: known dimensions (server metadata or session cache) reserve the exact
  // scaled aspect box; legacy uploads without dimensions stay inside a fixed
  // 256x192 box for the current mount while caching natural dimensions for later mounts.
  const box = !compact && resolvedDims ? computeThumbnailBox(resolvedDims) : null;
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
        className={cn(
          thumbnailFrameClass(compact, box !== null, !loaded && !failed),
          "cursor-zoom-in p-0",
        )}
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
            "block h-full w-full transition-opacity duration-150",
            compact ? "object-cover" : "object-contain",
            loaded ? "opacity-100" : "opacity-0",
          )}
        />
      </button>
      <ImageLightbox
        open={open}
        onClose={close}
        src={src}
        alt={alt}
        triggerRef={buttonRef}
        testId="attach-lightbox"
        imgCrossOrigin="use-credentials"
        imgLoading="lazy"
        dimensions={resolvedDims}
        downloadName={downloadName}
      />
    </>
  );
}

export interface AttachmentReader {
  readonly agent: string;
  readonly readAttachment?: (id: string, signal: AbortSignal) => Promise<Blob>;
}

// meiva:note
// A message's attachments in one row, drawn above its text. Images and other files stay mixed in
// the order they were added; nothing here sorts them by kind.
export function MessageAttachments({ images, imageDimensions, files, host, compact = false, className, testId }: {
  images?: readonly string[] | null;
  imageDimensions?: readonly (ImageDimensions | null)[] | null;
  files?: readonly DrawnFile[] | null;
  host?: AttachmentReader;
  compact?: boolean;
  className?: string | false;
  testId?: string;
}) {
  if (!images?.length && !files?.length) return null;
  return (
    <div
      data-testid={testId}
      className={cn("flex-wrap", compact ? "items-center gap-1.5" : "items-start gap-2", MIN_W_0, FLEX, className)}
    >
      {images?.map((src, idx) => (
        <Thumbnail key={src} src={src} alt={"attached image"} dimensions={imageDimensions?.[idx] ?? null} />
      ))}
      {files?.map((file, idx) => (
        // A sent file keeps its element when its URL changes from this page's name to the host's.
        <MessageAttachment key={`file-${idx}`} file={file} host={host} compact={compact} />
      ))}
    </div>
  );
}

// meiva:note
// The one element drawn for one attachment, in the timeline and in the pending queue: a
// thumbnail for an image small enough to show inline, a file card for anything else.
export function MessageAttachment({ file, host, compact = false }: {
  file: DrawnFile;
  host?: AttachmentReader;
  compact?: boolean;
}) {
  // The frame is always there, so the file keeps its element when the upload ends.
  return (
    <span data-testid="attachment" className={cn("relative max-w-full", MIN_W_0, FLEX)}>
      {file.url.startsWith("host-attachment:")
        ? <HostAttachment file={file} host={host} compact={compact} />
        : <UploadedFileCard file={file} compact={compact} />}
      {file.sending && (
        <span
          data-testid="attachment-sending"
          aria-label={`Uploading ${file.name}`}
          className={cn("pointer-events-none absolute inset-0 items-center justify-center rounded bg-background/50", FLEX)}
        >
          <Spinner className="size-4" />
        </span>
      )}
    </span>
  );
}

function HostAttachment({ file, host, compact }: {
  file: TimelineUploadFile;
  host: AttachmentReader | undefined;
  compact: boolean;
}) {
  const agent = String(host?.agent);
  const prefix = `host-attachment:${agent}:`;
  const id = file.url.startsWith(prefix) ? file.url.slice(prefix.length) : "";
  const read = host?.readAttachment;
  return read && id
    ? <ReadableAttachment file={file} agent={agent} id={id} read={read} compact={compact} />
    : <UploadedFileCard file={{ ...file, url: "" }} download compact={compact} />;
}

function ReadableAttachment({ file, agent, id, read, compact }: {
  file: TimelineUploadFile;
  agent: string;
  id: string;
  read: NonNullable<AttachmentReader["readAttachment"]>;
  compact: boolean;
}) {
  const [requested, setRequested] = useState(false);
  const inline = isRasterImageType(file.content_type) && file.size <= MAX_INLINE_IMAGE_BYTES;
  const preview = useHostFileUrl(agent, id, (signal) => read(id, signal), inline || requested);
  const save = useHostFileSave(preview.url);
  function download() {
    save.wait();
    if (preview.error) void preview.retry();
    else setRequested(true);
  }
  // Reserve the exact Thumbnail box (compact square or full scaled aspect box)
  // while the inline image blob is in flight so arrival causes 0px vertical shift.
  if (inline && preview.url === null && !preview.error) {
    const dims = normalizeImageDimensions({ width: file.width, height: file.height });
    const box = !compact && dims ? computeThumbnailBox(dims) : null;
    return (
      <span
        data-testid="attachment-loading"
        aria-label={file.name}
        style={
          box && dims
            ? { width: `${box.width}px`, aspectRatio: `${dims.width} / ${dims.height}` }
            : undefined
        }
        className={cn(thumbnailFrameClass(compact, box !== null, true), "items-center justify-center", FLEX)}
      >
        <Spinner className="size-4" />
      </span>
    );
  }
  return (
    <>
      {preview.url && !inline && <a ref={(anchor) => save.connect(anchor)} href={preview.url} download={file.name} hidden>{file.name}</a>}
      <UploadedFileCard file={{ ...file, url: preview.url ?? "" }} download compact={compact}
        onDownload={!inline && preview.url === null ? download : undefined} />
    </>
  );
}

function UploadedFileCard({ file, onDownload, download, compact }: {
  file: TimelineUploadFile;
  onDownload?: () => void;
  download?: boolean;
  compact: boolean;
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
        downloadName={file.name}
        dimensions={dims}
        compact={compact}
        onError={() => setImgFailed(true)}
      />
    );
  }
  const nameClass = cn("truncate font-mono font-medium", compact && "max-w-40", compact && MIN_W_0);
  return (
    <div
      data-testid="timeline-upload-file"
      className={cn(
        "items-center gap-2 rounded-md border border-border/70 bg-background/60 px-2.5 py-1.5 text-xs",
        compact && "max-w-full",
        compact && MIN_W_0,
        FLEX,
      )}
    >
      <FileText aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
      {file.url ? <a
        href={file.url}
        download={download ? file.name : undefined}
        target="_blank"
        // The referrer stays: a Host admits a download without a cookie on it (WebKit sends
        // nothing else that says which page asked).
        rel="noopener"
        className={cn(nameClass, "text-foreground underline-offset-2 hover:underline")}
      >
        {file.name}
      </a> : onDownload ? <button type="button" onClick={onDownload} className={cn(nameClass, "hover:underline")}>{file.name}</button>
        : <span className={nameClass}>{file.name}</span>}
      <span className="shrink-0 text-[11px] text-muted-foreground">
        {compact ? formatFileSize(file.size) : `${formatFileSize(file.size)} · ${file.content_type}`}
      </span>
    </div>
  );
}
