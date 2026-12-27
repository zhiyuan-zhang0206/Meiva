import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { getCachedImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { renderWithProviders } from "@/test-support/render";
import { Thumbnail, MessageAttachment } from "../attachments";
import { triggerImageDownload } from "../image-lightbox";
import {
  computeSwipeDismissOpacity,
  deriveDownloadFilename,
  isSafeDownloadUrl,
  shouldDismissSwipe,
} from "../lightbox-interactions";
import {
  DEFAULT_DETAIL_ZOOM,
  MAX_ZOOM,
  MIN_ZOOM,
  clampPan,
  computeDetailZoom,
  computeFitBaseSize,
  edgeToEdgeImageStyle,
  isSvgImageSource,
  zoomAroundPoint,
} from "../lightbox-model";
import { ImageLightbox, ZoomableImage } from "../zoomable-image";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function LightboxHarness({
  src,
  alt = "Sample image",
  dimensions = null,
  testId,
  imgCrossOrigin,
  imgLoading,
  isSvg,
  downloadName,
}: {
  src: string;
  alt?: string;
  dimensions?: { readonly width: number; readonly height: number } | null;
  testId?: string;
  imgCrossOrigin?: "anonymous" | "use-credentials" | "";
  imgLoading?: "eager" | "lazy";
  isSvg?: boolean;
  downloadName?: string;
}) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  return (
    <>
      <button type="button" data-testid="outside-btn">
        Outside
      </button>
      <button
        ref={triggerRef}
        type="button"
        data-testid="open-trigger"
        onClick={() => setOpen(true)}
      >
        Open
      </button>
      <ImageLightbox
        open={open}
        onClose={() => setOpen(false)}
        src={src}
        alt={alt}
        triggerRef={triggerRef}
        testId={testId}
        imgCrossOrigin={imgCrossOrigin}
        imgLoading={imgLoading}
        dimensions={dimensions}
        isSvg={isSvg}
        downloadName={downloadName}
      />
    </>
  );
}

function captureAnchorClicks() {
  const captured: { href: string | null; download: string | null; target: string | null }[] = [];
  const onDocClick = (event: MouseEvent) => {
    if (event.target instanceof HTMLAnchorElement) {
      captured.push({
        href: event.target.getAttribute("href"),
        download: event.target.getAttribute("download"),
        target: event.target.getAttribute("target"),
      });
      event.preventDefault();
    }
  };
  document.addEventListener("click", onDocClick);
  return {
    captured,
    dispose: () => document.removeEventListener("click", onDocClick),
  };
}

function setViewportSize(width: number, height: number) {
  Object.defineProperty(window, "innerWidth", { value: width, configurable: true });
  Object.defineProperty(window, "innerHeight", { value: height, configurable: true });
}

