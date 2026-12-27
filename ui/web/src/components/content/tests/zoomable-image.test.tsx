import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { getCachedImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { Thumbnail } from "../attachments";
import {
  computeSwipeDismissOpacity,
  deriveDownloadFilename,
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
    // Large matched 16:10 fills viewport.
    expect(computeFitBaseSize({ width: 1600, height: 1000 }, vp, false)).toEqual({ width: 1280, height: 800 });
    // Small raster caps at 2x.
    expect(computeFitBaseSize({ width: 400, height: 300 }, vp, false)).toEqual({ width: 800, height: 600 });
    // Small SVG stretches to touch top/bottom edges.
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

  it("clamps pan inside viewport bounds and resets at fit scale", () => {
    const base = { width: 1000, height: 600 };
    const vp = { width: 1280, height: 800 };
    expect(clampPan({ x: 120, y: -80 }, 1, base, vp)).toEqual({ x: 0, y: 0 });
    // At 2x, image is 2000x1200 -> maxX = (2000-1280)/2 = 360, maxY = (1200-800)/2 = 200.
    expect(clampPan({ x: 500, y: -400 }, 2, base, vp)).toEqual({ x: 360, y: -200 });
    expect(clampPan({ x: 100, y: 50 }, 1.2, { width: 800, height: 600 }, vp)).toEqual({ x: 0, y: 0 });
  });

  it("keeps the anchor point fixed during zoomAroundPoint", () => {
    const vp = { width: 1280, height: 800 };
    const center = { x: 640, y: 400 };
    const base = { width: 1280, height: 800 };
    const anchor = { x: 800, y: 300 };
    const result = zoomAroundPoint({
      scale: 1,
      pan: { x: 0, y: 0 },
      nextScale: 2,
      anchor,
      viewportCenter: center,
      base,
      viewport: vp,
    });
    expect(result.scale).toBe(2);
    // Point on image under anchor at scale=1 is (anchor - center).
    const imageX = anchor.x - center.x;
    const imageY = anchor.y - center.y;
    expect(center.x + result.pan.x + imageX * result.scale).toBeCloseTo(anchor.x, 4);
    expect(center.y + result.pan.y + imageY * result.scale).toBeCloseTo(anchor.y, 4);

    // Near 1x snaps cleanly back to fit.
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

  it("evaluates swipe-down opacity and dismiss thresholds", () => {
    expect(computeSwipeDismissOpacity(0, 844)).toBe(1);
    expect(computeSwipeDismissOpacity(200, 844)).toBeLessThan(1);
    expect(computeSwipeDismissOpacity(5000, 844)).toBe(0.15);
    expect(shouldDismissSwipe(95, 0.1)).toBe(false);
    expect(shouldDismissSwipe(96, 0)).toBe(true);
    expect(shouldDismissSwipe(40, 0.6)).toBe(true);
    expect(shouldDismissSwipe(10, 2.0)).toBe(false);
  });

  it("derives sanitized download filenames with expected priority", () => {
    expect(deriveDownloadFilename("blob:x/1", "alt.png", "dir/report.svg", true)).toBe("report.svg");
    expect(deriveDownloadFilename("blob:x/1", "diagram.webp", undefined, false)).toBe("diagram.webp");
    expect(deriveDownloadFilename("https://example.com/a/b/shot%201.jpg?token=1", "attached image")).toBe("shot 1.jpg");
    expect(deriveDownloadFilename("data:image/jpeg;base64,abc", "My Chart", undefined, false)).toBe("My Chart.jpg");
    expect(deriveDownloadFilename("blob:x/1", "attached image", undefined, true)).toBe("image.svg");
    expect(deriveDownloadFilename("data:image/png;base64,abc", "image")).toBe("image.png");
    expect(deriveDownloadFilename("blob:x/1", "bad\u0000name\u001f.png")).toBe("badname.png");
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
    expect(downloadBtn.className).toContain("rounded-full");
    expect(closeBtn.className).toContain("bg-black/50");
    expect(closeBtn.className).toContain("rounded-full");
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

  it("toggles fit vs detail zoom on click, zooms on wheel and keyboard, and resets on 0", () => {
    render(
      <LightboxHarness
        src="https://example.com/zoom-test.png"
        dimensions={{ width: 1600, height: 1000 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const img = dialog.querySelector("img")!;

    // Click zooms to detail scale (and does not close).
    fireEvent.click(img, { clientX: 640, clientY: 400 });
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();
    expect(img.style.transform).toContain("scale(2)");
    expect(img.className).toContain("cursor-grab");

    // Second click resets to fit.
    fireEvent.click(img);
    expect(img.style.transform).toBe("");
    expect(img.className).toContain("cursor-zoom-in");

    // Wheel zooms in.
    fireEvent.wheel(dialog, { deltaY: -120, clientX: 640, clientY: 400 });
    expect(img.style.transform).toContain("scale(");

    // Keyboard 0 resets, + zooms in, - zooms out.
    fireEvent.keyDown(window, { key: "0" });
    expect(img.style.transform).toBe("");
    fireEvent.keyDown(window, { key: "+" });
    expect(img.style.transform).toContain("scale(1.35)");
    fireEvent.keyDown(window, { key: "-" });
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

  it("triggers download with derived filename for blob/data URLs", async () => {
    const captured: { href: string | null; download: string | null }[] = [];
    const onDocClick = (event: MouseEvent) => {
      if (event.target instanceof HTMLAnchorElement) {
        captured.push({
          href: event.target.getAttribute("href"),
          download: event.target.getAttribute("download"),
        });
        event.preventDefault();
      }
    };
    document.addEventListener("click", onDocClick);
    try {
      render(
        <LightboxHarness
          src="data:image/png;base64,AAAA"
          alt="attached image"
          downloadName="chart.png"
        />,
      );
      fireEvent.click(screen.getByTestId("open-trigger"));
      fireEvent.click(screen.getByTestId("image-lightbox-download"));

      await waitFor(() => {
        expect(captured).toHaveLength(1);
      });
      expect(captured[0]).toEqual({
        href: "data:image/png;base64,AAAA",
        download: "chart.png",
      });
    } finally {
      document.removeEventListener("click", onDocClick);
    }
  });

  it("dismisses on touch swipe-down past threshold at fit scale", () => {
    render(
      <LightboxHarness
        src="https://example.com/swipe.png"
        dimensions={{ width: 900, height: 1600 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));
    const img = screen.getByTestId("image-lightbox").querySelector("img")!;

    fireEvent.pointerDown(img, { pointerId: 1, pointerType: "touch", clientX: 195, clientY: 300 });
    fireEvent.pointerMove(img, { pointerId: 1, pointerType: "touch", clientX: 195, clientY: 430 });
    expect(img.style.transform).toContain("translate3d(0px, 130px, 0)");
    fireEvent.pointerUp(img, { pointerId: 1, pointerType: "touch", clientX: 195, clientY: 430 });
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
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
});
