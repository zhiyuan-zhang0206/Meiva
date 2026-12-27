// meiva:note
// Pure layout, zoom, and pan geometry for the unified ImageLightbox.
// Kept free of DOM/React side effects so every edge case is unit-tested directly.

export const SMALL_BITMAP_MAX_UPSCALE = 2;
export const MIN_ZOOM = 1;
export const MAX_ZOOM = 5;
export const DEFAULT_DETAIL_ZOOM = 2;
export const MAX_DETAIL_ZOOM = 4;
export const KEYBOARD_ZOOM_STEP = 1.35;
export const PAN_EPSILON = 1.001;
export const SNAP_FIT_SCALE = 1.01;
export const CLICK_SLOP_PX = 5;

export interface LightboxPoint {
  readonly x: number;
  readonly y: number;
}

export interface LightboxSize {
  readonly width: number;
  readonly height: number;
}

export interface LightboxTransform {
  readonly scale: number;
  readonly pan: LightboxPoint;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function isPositiveFinite(value: number): boolean {
  return Number.isFinite(value) && value > 0;
}

function normalizeZero(value: number): number {
  return value === 0 ? 0 : value;
}

function stripQueryAndHash(src: string): string {
  const clean = src.split(/[?#]/, 1)[0];
  try {
    return decodeURIComponent(clean);
  } catch {
    return clean;
  }
}

export function isSvgImageSource(src: string, isSvg?: boolean): boolean {
  if (isSvg === true) return true;
  const lower = src.trim().toLowerCase();
  if (lower.startsWith("data:image/svg+xml")) return true;
  return stripQueryAndHash(src).toLowerCase().endsWith(".svg");
}

export function edgeToEdgeImageStyle(
  ratio: number,
  natural?: LightboxSize | null,
  isSvg?: boolean,
): { width: string; height: string } | undefined {
  if (!isPositiveFinite(ratio)) return undefined;
  const hasReliableNatural =
    !isSvg &&
    natural !== null &&
    natural !== undefined &&
    isPositiveFinite(natural.width) &&
    isPositiveFinite(natural.height);
  if (hasReliableNatural) {
    const maxW = natural.width * SMALL_BITMAP_MAX_UPSCALE;
    const maxH = natural.height * SMALL_BITMAP_MAX_UPSCALE;
    if (isPositiveFinite(maxW) && isPositiveFinite(maxH)) {
      return {
        width: `min(var(--visual-viewport-width, 100vw), calc(var(--visual-viewport-height, 100dvh) * ${ratio}), ${maxW}px)`,
        height: `min(var(--visual-viewport-height, 100dvh), calc(var(--visual-viewport-width, 100vw) / ${ratio}), ${maxH}px)`,
      };
    }
  }
  return {
    width: `min(var(--visual-viewport-width, 100vw), calc(var(--visual-viewport-height, 100dvh) * ${ratio}))`,
    height: `min(var(--visual-viewport-height, 100dvh), calc(var(--visual-viewport-width, 100vw) / ${ratio}))`,
  };
}

export function computeFitBaseSize(
  natural: LightboxSize | null,
  viewport: LightboxSize,
  isSvg: boolean,
): LightboxSize | null {
  if (
    !natural ||
    !isPositiveFinite(natural.width) ||
    !isPositiveFinite(natural.height) ||
    !isPositiveFinite(viewport.width) ||
    !isPositiveFinite(viewport.height)
  ) {
    return null;
  }
  const ratio = natural.width / natural.height;
  if (!isPositiveFinite(ratio)) return null;
  const rawW = Math.min(viewport.width, viewport.height * ratio);
  const rawH = Math.min(viewport.height, viewport.width / ratio);
  if (isSvg) {
    return { width: rawW, height: rawH };
  }
  return {
    width: Math.min(rawW, natural.width * SMALL_BITMAP_MAX_UPSCALE),
    height: Math.min(rawH, natural.height * SMALL_BITMAP_MAX_UPSCALE),
  };
}

export function computeDetailZoom(
  natural: LightboxSize | null,
  base: LightboxSize | null,
): number {
  if (
    !natural ||
    !base ||
    !isPositiveFinite(natural.width) ||
    !isPositiveFinite(base.width)
  ) {
    return DEFAULT_DETAIL_ZOOM;
  }
  return clamp(Math.max(DEFAULT_DETAIL_ZOOM, natural.width / base.width), DEFAULT_DETAIL_ZOOM, MAX_DETAIL_ZOOM);
}

export function clampPan(
  pan: LightboxPoint,
  scale: number,
  base: LightboxSize | null,
  viewport: LightboxSize,
): LightboxPoint {
  if (!Number.isFinite(scale) || scale <= PAN_EPSILON || !base) {
    return { x: 0, y: 0 };
  }
  const maxX = Math.max(0, (base.width * scale - viewport.width) / 2);
  const maxY = Math.max(0, (base.height * scale - viewport.height) / 2);
  return {
    x: normalizeZero(clamp(pan.x, -maxX, maxX)),
    y: normalizeZero(clamp(pan.y, -maxY, maxY)),
  };
}

export function zoomAroundPoint({
  scale,
  pan,
  nextScale,
  anchor,
  viewportCenter,
  base,
  viewport,
}: {
  scale: number;
  pan: LightboxPoint;
  nextScale: number;
  anchor: LightboxPoint;
  viewportCenter: LightboxPoint;
  base: LightboxSize | null;
  viewport: LightboxSize;
}): LightboxTransform {
  const clampedScale = clamp(nextScale, MIN_ZOOM, MAX_ZOOM);
  if (clampedScale <= SNAP_FIT_SCALE) {
    return { scale: MIN_ZOOM, pan: { x: 0, y: 0 } };
  }
  const safeScale = isPositiveFinite(scale) ? scale : MIN_ZOOM;
  const dx = anchor.x - viewportCenter.x;
  const dy = anchor.y - viewportCenter.y;
  const factor = clampedScale / safeScale;
  const nextPan = {
    x: dx - (dx - pan.x) * factor,
    y: dy - (dy - pan.y) * factor,
  };
  return {
    scale: clampedScale,
    pan: clampPan(nextPan, clampedScale, base, viewport),
  };
}
