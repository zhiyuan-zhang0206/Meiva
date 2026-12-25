import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";

export const WORKSPACE_FILE_HISTORY_KEY = "meivaWorkspaceFile";

export interface WorkspaceFileHistoryState {
  readonly scope: string;
  readonly path: string;
  readonly lineRange?: string;
  readonly sourceItemId?: string;
  readonly via?: readonly string[];
  readonly kind?: "dir";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isWorkspaceDirTarget(file: Pick<LiveWorkspaceFile, "path" | "kind"> | undefined): boolean {
  if (!file) return false;
  if (file.kind === "dir") return true;
  const bare = file.path.split("#", 1)[0].trim();
  return bare.length > 0 && bare.endsWith("/");
}

function normalizeTabPath(path: string): string {
  const bare = path.split("#", 1)[0];
  return bare.length > 1 ? bare.replace(/\/+$/, "") : bare;
}

// meiva:note
// Synthesized `host-doc:` source IDs identify the workspace's own `to_user.md`, so files opened
// from it share the same tab as files opened from the Files tree or a quote card. Real reply item
// IDs stay distinct because their access check is scoped to that specific message.
export function workspaceTabKey(file: LiveWorkspaceFile): string {
  const sourceItemId = file.sourceItemId?.startsWith("host-doc:") ? undefined : file.sourceItemId;
  return JSON.stringify([normalizeTabPath(file.path), sourceItemId, file.via]);
}

export function withWorkspaceFileHistoryState(
  rawState: unknown,
  entry: WorkspaceFileHistoryState | undefined,
): Record<string, unknown> {
  const next: Record<string, unknown> = isRecord(rawState) ? { ...rawState } : {};
  if (entry === undefined) {
    return Object.fromEntries(
      Object.entries(next).filter(([key]) => key !== WORKSPACE_FILE_HISTORY_KEY),
    );
  }
  next[WORKSPACE_FILE_HISTORY_KEY] = {
    scope: entry.scope,
    path: entry.path,
    ...(entry.lineRange !== undefined ? { lineRange: entry.lineRange } : {}),
    ...(entry.sourceItemId !== undefined ? { sourceItemId: entry.sourceItemId } : {}),
    ...(entry.via !== undefined && entry.via.length > 0 ? { via: [...entry.via] } : {}),
    ...(entry.kind === "dir" ? { kind: "dir" } : {}),
  };
  return next;
}

export function readWorkspaceFileHistoryState(rawState: unknown): WorkspaceFileHistoryState | undefined {
  if (!isRecord(rawState)) return undefined;
  const candidate = rawState[WORKSPACE_FILE_HISTORY_KEY];
  if (!isRecord(candidate)) return undefined;
  const { scope, path, lineRange, sourceItemId, via, kind } = candidate;
  if (typeof scope !== "string" || scope.length === 0) return undefined;
  if (typeof path !== "string" || path.length === 0) return undefined;
  if (lineRange !== undefined && typeof lineRange !== "string") return undefined;
  if (sourceItemId !== undefined && typeof sourceItemId !== "string") return undefined;
  if (via !== undefined && (!Array.isArray(via) || !via.every((step) => typeof step === "string"))) return undefined;
  if (kind !== undefined && kind !== "dir") return undefined;
  return {
    scope,
    path,
    ...(lineRange !== undefined ? { lineRange } : {}),
    ...(sourceItemId !== undefined ? { sourceItemId } : {}),
    ...(via !== undefined && via.length > 0 ? { via: [...via] } : {}),
    ...(kind === "dir" ? { kind: "dir" } : {}),
  };
}
