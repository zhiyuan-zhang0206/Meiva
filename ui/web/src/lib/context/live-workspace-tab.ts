import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";

export function workspaceTabKey(file: LiveWorkspaceFile): string {
  return JSON.stringify([file.path.split("#", 1)[0], file.sourceItemId, file.via]);
}