describe("lightbox-model pure geometry and gesture math", () => {
  it("detects SVG sources from flag, data URI, and .svg path", () => {
    expect(isSvgImageSource("blob:https://example.com/123", true)).toBe(true);
    expect(isSvgImageSource("data:image/svg+xml;utf8,<svg/>")).toBe(true);
    expect(isSvgImageSource("https://example.com/charts/plot.SVG?v=1#top")).toBe(true);
    expect(isSvgImageSource("https://example.com/assets/photo.png")).toBe(false);
    expect(isSvgImageSource("blob:https://example.com/123")).toBe(false);
  });

  it("caps small raster bitmaps at 2x natural pixels while keeping SVGs uncapped", () => {
    const ratio = 400 / 300;
    expect(edgeToEdgeImageStyle(ratio, { width: 400, height: 300 }, false)).toEqual({
      width: `min(var(--visual-viewport-width, 100vw), calc(var(--visual-viewport-height, 100dvh) * ${ratio}), 800px)`,
      height: `min(var(--visual-viewport-height, 100dvh), calc(var(--visual-viewport-width, 100vw) / ${ratio}), 600px)`,
    });
    expect(edgeToEdgeImageStyle(ratio, { width: 400, height: 300 }, true)).toEqual({
      width: `min(var(--visual-viewport-width, 100vw), calc(var(--visual-viewport-height, 100dvh) * ${ratio}))`,
      height: `min(var(--visual-viewport-height, 100dvh), calc(var(--visual-viewport-width, 100vw) / ${ratio}))`,
    });
    expect(edgeToEdgeImageStyle(0)).toBeUndefined();
    expect(edgeToEdgeImageStyle(-1)).toBeUndefined();
    expect(edgeToEdgeImageStyle(Number.NaN)).toBeUndefined();
    expect(edgeToEdgeImageStyle(Number.POSITIVE_INFINITY)).toBeUndefined();
  });

  it("computes fit base sizes matching CSS rules", () => {
    const vp = { width: 1280, height: 800 };
    expect(computeFitBaseSize({ width: 1600, height: 1000 }, vp, false)).toEqual({ width: 1280, height: 800 });
    expect(computeFitBaseSize({ width: 400, height: 300 }, vp, false)).toEqual({ width: 800, height: 600 });
    const svgBase = computeFitBaseSize({ width: 400, height: 300 }, vp, true)!;
    expect(svgBase.height).toBeCloseTo(800, 4);
    expect(svgBase.width).toBeCloseTo(800 * (400 / 300), 4);
    expect(computeFitBaseSize(null, vp, false)).toBeNull();
  });

  it("computes detail zoom clamped to [2, 4]", () => {
    expect(computeDetailZoom(null, null)).toBe(DEFAULT_DETAIL_ZOOM);
    expect(computeDetailZoom({ width: 400, height: 300 }, { width: 800, height: 600 })).toBe(2);
    expect(computeDetailZoom({ width: 2400, height: 1200 }, { width: 800, height: 400 })).toBe(3);
    expect(computeDetailZoom({ width: 6000, height: 3000 }, { width: 600, height: 300 })).toBe(4);
  });

  it("clamps pan inside viewport bounds and resists NaN/invalid geometry", () => {
    const base = { width: 1000, height: 600 };
    const vp = { width: 1280, height: 800 };
    expect(clampPan({ x: 120, y: -80 }, 1, base, vp)).toEqual({ x: 0, y: 0 });
    expect(clampPan({ x: 500, y: -400 }, 2, base, vp)).toEqual({ x: 360, y: -200 });
    expect(clampPan({ x: 100, y: 50 }, 1.2, { width: 800, height: 600 }, vp)).toEqual({ x: 0, y: 0 });
    expect(clampPan({ x: Number.NaN, y: Number.POSITIVE_INFINITY }, 2, base, vp)).toEqual({ x: 0, y: 0 });
    expect(clampPan({ x: 10, y: 10 }, 2, { width: 0, height: 600 }, vp)).toEqual({ x: 0, y: 0 });
    expect(clampPan({ x: 10, y: 10 }, 2, base, { width: Number.NaN, height: 800 })).toEqual({ x: 0, y: 0 });
  });

  it("preserves anchors, allows slow positive zoom from 1.0x, supports prevAnchor pinch, and resists NaN", () => {
    const vp = { width: 1280, height: 800 };
    const center = { x: 640, y: 400 };
    const base = { width: 1280, height: 800 };

    // Slow positive zoom from 1.0x -> 1.0075x must NOT snap back to 1.0x.
    const gentle = zoomAroundPoint({
      scale: 1,
      pan: { x: 0, y: 0 },
      nextScale: 1.0075,
      anchor: center,
      viewportCenter: center,
      base,
      viewport: vp,
    });
    expect(gentle.scale).toBeCloseTo(1.0075, 6);

    // Zooming out near 1.0x snaps cleanly back to fit.
    expect(
      zoomAroundPoint({
        scale: 1.05,
        pan: { x: 20, y: -15 },
        nextScale: 1.005,
        anchor: center,
        viewportCenter: center,
        base,
        viewport: vp,
      }),
    ).toEqual({ scale: MIN_ZOOM, pan: { x: 0, y: 0 } });

    // Pinch with moving midpoint (prevAnchor -> anchor) keeps image point exact.
    const prevAnchor = { x: 700, y: 360 };
    const anchor = { x: 760, y: 320 };
    const pinch = zoomAroundPoint({
      scale: 1,
      pan: { x: 0, y: 0 },
      nextScale: 2,
      anchor,
      prevAnchor,
      viewportCenter: center,
      base,
      viewport: vp,
    });
    const imgX = prevAnchor.x - center.x;
    const imgY = prevAnchor.y - center.y;
    expect(center.x + pinch.pan.x + imgX * pinch.scale).toBeCloseTo(anchor.x, 4);
    expect(center.y + pinch.pan.y + imgY * pinch.scale).toBeCloseTo(anchor.y, 4);

    // NaN/invalid inputs never yield NaN.
    const safe = zoomAroundPoint({
      scale: Number.NaN,
      pan: { x: Number.NaN, y: Number.POSITIVE_INFINITY },
      nextScale: Number.NaN,
      anchor: { x: Number.NaN, y: 300 },
      prevAnchor: { x: 500, y: Number.NaN },
      viewportCenter: center,
      base,
      viewport: vp,
    });
    expect(Number.isFinite(safe.scale)).toBe(true);
    expect(Number.isFinite(safe.pan.x)).toBe(true);
    expect(Number.isFinite(safe.pan.y)).toBe(true);

    // Clamps above MAX_ZOOM.
    expect(
      zoomAroundPoint({
        scale: 2,
        pan: { x: 0, y: 0 },
        nextScale: 99,
        anchor: center,
        viewportCenter: center,
        base,
        viewport: vp,
      }).scale,
    ).toBe(MAX_ZOOM);
  });

  it("evaluates swipe-down opacity, thresholds, safe download URLs, and filename sanitization", () => {
    expect(computeSwipeDismissOpacity(0, 844)).toBe(1);
    expect(computeSwipeDismissOpacity(200, 844)).toBeLessThan(1);
    expect(computeSwipeDismissOpacity(5000, 844)).toBe(0.15);
    expect(shouldDismissSwipe(95, 0.1)).toBe(false);
    expect(shouldDismissSwipe(96, 0)).toBe(true);
    expect(shouldDismissSwipe(40, 0.6)).toBe(true);
    expect(shouldDismissSwipe(10, 2.0)).toBe(false);

    expect(isSafeDownloadUrl("")).toBe(false);
    expect(isSafeDownloadUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeDownloadUrl("data:text/html,<script>1</script>")).toBe(false);
    expect(isSafeDownloadUrl("blob:https://example.com/id")).toBe(true);
    expect(isSafeDownloadUrl("data:image/png;base64,AAAA")).toBe(true);
    expect(isSafeDownloadUrl("https://example.com/a.png")).toBe(true);
    expect(isSafeDownloadUrl("/api/media?path=a.png")).toBe(true);
    expect(isSafeDownloadUrl("assets/a.png")).toBe(true);

    expect(deriveDownloadFilename("blob:x/1", "alt.png", "dir/report.svg", true)).toBe("report.svg");
    expect(deriveDownloadFilename("blob:x/1", "diagram.webp", undefined, false)).toBe("diagram.webp");
    expect(deriveDownloadFilename("https://example.com/a/b/shot%201.jpg?token=1", "attached image")).toBe("shot 1.jpg");
    expect(deriveDownloadFilename("data:image/jpeg;base64,abc", "My Chart", undefined, false)).toBe("My Chart.jpg");
    expect(deriveDownloadFilename("blob:x/1", "attached image", undefined, true)).toBe("image.svg");
    expect(deriveDownloadFilename("blob:x/1", "bad\u0000name\u001f.png")).toBe("badname.png");
    expect(deriveDownloadFilename("blob:x/1", "..", "..")).toBe("image.png");
    expect(deriveDownloadFilename("blob:x/1", "attached image", "a:b*c?.png")).toBe("a_b_c_.png");
  });
});

