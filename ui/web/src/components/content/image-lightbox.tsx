"use client";

import { Download, X } from "lucide-react";
import type { ComponentPropsWithoutRef, PointerEvent as ReactPointerEvent, RefObject } from "react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import {
  computeSwipeDismissOpacity,
  deriveDownloadFilename,
  shouldDismissSwipe,
} from "./lightbox-interactions";
import {
  CLICK_SLOP_PX,
  KEYBOARD_ZOOM_STEP,
  MIN_ZOOM,
  PAN_EPSILON,
  clampPan,
  computeDetailZoom,
  computeFitBaseSize,
  edgeToEdgeImageStyle,
  isSvgImageSource,
  zoomAroundPoint,
  type LightboxPoint,
  type LightboxSize,
} from "./lightbox-model";
import { cn } from "@/lib/format/utils";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import {
  getCachedImageDimensions,
  normalizeImageDimensions,
  setCachedImageDimensions,
  type ImageDimensions,
} from "@/lib/timeline/image-dimensions-cache";

export { edgeToEdgeImageStyle } from "./lightbox-model";

interface LightboxViewState {
  readonly key: string;
  readonly scale: number;
  readonly pan: LightboxPoint;
  readonly swipeY: number;
  readonly interacting: boolean;
  readonly dragging: boolean;
}

const DEFAULT_VIEW_BASE = {
  scale: MIN_ZOOM,
  pan: { x: 0, y: 0 },
  swipeY: 0,
  interacting: false,
  dragging: false,
} as const;

type GestureMode = "none" | "pending" | "pan" | "swipe" | "pinch";

interface GestureState {
  mode: GestureMode;
  startPoint: LightboxPoint;
  startPan: LightboxPoint;
  lastY: number;
  lastTime: number;
  velocityY: number;
  moved: boolean;
  pinchPrevDist: number;
  pinchPrevMid: LightboxPoint;
  suppressClick: boolean;
}

function makeGestureState(): GestureState {
  return {
    mode: "none",
    startPoint: { x: 0, y: 0 },
    startPan: { x: 0, y: 0 },
    lastY: 0,
    lastTime: 0,
    velocityY: 0,
    moved: false,
    pinchPrevDist: 0,
    pinchPrevMid: { x: 0, y: 0 },
    suppressClick: false,
  };
}

function readViewportSize(): LightboxSize {
  if (typeof window === "undefined") {
    return { width: 1280, height: 800 };
  }
  const vv = window.visualViewport;
  const width = vv && Number.isFinite(vv.width) && vv.width > 0 ? vv.width : window.innerWidth;
  const height = vv && Number.isFinite(vv.height) && vv.height > 0 ? vv.height : window.innerHeight;
  return { width, height };
}

function twoPointerMetrics(points: Iterable<LightboxPoint>): { dist: number; mid: LightboxPoint } | null {
  const iter = points[Symbol.iterator]();
  const a = iter.next();
  const b = iter.next();
  if (a.done || b.done) return null;
  const dx = b.value.x - a.value.x;
  const dy = b.value.y - a.value.y;
  return {
    dist: Math.hypot(dx, dy),
    mid: { x: (a.value.x + b.value.x) / 2, y: (a.value.y + b.value.y) / 2 },
  };
}

