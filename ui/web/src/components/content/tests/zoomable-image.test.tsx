import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { getCachedImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { Thumbnail } from "../attachments";
import { edgeToEdgeImageStyle, ImageLightbox, ZoomableImage } from "../zoomable-image";

afterEach(cleanup);

function LightboxHarness({
  src,
  alt = "Sample image",
  dimensions = null,
  testId,
  imgCrossOrigin,
  imgLoading,
}: {
  src: string;
  alt?: string;
  dimensions?: { readonly width: number; readonly height: number } | null;
  testId?: string;
  imgCrossOrigin?: "anonymous" | "use-credentials" | "";
  imgLoading?: "eager" | "lazy";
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
      />
    </>
  );
}

describe("ImageLightbox (edge-to-edge unified viewer)", () => {
  it("renders flush to the visual viewport with no padding, max-size caps, rounding, or drop shadow", () => {
    render(<LightboxHarness src="https://example.com/fresh-unknown.png" />);
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const img = dialog.querySelector("img");
    const closeBtn = screen.getByTestId("image-lightbox-close");
    expect(img).toBeTruthy();

    // Container uses visual-viewport dimensions and zero padding (left-0 top-0 avoids inset-0 over-constraint).
    expect(dialog.className).toContain("fixed left-0 top-0");
    expect(dialog.className).not.toContain("inset-0");
    expect(dialog.className).toContain("p-0");
    expect(dialog.className).toContain("h-[var(--visual-viewport-height,100dvh)]");
    expect(dialog.className).toContain("w-[var(--visual-viewport-width,100vw)]");
    expect(dialog.className).not.toContain("p-4");

    // Unknown dimensions fall back to full-bleed contain without 80vw/80vh box caps.
    expect(img?.className).toContain("h-full");
    expect(img?.className).toContain("w-full");
    expect(img?.className).toContain("object-contain");
    expect(img?.className).not.toContain("max-h-[80vh]");
    expect(img?.className).not.toContain("max-w-[80vw]");
    expect(img?.className).not.toContain("rounded");
    expect(img?.className).not.toContain("shadow-2xl");
    expect(img?.className).not.toContain("border");

    // Close button stays legible over bright white edges and respects safe areas.
    expect(closeBtn.className).toContain("bg-black/50");
    expect(closeBtn.className).toContain("rounded-full");
    expect(closeBtn.className).toContain("safe-area-inset-right");
    expect(closeBtn.className).toContain("safe-area-inset-top");
  });

  it("computes exact aspect-ratio-preserving edge-to-edge CSS expressions and rejects invalid ratios", () => {
    const style = edgeToEdgeImageStyle(400 / 300);
    expect(style).toEqual({
      width: `min(var(--visual-viewport-width, 100vw), calc(var(--visual-viewport-height, 100dvh) * ${400 / 300}))`,
      height: `min(var(--visual-viewport-height, 100dvh), calc(var(--visual-viewport-width, 100vw) / ${400 / 300}))`,
    });
    expect(edgeToEdgeImageStyle(0)).toBeUndefined();
    expect(edgeToEdgeImageStyle(-1)).toBeUndefined();
    expect(edgeToEdgeImageStyle(Number.NaN)).toBeUndefined();
    expect(edgeToEdgeImageStyle(Number.POSITIVE_INFINITY)).toBeUndefined();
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

  it("seeds exact aspect-ratio edge-to-edge sizing from known dimensions on first paint", () => {
    render(
      <LightboxHarness
        src="https://example.com/known-4x3.png"
        dimensions={{ width: 400, height: 300 }}
      />,
    );
    fireEvent.click(screen.getByTestId("open-trigger"));

    const img = screen.getByTestId("image-lightbox").querySelector("img");
    // Known dimensions bypass the h-full w-full unknown-ratio fallback on first paint
    // (real browser layout against min(var(...), calc(...)) is verified in Playwright;
    // happy-dom drops CSS min()/var() assignments from CSSStyleDeclaration).
    expect(img?.className).toContain("object-contain");
    expect(img?.className).not.toContain("h-full");
    expect(img?.className).not.toContain("w-full");
  });

  it("updates edge-to-edge sizing and caches naturalWidth/naturalHeight on load", () => {
    const src = "https://example.com/natural-portrait.png";
    render(<LightboxHarness src={src} />);
    fireEvent.click(screen.getByTestId("open-trigger"));

    const img = screen.getByTestId("image-lightbox").querySelector("img")!;
    expect(img.className).toContain("h-full");
    expect(img.className).toContain("w-full");

    Object.defineProperty(img, "naturalWidth", { value: 900, configurable: true });
    Object.defineProperty(img, "naturalHeight", { value: 1950, configurable: true });
    fireEvent.load(img);

    expect(img.className).not.toContain("h-full");
    expect(img.className).not.toContain("w-full");
    expect(getCachedImageDimensions(src)).toEqual({ width: 900, height: 1950 });
  });

  it("dismisses via backdrop, dialog, close button, and Escape, but not when clicking the image", () => {
    render(<LightboxHarness src="https://example.com/dismiss.png" />);
    const trigger = screen.getByTestId("open-trigger");

    // Clicking image does not close.
    fireEvent.click(trigger);
    const img = screen.getByTestId("image-lightbox").querySelector("img")!;
    fireEvent.click(img);
    expect(screen.getByTestId("image-lightbox")).toBeTruthy();

    // Backdrop click closes and restores focus.
    fireEvent.click(screen.getByTestId("image-lightbox-backdrop"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.activeElement).toBe(trigger);

    // Direct dialog click closes.
    fireEvent.click(trigger);
    fireEvent.click(screen.getByTestId("image-lightbox"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    // Close button click closes.
    fireEvent.click(trigger);
    fireEvent.click(screen.getByTestId("image-lightbox-close"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    // Escape closes.
    fireEvent.click(trigger);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("traps Tab and Shift+Tab inside the lightbox on the close button", () => {
    render(<LightboxHarness src="https://example.com/focus-trap.png" />);
    fireEvent.click(screen.getByTestId("open-trigger"));

    const dialog = screen.getByTestId("image-lightbox");
    const closeBtn = screen.getByTestId("image-lightbox-close");
    expect(document.activeElement).toBe(dialog);

    fireEvent.keyDown(dialog, { key: "Tab" });
    expect(document.activeElement).toBe(closeBtn);
    fireEvent.keyDown(closeBtn, { key: "Tab" });
    expect(document.activeElement).toBe(closeBtn);
    fireEvent.keyDown(closeBtn, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(closeBtn);
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it("shares the same edge-to-edge ImageLightbox from attachments Thumbnail and ZoomableImage", () => {
    const onError = vi.fn();
    render(
      <>
        <ZoomableImage src="https://example.com/zoomable.png" alt="Zoomable" />
        <Thumbnail
          src="https://example.com/thumb.png"
          alt="Attachment"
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
    expect(attachLightbox.className).toContain("p-0");
    expect(screen.getByTestId("image-lightbox-close")).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("attach-lightbox")).toBeNull();

    fireEvent.click(screen.getByTestId("zoomable-image"));
    const zoomLightbox = screen.getByTestId("image-lightbox");
    expect(zoomLightbox.className).toContain("p-0");
    expect(zoomLightbox.querySelector("img")?.className).not.toContain("max-w-[80vw]");
  });
});