describe("ImageLightbox (unified edge-to-edge viewer)", () => {
  it("renders flush to the visual viewport with download and close pills and no framing chrome", () => {
    render(<LightboxHarness src="https://example.com/fresh-unknown.png" />);
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const img = dialog.querySelector("img")!;
    const downloadBtn = screen.getByTestId("image-lightbox-download");
    const closeBtn = screen.getByTestId("image-lightbox-close");

    expect(dialog.className).toContain("fixed left-0 top-0");
    expect(dialog.className).not.toContain("inset-0");
    expect(dialog.className).toContain("p-0");
    expect(dialog.className).toContain("touch-none");
    expect(dialog.className).toContain("h-[var(--visual-viewport-height,100dvh)]");
    expect(dialog.className).toContain("w-[var(--visual-viewport-width,100vw)]");

    expect(img.getAttribute("draggable")).toBe("false");
    expect(img.className).toContain("h-full");
    expect(img.className).toContain("w-full");
    expect(img.className).toContain("object-contain");
    expect(img.className).toContain("cursor-zoom-in");
    expect(img.className).not.toContain("max-h-[80vh]");
    expect(img.className).not.toContain("max-w-[80vw]");
    expect(img.className).not.toContain("rounded");
    expect(img.className).not.toContain("shadow-2xl");

    expect(downloadBtn.className).toContain("bg-black/50");
    expect(closeBtn.className).toContain("bg-black/50");
    expect(closeBtn.parentElement?.className).toContain("safe-area-inset-right");
    expect(closeBtn.parentElement?.className).toContain("safe-area-inset-top");
  });

  it("falls back to full-bleed contain when rounded dimensions yield a non-finite ratio", () => {
    render(
      <LightboxHarness
        src="https://example.com/tiny-height.png"
        dimensions={{ width: 100, height: 0.4 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));

    const img = screen.getByTestId("image-lightbox").querySelector("img")!;
    expect(img.className).toContain("h-full");
    expect(img.className).toContain("w-full");
    expect(img.getAttribute("style") ?? "").not.toContain("Infinity");
  });

  it("supports slow trackpad wheel, Firefox deltaMode=1 wheel, click zoom/reset, and ignores modifier shortcuts", () => {
    setViewportSize(1280, 800);
    render(
      <LightboxHarness
        src="https://example.com/zoom-test.png"
        dimensions={{ width: 1600, height: 1000 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const img = dialog.querySelector("img")!;

    // Slow trackpad deltaY = -2 must zoom above 1.0x.
    fireEvent.wheel(dialog, { deltaY: -2, deltaMode: 0, clientX: 640, clientY: 400 });
    expect(img.style.transform).toMatch(/scale\(1\.00\d+\)/);

    // Reset and verify Firefox line-mode wheel (deltaMode: 1).
    fireEvent.keyDown(window, { key: "0" });
    expect(img.style.transform).toBe("");
    fireEvent.wheel(dialog, { deltaY: -3, deltaMode: 1, clientX: 640, clientY: 400 });
    expect(img.style.transform).toMatch(/scale\(1\.1\d+\)/);

    // Reset and verify modifier keys do NOT trigger lightbox zoom/reset shortcuts.
    fireEvent.keyDown(window, { key: "0" });
    expect(img.style.transform).toBe("");
    fireEvent.keyDown(window, { key: "+", ctrlKey: true });
    fireEvent.keyDown(window, { key: "+", metaKey: true });
    fireEvent.keyDown(window, { key: "-", altKey: true });
    expect(img.style.transform).toBe("");

    // Unmodified + / - / 0 work.
    fireEvent.keyDown(window, { key: "+" });
    expect(img.style.transform).toContain("scale(1.35)");
    fireEvent.keyDown(window, { key: "0", metaKey: true });
    expect(img.style.transform).toContain("scale(1.35)");
    fireEvent.keyDown(window, { key: "-" });
    expect(img.style.transform).toBe("");

    // Click zooms to detail scale and second click resets.
    fireEvent.click(img, { clientX: 640, clientY: 400 });
    expect(img.style.transform).toContain("scale(2)");
    fireEvent.click(img);
    expect(img.style.transform).toBe("");
  });

  it("handles same-frame pinch without stale reads, avoids swipe dismiss on 2->1 lift, and keeps dragged backdrop release open", () => {
    setViewportSize(390, 844);
    render(
      <LightboxHarness
        src="https://example.com/pinch-test.png"
        dimensions={{ width: 1920, height: 1080 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const backdrop = screen.getByTestId("image-lightbox-backdrop");
    const img = dialog.querySelector("img")!;

    // Right-click mouse down is ignored completely.
    fireEvent.pointerDown(dialog, { pointerId: 9, pointerType: "mouse", button: 2, clientX: 195, clientY: 422 });
    fireEvent.pointerMove(dialog, { pointerId: 9, pointerType: "mouse", button: 2, clientX: 195, clientY: 560 });
    fireEvent.pointerUp(dialog, { pointerId: 9, pointerType: "mouse", button: 2, clientX: 195, clientY: 560 });
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();

    // Two-finger pinch spanning across the dark margin zooms in, then pinches back to fit.
    fireEvent.pointerDown(dialog, { pointerId: 1, pointerType: "touch", clientX: 145, clientY: 200 });
    fireEvent.pointerDown(dialog, { pointerId: 2, pointerType: "touch", clientX: 245, clientY: 200 });
    fireEvent.pointerMove(dialog, { pointerId: 2, pointerType: "touch", clientX: 345, clientY: 200 });
    expect(img.style.transform).toContain("scale(2)");
    fireEvent.pointerMove(dialog, { pointerId: 2, pointerType: "touch", clientX: 245, clientY: 200 });
    expect(img.style.transform).toBe("");

    // Lift one finger after pinching back to fit, drag down — must NOT trigger swipe dismiss.
    fireEvent.pointerUp(dialog, { pointerId: 2, pointerType: "touch", clientX: 245, clientY: 200 });
    fireEvent.pointerMove(dialog, { pointerId: 1, pointerType: "touch", clientX: 195, clientY: 420 });
    fireEvent.pointerUp(dialog, { pointerId: 1, pointerType: "touch", clientX: 195, clientY: 420 });
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();

    // Zoom in, drag out onto backdrop, release, and receive synthetic click on backdrop -> MUST stay open!
    fireEvent.keyDown(window, { key: "+" });
    fireEvent.pointerDown(dialog, { pointerId: 3, pointerType: "mouse", button: 0, clientX: 195, clientY: 422 });
    fireEvent.pointerMove(dialog, { pointerId: 3, pointerType: "mouse", button: 0, clientX: 120, clientY: 422 });
    fireEvent.pointerUp(dialog, { pointerId: 3, pointerType: "mouse", button: 0, clientX: 120, clientY: 422 });
    fireEvent.click(backdrop);
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();
  });

  it("refreshes viewport on reopen after resize while closed and does not steal focus when parent re-renders inline onClose", () => {
    setViewportSize(1280, 800);
    function RerenderParent() {
      const [open, setOpen] = useState(false);
      const [tick, setTick] = useState(0);
      const triggerRef = useRef<HTMLButtonElement>(null);
      return (
        <>
          <button ref={triggerRef} type="button" data-testid="open-trigger" onClick={() => setOpen(true)}>
            Open
          </button>
          <button type="button" data-testid="bump" onClick={() => setTick((v) => v + 1)}>
            {tick}
          </button>
          <ImageLightbox
            open={open}
            onClose={() => setOpen(false)}
            src="https://example.com/rerender.png"
            alt="Rerender"
            triggerRef={triggerRef}
            dimensions={{ width: 1280, height: 800 }}
          />
        </>
      );
    }

    render(<RerenderParent />);
    fireEvent.click(screen.getByTestId("open-trigger"));
    const downloadBtn = screen.getByTestId("image-lightbox-download");
    downloadBtn.focus();
    expect(document.activeElement).toBe(downloadBtn);

    // Parent re-renders with a new inline onClose closure -> focus must stay on downloadBtn.
    fireEvent.click(screen.getByTestId("bump"));
    expect(document.activeElement).toBe(downloadBtn);

    // Close, resize window while closed, then reopen -> swipe/pan math uses new viewport immediately.
    fireEvent.keyDown(window, { key: "Escape" });
    setViewportSize(800, 600);
    fireEvent.click(screen.getByTestId("open-trigger"));
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();
    const dialog = screen.getByTestId("image-lightbox");
    const img = dialog.querySelector("img")!;
    const dispatchTimedPointer = (type: "pointerdown" | "pointermove" | "pointerup", clientY: number, ts: number) => {
      const evt = new PointerEvent(type, {
        pointerId: 1,
        pointerType: "touch",
        clientX: 400,
        clientY,
        bubbles: true,
        cancelable: true,
      });
      Object.defineProperty(evt, "timeStamp", { value: ts });
      fireEvent(dialog, evt);
    };
    dispatchTimedPointer("pointerdown", 200, 100);
    dispatchTimedPointer("pointermove", 260, 400);
    expect(screen.getByTestId("image-lightbox-backdrop").style.opacity).toBe(
      String(computeSwipeDismissOpacity(60, 600)),
    );
    dispatchTimedPointer("pointerup", 260, 450);
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();
    expect(img.style.transform).toBe("");
  });

  it("traps Tab and Shift+Tab across download and close buttons", () => {
    render(<LightboxHarness src="https://example.com/focus-trap.png" />);
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const downloadBtn = screen.getByTestId("image-lightbox-download");
    const closeBtn = screen.getByTestId("image-lightbox-close");
    expect(document.activeElement).toBe(dialog);

    fireEvent.keyDown(dialog, { key: "Tab" });
    expect(document.activeElement).toBe(downloadBtn);
    fireEvent.keyDown(downloadBtn, { key: "Tab" });
    expect(document.activeElement).toBe(closeBtn);
    fireEvent.keyDown(closeBtn, { key: "Tab" });
    expect(document.activeElement).toBe(downloadBtn);
    fireEvent.keyDown(downloadBtn, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(closeBtn);
  });

  it("dismisses via backdrop, dialog, close button, and Escape while restoring focus", () => {
    render(<LightboxHarness src="https://example.com/dismiss.png" />);
    const trigger = screen.getByTestId("open-trigger");

    fireEvent.click(trigger);
    fireEvent.click(screen.getByTestId("image-lightbox-backdrop"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.activeElement).toBe(trigger);

    fireEvent.click(trigger);
    fireEvent.click(screen.getByTestId("image-lightbox"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    fireEvent.click(trigger);
    fireEvent.click(screen.getByTestId("image-lightbox-close"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    fireEvent.click(trigger);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("downloads safely: handles blob/data, fetch+blob dedup, empty src rejection, and HTML rejection", async () => {
    const cap = captureAnchorClicks();
    try {
      // 1. data:image URL downloads directly via the lightbox button.
      render(
        <LightboxHarness
          src="data:image/png;base64,AAAA"
          alt="attached image"
          downloadName="chart.png"
        />,
      );
      fireEvent.click(screen.getByTestId("open-trigger"));
      fireEvent.click(screen.getByTestId("image-lightbox-download"));
      await waitFor(() => expect(cap.captured).toHaveLength(1));
      expect(cap.captured[0]).toEqual({
        href: "data:image/png;base64,AAAA",
        download: "chart.png",
        target: null,
      });
      cleanup();

      // 2. Empty src and unsafe schemes do not trigger download.
      await triggerImageDownload({ src: "", alt: "empty", isSvg: false });
      await triggerImageDownload({ src: "javascript:alert(1)", alt: "xss", isSvg: false });
      expect(cap.captured).toHaveLength(1);

      // 3. text/html response is rejected and never saved as an image.
      const htmlFetch = vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response("<html><body>login</body></html>", {
            status: 200,
            headers: { "Content-Type": "text/html; charset=utf-8" },
          }),
        ),
      );
      await triggerImageDownload({
        src: "https://example.com/spa.png",
        alt: "spa",
        downloadName: "spa.png",
        isSvg: false,
        fetchFn: htmlFetch,
      });
      expect(htmlFetch).toHaveBeenCalledTimes(1);
      expect(cap.captured).toHaveLength(1);

      // 4. In-flight dedup lock prevents duplicate concurrent fetch+blob downloads.
      let resolveFetch!: (res: Response) => void;
      const imageFetch = vi.fn<typeof fetch>(
        () =>
          new Promise<Response>((resolve) => {
            resolveFetch = resolve;
          }),
      );
      const inFlight = { current: false };
      const first = triggerImageDownload({
        src: "https://example.com/pic.png",
        alt: "pic",
        downloadName: "pic.png",
        isSvg: false,
        fetchFn: imageFetch,
        inFlightRef: inFlight,
      });
      const second = triggerImageDownload({
        src: "https://example.com/pic.png",
        alt: "pic",
        downloadName: "pic.png",
        isSvg: false,
        fetchFn: imageFetch,
        inFlightRef: inFlight,
      });
      expect(imageFetch).toHaveBeenCalledTimes(1);
      resolveFetch(
        new Response(new Blob(["png"], { type: "image/png" }), {
          status: 200,
          headers: { "Content-Type": "image/png" },
        }),
      );
      await Promise.all([first, second]);
      expect(cap.captured).toHaveLength(2);
      expect(cap.captured[1].download).toBe("pic.png");
      expect(cap.captured[1].href).toMatch(/^blob:/);
      expect(inFlight.current).toBe(false);
    } finally {
      cap.dispose();
    }
  });

  it("updates natural dimensions on load and shares ImageLightbox with Thumbnail and ZoomableImage", () => {
    const onError = vi.fn();
    const src = "https://example.com/shared-portrait.png";
    render(
      <>
        <ZoomableImage src="https://example.com/zoomable.svg" alt="Vector" isSvg downloadName="vector.svg" />
        <Thumbnail
          src={src}
          alt="Attachment"
          downloadName="shot.png"
          dimensions={{ width: 640, height: 360 }}
          onError={onError}
        />
      </>,
    );

    fireEvent.click(screen.getByTestId("attach-thumbnail"));
    const attachLightbox = screen.getByTestId("attach-lightbox");
    const attachImg = attachLightbox.querySelector("img")!;
    expect(attachImg.getAttribute("crossorigin")).toBe("use-credentials");
    expect(attachImg.getAttribute("loading")).toBe("lazy");
    expect(attachImg.className).not.toContain("h-full");
    expect(attachImg.className).not.toContain("w-full");

    Object.defineProperty(attachImg, "naturalWidth", { value: 900, configurable: true });
    Object.defineProperty(attachImg, "naturalHeight", { value: 1950, configurable: true });
    fireEvent.load(attachImg);
    expect(getCachedImageDimensions(src)).toEqual({ width: 900, height: 1950 });

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("attach-lightbox")).toBeNull();

    fireEvent.click(screen.getByTestId("zoomable-image"));
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();
    expect(screen.getByTestId("image-lightbox-download")).toBeTruthy();
  });

  it("reserves exact thumbnail slots for non-compact ReadableAttachment while blob is loading and falls back on error", async () => {
    let resolveBlob!: (blob: Blob) => void;
    let rejectLegacy!: (err: Error) => void;
    const readAttachment = vi.fn((id: string) =>
      id === "known"
        ? new Promise<Blob>((resolve) => {
            resolveBlob = resolve;
          })
        : new Promise<Blob>((_, reject) => {
            rejectLegacy = reject;
          }),
    );

    renderWithProviders(
      <>
        <MessageAttachment
          host={{ agent: "7", readAttachment }}
          file={{
            name: "diagram.png",
            content_type: "image/png",
            size: 1024,
            url: "host-attachment:7:known",
            width: 800,
            height: 400,
          }}
        />
        <MessageAttachment
          host={{ agent: "7", readAttachment }}
          file={{
            name: "legacy.png",
            content_type: "image/png",
            size: 2048,
            url: "host-attachment:7:legacy",
          }}
        />
      </>,
    );

    const loaders = screen.getAllByTestId("attachment-loading");
    expect(loaders).toHaveLength(2);
    // Known dimensions reserve exact scaled 256x128 box matching Thumbnail.
    expect(loaders[0].style.width).toBe("256px");
    expect(loaders[0].style.aspectRatio).toBe("800 / 400");
    expect(screen.queryByTestId("timeline-upload-file")).toBeNull();
    // Missing dimensions reserve the fixed h-48 w-64 box matching Thumbnail.
    expect(loaders[1].className).toContain("h-48");
    expect(loaders[1].className).toContain("w-64");

    // Failed fetch gracefully falls back to the file card (never stuck spinning).
    rejectLegacy(new Error("boom"));
    await waitFor(() => {
      expect(screen.getByTestId("timeline-upload-file")).toBeTruthy();
    });
    // Still-loading known attachment keeps its reserved box.
    expect(screen.getAllByTestId("attachment-loading")).toHaveLength(1);

    resolveBlob(new Blob(["png"], { type: "image/png" }));
    await waitFor(() => {
      expect(screen.queryByTestId("attachment-loading")).toBeNull();
    });
    const thumb = screen.getByTestId("attach-thumbnail");
    expect(thumb.style.width).toBe("256px");
    expect(thumb.style.aspectRatio).toBe("800 / 400");
  });
});
