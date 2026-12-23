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
// MarkerBody, and error renders ErrorMarkerBody.

import { Fragment, memo, useMemo, useRef } from "react";

import { MessageAttachment, Thumbnail } from "@/components/content/attachments";
import { ChatMarkdown } from "@/components/content/markdown";
import { PythonCode } from "@/components/content/python-code";
import { useLiveChatView } from "@/lib/transport/transport-context";
import type { BackendTimelineItem, TimelineUploadFile } from "@/lib/contracts/types";
import type { ImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { repairStreamingMarkdown } from "@/lib/markdown/streaming-repair";
import { useMediaQuery } from "@/lib/layout/use-media-query";
import { useEdgeFadeHost, useStreamEdgeFade } from "@/lib/timeline/reveal/use-stream-edge-fade";
import { useStreamReveal } from "@/lib/timeline/reveal/use-stream-reveal";
import { cn } from "@/lib/format/utils";

import { TimelineItemImageBatch } from "./model/image-loading";
import { ErrorMarkerBody, harnessSwitchBody, MarkerBody } from "./markers";
import { peerSenderBadge, resolveSystemNoteVisual } from "./model/note-registry";
import { useSenderRoster } from "./sender-roster";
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

// meiva:note
// Attach item body: the caption lines rendered one per row, each delivered image's
// thumbnail directly under its own line (label1 → image1 → label2 → image2). Pairing is structural:
// `imageCaptions` holds the exact backend-generated caption line of each image (1:1 with `images`),
// so a line matches at most one image and skipped entries (no image, "not delivered" reason) fall
// through as plain rows. The leading notice line renders dimmed and small.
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
  const attachmentHost = useLiveChatView()?.continuation;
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
            // A sent file keeps its element when its URL changes from this page's name to the host's.
            <MessageAttachment key={`file-${idx}`} file={file} host={attachmentHost} />
          ))}
        </div>
      ) : null}
      {!imagesFirst ? imageRow : null}
    </>
  );
}

function PeerSender({ item }: { item: BackendTimelineItem }) {
  const badge = peerSenderBadge(item, useSenderRoster());
  return badge ? (
    <div
      data-testid="peer-sender-badge"
      className="inline-flex items-center rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground"
    >
      {badge}
    </div>
  ) : null;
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
        return (
          <TimelineItemImageBatch>
            <div className="space-y-1.5">
              <PeerSender item={item} />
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
