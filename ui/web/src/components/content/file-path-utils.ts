// meiva:note
// Utilities to classify explicit Markdown link targets as workspace file paths,
// extracting paths and line ranges (e.g. #L10 or #L10-L20) for interactive file viewing.

export const COMMON_FILE_EXTENSIONS: readonly string[] = Object.freeze([
  ".py",
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".json",
  ".md",
  ".markdown",
  ".sql",
  ".sh",
  ".bash",
  ".zsh",
  ".toml",
  ".yaml",
  ".yml",
  ".txt",
  ".css",
  ".scss",
  ".html",
  ".xml",
  ".csv",
  ".env",
  ".rs",
  ".go",
  ".c",
  ".cpp",
  ".h",
  ".java",
  ".kt",
  ".rb",
  ".php",
  ".svg",
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".bmp",
  ".ico",
  ".mp4",
  ".webm",
  ".mov",
  ".mkv",
  ".mp3",
  ".wav",
  ".ogg",
  ".m4a",
  ".flac",
  ".pdf",
  ".lock",
  ".log",
  ".diff",
  ".patch",
]);

export const IMAGE_EXTENSIONS: readonly string[] = Object.freeze([
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".svg",
  ".bmp",
  ".ico",
]);

export const VIDEO_EXTENSIONS: readonly string[] = Object.freeze([
  ".mp4",
  ".webm",
  ".mov",
  ".mkv",
]);

export const AUDIO_EXTENSIONS: readonly string[] = Object.freeze([
  ".mp3",
  ".wav",
  ".ogg",
  ".m4a",
  ".flac",
]);

export function isImageExtension(ext: string): boolean {
  return IMAGE_EXTENSIONS.includes(ext.toLowerCase());
}

export function isVideoExtension(ext: string): boolean {
  return VIDEO_EXTENSIONS.includes(ext.toLowerCase());
}

export function isAudioExtension(ext: string): boolean {
  return AUDIO_EXTENSIONS.includes(ext.toLowerCase());
}

export function isSvgPath(path: string): boolean {
  const clean = path.split(/[?#]/, 1)[0];
  let decoded = clean;
  try {
    decoded = decodeURIComponent(clean);
  } catch {
    // Keep the raw string when percent-encoding is malformed.
  }
  return decoded.toLowerCase().endsWith(".svg");
}

const LINE_RANGE_RE = /#L?(\d+)(?:-L?(\d+))?$/i;
const NON_FILE_SCHEME_RE = /^(?!file:\/\/)[a-z][a-z0-9+.-]+:/i;

export interface FilePathMatch {
  isPath: boolean;
  path: string;
  lineRange?: string;
  extension: string;
  isDir?: boolean;
}

export function parseLineRange(lineRange?: string): { start: number; end: number } | null {
  if (!lineRange) return null;
  const match = /^(\d+)(?:-(\d+))?$/.exec(lineRange);
  if (!match) return null;
  const start = parseInt(match[1], 10);
  const end = match[2] ? parseInt(match[2], 10) : start;
  return isNaN(start) || isNaN(end) ? null : { start, end };
}

export function isFilePath(text: string, { replyReference = false } = {}): FilePathMatch {
  const notPath: FilePathMatch = {
    isPath: false,
    path: "",
    extension: "",
  };

  if (!text || typeof text !== "string") return notPath;

  const trimmed = text.trim();
  if (!trimmed || trimmed.includes("\n")) return notPath;

  if (trimmed.startsWith("#") || trimmed.startsWith("//") || NON_FILE_SCHEME_RE.test(trimmed)) {
    return notPath;
  }

  let pathPart = trimmed;
  let lineRange: string | undefined;

  const anchorMatch = LINE_RANGE_RE.exec(trimmed);
  if (anchorMatch) {
    lineRange = anchorMatch[2] ? `${anchorMatch[1]}-${anchorMatch[2]}` : anchorMatch[1];
    pathPart = trimmed.slice(0, anchorMatch.index);
  }

  if (replyReference) pathPart = pathPart.split("#", 1)[0];
  if (!pathPart) return notPath;
  if (replyReference && (pathPart.includes("?") ||
    /^\/(?:api(?:\/|$)|_next(?:\/|$)|login\/?$)/i.test(pathPart) ||
    /^file:\/\/(?!\/|localhost\/)/i.test(pathPart))) return notPath;

  const schemeStripped = pathPart.startsWith("file://")
    ? pathPart.slice("file://".length)
    : pathPart;
  const trailingSlash = schemeStripped.endsWith("/") && lineRange === undefined;
  const trimmedPath = trailingSlash ? schemeStripped.replace(/\/+$/, "") : schemeStripped;

  // Reject bare root `/` (often an app home link) and empty `file:///` roots.
  if (trailingSlash && !trimmedPath) return notPath;

  const hasPathPrefix =
    pathPart.startsWith("file://") ||
    schemeStripped.startsWith("/") ||
    schemeStripped.startsWith("./") ||
    schemeStripped.startsWith("../") ||
    schemeStripped.startsWith("~/");

  const hasSeparators = schemeStripped.includes("/") || schemeStripped.includes("\\");

  const lastDot = trimmedPath.lastIndexOf(".");
  const lastSlash = Math.max(trimmedPath.lastIndexOf("/"), trimmedPath.lastIndexOf("\\"));
  const ext = trailingSlash ? "" : (lastDot > lastSlash ? trimmedPath.slice(lastDot).toLowerCase() : "");
  const filename = lastSlash >= 0 ? trimmedPath.slice(lastSlash + 1) : trimmedPath;

  const hasKnownExt = COMMON_FILE_EXTENSIONS.includes(ext);

  const isValid = trailingSlash
    ? hasPathPrefix || hasSeparators
    : hasPathPrefix || (hasSeparators && (hasKnownExt || !ext)) || hasKnownExt ||
      (replyReference && !schemeStripped.includes(":") && (hasSeparators || Boolean(ext)));

  if (!isValid || !filename) return notPath;

  return {
    isPath: true,
    path: pathPart,
    lineRange,
    extension: ext,
    ...(trailingSlash ? { isDir: true } : {}),
  };
}
