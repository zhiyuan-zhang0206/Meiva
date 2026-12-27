// meiva:note
// Pure swipe-dismiss thresholds and download-filename derivation for ImageLightbox.
// Kept free of DOM/React side effects so every edge case is unit-tested directly.

import { isSvgImageSource } from "./lightbox-model";

export const SWIPE_DISMISS_DISTANCE_PX = 96;
export const SWIPE_DISMISS_VELOCITY_PX_MS = 0.55;

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function isPositiveFinite(value: number): boolean {
  return Number.isFinite(value) && value > 0;
}

function stripQueryAndHash(src: string): string {
  const clean = src.split(/[?#]/, 1)[0];
  try {
    return decodeURIComponent(clean);
  } catch {
    return clean;
  }
}

export function computeSwipeDismissOpacity(offsetY: number, viewportHeight: number): number {
  if (!Number.isFinite(offsetY) || offsetY <= 0) return 1;
  const denom = isPositiveFinite(viewportHeight) ? viewportHeight * 0.6 : 480;
  return clamp(1 - offsetY / denom, 0.15, 1);
}

export function shouldDismissSwipe(offsetY: number, velocityY: number): boolean {
  if (!Number.isFinite(offsetY)) return false;
  if (offsetY >= SWIPE_DISMISS_DISTANCE_PX) return true;
  return offsetY > 24 && Number.isFinite(velocityY) && velocityY >= SWIPE_DISMISS_VELOCITY_PX_MS;
}

const KNOWN_IMAGE_EXTS: readonly string[] = Object.freeze([
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".bmp",
  ".ico",
  ".avif",
  ".svg",
]);

const GENERIC_LABELS: readonly string[] = Object.freeze([
  "",
  "attached image",
  "image",
  "open image",
  "preview",
  "thumbnail",
  "blob",
]);

function stripControlChars(value: string): string {
  let out = "";
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code >= 0x20 && code !== 0x7f) {
      out += value[i];
    }
  }
  return out;
}

export function isSafeDownloadUrl(src: string): boolean {
  const trimmed = src.trim();
  if (!trimmed) return false;
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("blob:") || lower.startsWith("data:image/")) return true;
  if (lower.startsWith("http:") || lower.startsWith("https:")) return true;
  if (trimmed.startsWith("//")) return true;
  if (trimmed.startsWith("/") || trimmed.startsWith("./") || trimmed.startsWith("../")) return true;
  // Relative paths without any URL scheme are safe; reject unknown schemes like javascript:.
  return !/^[a-z][a-z0-9+.-]*:/i.test(trimmed);
}

function sanitizeFilename(raw: string): string {
  const withoutControls = stripControlChars(raw).trim();
  const segments = withoutControls.split(/[/\\]+/).filter((part) => part.length > 0);
  const leaf = segments.length > 0 ? segments[segments.length - 1] : "";
  const replaced = leaf.replace(/[:*?"<>|]/g, "_").trim();
  if (!replaced || /^\.+$/.test(replaced)) return "";
  return replaced;
}

function extractKnownExt(name: string): string | null {
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return null;
  const ext = name.slice(dot).toLowerCase();
  return KNOWN_IMAGE_EXTS.includes(ext) ? ext : null;
}

function hasFileExt(name: string): boolean {
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return false;
  return /^\.[a-z0-9]{1,8}$/i.test(name.slice(dot));
}

function inferImageExtension(src: string, isSvg?: boolean): string {
  if (isSvgImageSource(src, isSvg)) return ".svg";
  const lower = src.trim().toLowerCase();
  if (lower.startsWith("data:image/jpeg")) return ".jpg";
  if (lower.startsWith("data:image/webp")) return ".webp";
  if (lower.startsWith("data:image/gif")) return ".gif";
  if (lower.startsWith("data:image/bmp")) return ".bmp";
  if (lower.startsWith("data:image/avif")) return ".avif";
  if (lower.startsWith("data:image/png")) return ".png";
  if (!lower.startsWith("blob:") && !lower.startsWith("data:")) {
    const leaf = sanitizeFilename(stripQueryAndHash(src));
    const ext = extractKnownExt(leaf);
    if (ext) return ext;
  }
  return ".png";
}

export function deriveDownloadFilename(
  src: string,
  alt?: string,
  downloadName?: string,
  isSvg?: boolean,
): string {
  const ext = inferImageExtension(src, isSvg);

  if (downloadName) {
    const clean = sanitizeFilename(downloadName);
    if (clean && !GENERIC_LABELS.includes(clean.toLowerCase())) {
      return hasFileExt(clean) ? clean : `${clean}${ext}`;
    }
  }

  const cleanAlt = alt ? sanitizeFilename(alt) : "";
  const hasUsableAlt = cleanAlt.length > 0 && !GENERIC_LABELS.includes(cleanAlt.toLowerCase());
  if (hasUsableAlt && hasFileExt(cleanAlt)) {
    return cleanAlt;
  }

  const lowerSrc = src.trim().toLowerCase();
  if (!lowerSrc.startsWith("data:") && !lowerSrc.startsWith("blob:")) {
    const leaf = sanitizeFilename(stripQueryAndHash(src));
    if (leaf && !GENERIC_LABELS.includes(leaf.toLowerCase()) && hasFileExt(leaf)) {
      return leaf;
    }
  }

  if (hasUsableAlt) {
    return `${cleanAlt}${ext}`;
  }

  return `image${ext}`;
}