function clickDownloadAnchor(href: string, filename: string, openInNewTab = false): void {
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = filename;
  if (openInNewTab) {
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
  }
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

async function triggerImageDownload({
  src,
  alt,
  downloadName,
  isSvg,
  imgCrossOrigin,
}: {
  src: string;
  alt: string;
  downloadName?: string;
  isSvg: boolean;
  imgCrossOrigin?: ComponentPropsWithoutRef<"img">["crossOrigin"];
}): Promise<void> {
  const filename = deriveDownloadFilename(src, alt, downloadName, isSvg);
  const lower = src.trim().toLowerCase();
  if (lower.startsWith("blob:") || lower.startsWith("data:")) {
    clickDownloadAnchor(src, filename);
    return;
  }
  try {
    const response = await fetch(src, {
      credentials: imgCrossOrigin === "use-credentials" ? "include" : "same-origin",
    });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    clickDownloadAnchor(objectUrl, filename);
    window.setTimeout(() => {
      URL.revokeObjectURL(objectUrl);
    }, 1000);
  } catch {
    clickDownloadAnchor(src, filename, true);
  }
}

export function ImageLightbox({
  open,
  onClose,
  src,
  alt,
  triggerRef,
  testId = "image-lightbox",
  imgCrossOrigin,
  imgLoading,
  dimensions,
  isSvg,
  downloadName,
}: {
  open: boolean;
  onClose: () => void;
  src: string;
  alt: string;
  triggerRef: RefObject<HTMLElement | null>;
  testId?: string;
  imgCrossOrigin?: ComponentPropsWithoutRef<"img">["crossOrigin"];
  imgLoading?: ComponentPropsWithoutRef<"img">["loading"];
  dimensions?: ImageDimensions | null;
  isSvg?: boolean;
  downloadName?: string;
}) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const pointersRef = useRef<Map<number, LightboxPoint>>(new Map());
  const gestureRef = useRef<GestureState>(makeGestureState());
  const wheelSettleTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [loaded, setLoaded] = useState<{ src: string; size: LightboxSize } | null>(null);
  const [viewport, setViewport] = useState<LightboxSize>(readViewportSize);

  const viewKey = `${open ? "1" : "0"}:${src}`;
  const [rawView, setRawView] = useState<LightboxViewState>({
    key: viewKey,
    ...DEFAULT_VIEW_BASE,
  });
  const view: LightboxViewState =
    rawView.key === viewKey ? rawView : { key: viewKey, ...DEFAULT_VIEW_BASE };

  const initialDims = normalizeImageDimensions(dimensions) ?? getCachedImageDimensions(src);
  const naturalSize: LightboxSize | null = (loaded?.src === src ? loaded.size : null) ?? initialDims;
  const resolvedIsSvg = isSvgImageSource(src, isSvg);
  const ratio = naturalSize ? naturalSize.width / naturalSize.height : null;
  const imgStyle = ratio !== null ? edgeToEdgeImageStyle(ratio, naturalSize, resolvedIsSvg) : undefined;
  const baseSize = computeFitBaseSize(naturalSize, viewport, resolvedIsSvg);

  const stateRef = useRef({ view, viewport, naturalSize, baseSize });
  useLayoutEffect(() => {
    stateRef.current = { view, viewport, naturalSize, baseSize };
  });

  const updateView = useCallback(
    (updater: (prev: LightboxViewState) => Omit<LightboxViewState, "key">) => {
      setRawView((prev) => {
        const current = prev.key === viewKey ? prev : { key: viewKey, ...DEFAULT_VIEW_BASE };
        const next = updater(current);
        return { key: viewKey, ...next };
      });
    },
    [viewKey],
  );

  const applyZoomAt = useCallback(
    (nextScale: number, anchor: LightboxPoint, interacting: boolean) => {
      const { view: cur, viewport: vp, baseSize: base } = stateRef.current;
      const result = zoomAroundPoint({
        scale: cur.scale,
        pan: cur.pan,
        nextScale,
        anchor,
        viewportCenter: { x: vp.width / 2, y: vp.height / 2 },
        base,
        viewport: vp,
      });
      updateView(() => ({
        scale: result.scale,
        pan: result.pan,
        swipeY: 0,
        interacting,
        dragging: false,
      }));
    },
    [updateView],
  );

  const resetView = useCallback(() => {
    updateView(() => ({ ...DEFAULT_VIEW_BASE }));
  }, [updateView]);

  const recordNaturalRatio = useCallback(
    (node: HTMLImageElement | null) => {
      if (!node?.complete) return;
      const w = node.naturalWidth;
      const h = node.naturalHeight;
      if (w > 0 && h > 0 && Number.isFinite(w / h) && w / h > 0) {
        setCachedImageDimensions(src, w, h);
        setLoaded((prev) =>
          prev?.src === src && prev.size.width === w && prev.size.height === h
            ? prev
            : { src, size: { width: w, height: h } },
        );
      }
    },
    [src],
  );

  useEffect(() => {
    if (!open) return;
    pointersRef.current.clear();
    gestureRef.current = makeGestureState();

    const trigger = triggerRef.current;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";

    const handleResize = () => {
      const nextVp = readViewportSize();
      setViewport(nextVp);
      const { naturalSize: nat } = stateRef.current;
      const nextBase = computeFitBaseSize(nat, nextVp, resolvedIsSvg);
      updateView((cur) => ({
        ...cur,
        pan: clampPan(cur.pan, cur.scale, nextBase, nextVp),
      }));
    };

    const vv = window.visualViewport;
    window.addEventListener("resize", handleResize);
    vv?.addEventListener("resize", handleResize);

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
        return;
      }
      if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        const { view: cur, viewport: vp } = stateRef.current;
        applyZoomAt(cur.scale * KEYBOARD_ZOOM_STEP, { x: vp.width / 2, y: vp.height / 2 }, false);
        return;
      }
      if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        const { view: cur, viewport: vp } = stateRef.current;
        applyZoomAt(cur.scale / KEYBOARD_ZOOM_STEP, { x: vp.width / 2, y: vp.height / 2 }, false);
        return;
      }
      if (event.key === "0") {
        event.preventDefault();
        resetView();
        return;
      }
      if (event.key === "Tab") {
        const dialog = dialogRef.current;
        if (!dialog) return;
        const focusables = Array.from(
          dialog.querySelectorAll<HTMLElement>(
            'button:not([disabled]):not([tabindex="-1"]), [href], [tabindex]:not([tabindex="-1"])',
          ),
        );
        event.preventDefault();
        if (focusables.length === 0) {
          dialog.focus();
          return;
        }
        const active = document.activeElement;
        const idx = active instanceof HTMLElement ? focusables.indexOf(active) : -1;
        const nextIdx = event.shiftKey
          ? (idx <= 0 ? focusables.length - 1 : idx - 1)
          : (idx < 0 || idx === focusables.length - 1 ? 0 : idx + 1);
        focusables[nextIdx].focus();
      }
    };

    window.addEventListener("keydown", onKeyDown);
    dialogRef.current?.focus();

    const dialogEl = dialogRef.current;
    const onWheel = (event: WheelEvent) => {
      if (event.deltaY === 0) return;
      event.preventDefault();
      const { view: cur } = stateRef.current;
      const sensitivity = event.ctrlKey ? 0.01 : 0.0025;
      const factor = Math.exp(-event.deltaY * sensitivity);
      applyZoomAt(cur.scale * factor, { x: event.clientX, y: event.clientY }, true);
      if (wheelSettleTimerRef.current !== null) {
        clearTimeout(wheelSettleTimerRef.current);
      }
      wheelSettleTimerRef.current = setTimeout(() => {
        wheelSettleTimerRef.current = null;
        updateView((prev) => ({ ...prev, interacting: false }));
      }, 120);
    };
    dialogEl?.addEventListener("wheel", onWheel, { passive: false });

    return () => {
      if (wheelSettleTimerRef.current !== null) {
        clearTimeout(wheelSettleTimerRef.current);
        wheelSettleTimerRef.current = null;
      }
      window.removeEventListener("resize", handleResize);
      vv?.removeEventListener("resize", handleResize);
      window.removeEventListener("keydown", onKeyDown);
      dialogEl?.removeEventListener("wheel", onWheel);
      document.body.style.overflow = previousOverflow;
      if (trigger && (trigger instanceof HTMLButtonElement || trigger.tabIndex >= 0)) {
        trigger.focus();
      }
    };
  }, [open, onClose, triggerRef, resolvedIsSvg, applyZoomAt, resetView, updateView]);

  const handlePointerDown = (event: ReactPointerEvent<HTMLImageElement>) => {
    if (event.pointerType === "mouse" && event.button !== 0) return;
    pointersRef.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // Synthetic pointer events in test environments may not support pointer capture.
    }
    const g = gestureRef.current;
    if (pointersRef.current.size === 2) {
      const pinch = twoPointerMetrics(pointersRef.current.values());
      if (pinch) {
        g.mode = "pinch";
        g.pinchPrevDist = pinch.dist;
        g.pinchPrevMid = pinch.mid;
        g.moved = true;
        g.suppressClick = true;
        updateView((cur) => ({ ...cur, interacting: true, dragging: false }));
      }
      return;
    }
    if (pointersRef.current.size === 1) {
      const { view: cur } = stateRef.current;
      g.mode = "pending";
      g.startPoint = { x: event.clientX, y: event.clientY };
      g.startPan = cur.pan;
      g.lastY = event.clientY;
      g.lastTime = event.timeStamp;
      g.velocityY = 0;
      g.moved = false;
      g.suppressClick = false;
    }
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLImageElement>) => {
    if (!pointersRef.current.has(event.pointerId)) return;
    pointersRef.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    const g = gestureRef.current;

    if (g.mode === "pinch" && pointersRef.current.size >= 2) {
      const pinch = twoPointerMetrics(pointersRef.current.values());
      if (pinch && g.pinchPrevDist > 0 && pinch.dist > 0) {
        const { view: cur, viewport: vp, baseSize: base } = stateRef.current;
        const zoomed = zoomAroundPoint({
          scale: cur.scale,
          pan: cur.pan,
          nextScale: cur.scale * (pinch.dist / g.pinchPrevDist),
          anchor: pinch.mid,
          viewportCenter: { x: vp.width / 2, y: vp.height / 2 },
          base,
          viewport: vp,
        });
        const movedPan = clampPan(
          {
            x: zoomed.pan.x + (pinch.mid.x - g.pinchPrevMid.x),
            y: zoomed.pan.y + (pinch.mid.y - g.pinchPrevMid.y),
          },
          zoomed.scale,
          base,
          vp,
        );
        updateView(() => ({
          scale: zoomed.scale,
          pan: movedPan,
          swipeY: 0,
          interacting: true,
          dragging: false,
        }));
        g.pinchPrevDist = pinch.dist;
        g.pinchPrevMid = pinch.mid;
      }
      return;
    }

    if (pointersRef.current.size !== 1) return;
    const dx = event.clientX - g.startPoint.x;
    const dy = event.clientY - g.startPoint.y;
    if (Math.hypot(dx, dy) >= CLICK_SLOP_PX) {
      g.moved = true;
    }

    const { view: cur, viewport: vp, baseSize: base } = stateRef.current;
    if (g.mode === "pending") {
      if (cur.scale > PAN_EPSILON) {
        if (g.moved) {
          g.mode = "pan";
        }
      } else if (event.pointerType === "touch" && dy > 8 && dy > Math.abs(dx) * 1.2) {
        g.mode = "swipe";
      }
    }

    if (g.mode === "pan") {
      const nextPan = clampPan(
        { x: g.startPan.x + dx, y: g.startPan.y + dy },
        cur.scale,
        base,
        vp,
      );
      updateView((prev) => ({
        ...prev,
        pan: nextPan,
        swipeY: 0,
        interacting: true,
        dragging: true,
      }));
    } else if (g.mode === "swipe") {
      const dt = Math.max(1, event.timeStamp - g.lastTime);
      g.velocityY = (event.clientY - g.lastY) / dt;
      g.lastY = event.clientY;
      g.lastTime = event.timeStamp;
      updateView((prev) => ({
        ...prev,
        swipeY: Math.max(0, dy),
        interacting: true,
        dragging: false,
      }));
    }
  };

  const handlePointerEnd = (event: ReactPointerEvent<HTMLImageElement>) => {
    if (!pointersRef.current.has(event.pointerId)) return;
    pointersRef.current.delete(event.pointerId);
    try {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    } catch {
      // Ignore missing capture in synthetic test events.
    }
    const g = gestureRef.current;
    if (g.mode === "pinch") {
      if (pointersRef.current.size === 1) {
        const remaining = pointersRef.current.values().next().value;
        if (remaining) {
          const { view: cur } = stateRef.current;
          g.mode = cur.scale > PAN_EPSILON ? "pan" : "pending";
          g.startPoint = remaining;
          g.startPan = cur.pan;
          g.suppressClick = true;
          updateView((prev) => ({ ...prev, interacting: cur.scale > PAN_EPSILON, dragging: cur.scale > PAN_EPSILON }));
          return;
        }
      }
      g.mode = "none";
      g.suppressClick = true;
      updateView((prev) => ({ ...prev, interacting: false, dragging: false }));
      return;
    }

    if (g.mode === "swipe") {
      const { view: cur } = stateRef.current;
      const shouldClose = event.type === "pointerup" && shouldDismissSwipe(cur.swipeY, g.velocityY);
      g.mode = "none";
      g.suppressClick = true;
      if (shouldClose) {
        onClose();
        return;
      }
      updateView((prev) => ({ ...prev, swipeY: 0, interacting: false, dragging: false }));
      return;
    }

    if (g.mode === "pan") {
      g.mode = "none";
      g.suppressClick = true;
      updateView((prev) => ({ ...prev, interacting: false, dragging: false }));
      return;
    }

    g.mode = "none";
    if (g.moved) {
      g.suppressClick = true;
    }
  };

  const handleImageClick = (event: React.MouseEvent<HTMLImageElement>) => {
    event.stopPropagation();
    const g = gestureRef.current;
    if (g.suppressClick) {
      g.suppressClick = false;
      return;
    }
    const { view: cur, naturalSize: nat, baseSize: base } = stateRef.current;
    if (cur.scale > PAN_EPSILON) {
      resetView();
      return;
    }
    const detailZoom = computeDetailZoom(nat, base);
    applyZoomAt(detailZoom, { x: event.clientX, y: event.clientY }, false);
  };

  if (!open) return null;

  const isZoomed = view.scale > PAN_EPSILON;
  const translateX = view.pan.x;
  const translateY = view.pan.y + view.swipeY;
  const hasTransform = view.scale !== MIN_ZOOM || translateX !== 0 || translateY !== 0;
  const transformValue = hasTransform
    ? `translate3d(${translateX}px, ${translateY}px, 0) scale(${view.scale})`
    : undefined;
  const backdropOpacity = view.swipeY > 0 ? computeSwipeDismissOpacity(view.swipeY, viewport.height) : 1;

  return createPortal(
    // meiva:note
    // Full-viewport image viewer portalled to document.body to escape scroll/stacking
    // containment. Bitmaps cap auto-upscale at 2x natural pixels while SVGs and large
    // images scale flush to the visual viewport; click toggles fit vs detail zoom anchored
    // at the pointer, wheel/pinch zoom continuously, dragging pans when zoomed, touch
    // swipe-down dismisses at fit scale, and right-click image saving stays native.
    // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-noninteractive-element-interactions
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={alt || "Open image"}
      data-testid={testId}
      tabIndex={-1}
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          event.stopPropagation();
          onClose();
        }
      }}
      className={cn(
        "fixed left-0 top-0 z-50 h-[var(--visual-viewport-height,100dvh)] w-[var(--visual-viewport-width,100vw)] touch-none items-center justify-center p-0 outline-none",
        FLEX,
        OVERFLOW_HIDDEN,
      )}
    >
      <button
        type="button"
        tabIndex={-1}
        aria-label={"Close image"}
        data-testid="image-lightbox-backdrop"
        style={{ opacity: backdropOpacity }}
        onClick={(event) => {
          event.stopPropagation();
          onClose();
        }}
        className={cn(
          "absolute inset-0 cursor-zoom-out bg-black/80",
          !view.interacting && "transition-opacity duration-150 ease-out",
        )}
      />
      {/* eslint-disable-next-line @next/next/no-img-element, jsx-a11y/click-events-have-key-events, jsx-a11y/no-noninteractive-element-interactions -- arbitrary user/workspace image URL; keyboard controls live on window */}
      <img
        ref={recordNaturalRatio}
        src={src}
        alt={alt}
        draggable={false}
        crossOrigin={imgCrossOrigin}
        loading={imgLoading}
        onLoad={(event) => recordNaturalRatio(event.currentTarget)}
        onClick={handleImageClick}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerEnd}
        onPointerCancel={handlePointerEnd}
        style={{
          ...imgStyle,
          transform: transformValue,
          transformOrigin: "center center",
        }}
        className={cn(
          "relative block select-none object-contain",
          imgStyle === undefined && "h-full w-full",
          isZoomed ? (view.dragging ? "cursor-grabbing" : "cursor-grab") : "cursor-zoom-in",
          !view.interacting && "transition-transform duration-150 ease-out",
        )}
      />
      <div className={cn("absolute right-[max(0.75rem,env(safe-area-inset-right))] top-[max(0.75rem,env(safe-area-inset-top))] z-10 items-center gap-2", FLEX)}>
        <button
          type="button"
          aria-label={"Download image"}
          title={"Download original"}
          data-testid="image-lightbox-download"
          onClick={(event) => {
            event.stopPropagation();
            void triggerImageDownload({
              src,
              alt,
              downloadName,
              isSvg: resolvedIsSvg,
              imgCrossOrigin,
            });
          }}
          className="rounded-full bg-black/50 p-2 text-white/90 backdrop-blur-sm transition-colors hover:bg-black/70 hover:text-white"
        >
          <Download className="size-5" />
        </button>
        <button
          type="button"
          aria-label={"Close image"}
          title={"Close"}
          data-testid="image-lightbox-close"
          onClick={(event) => {
            event.stopPropagation();
            onClose();
          }}
          className="rounded-full bg-black/50 p-2 text-white/90 backdrop-blur-sm transition-colors hover:bg-black/70 hover:text-white"
        >
          <X className="size-5" />
        </button>
      </div>
    </div>,
    document.body,
  );
}
