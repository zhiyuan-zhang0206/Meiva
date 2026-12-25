import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";

export const HOST_DOC_SOURCE_PREFIX = "host-doc:";

// Synthetic `host-doc:` tags scope backend authorization and frontend cache entries for links
// opened from `to_user.md`, rather than identifying a distinct timeline message provenance.
export function nonSyntheticSourceItemId(sourceItemId: string | undefined): string | undefined {
  return sourceItemId && !sourceItemId.startsWith(HOST_DOC_SOURCE_PREFIX) ? sourceItemId : undefined;
}

export function workspaceTabKey(file: LiveWorkspaceFile): string {
  const path = file.path.split("#", 1)[0].replace(/^(?:\.\/)+/, "");
  const source = nonSyntheticSourceItemId(file.sourceItemId);
  const via = file.via?.length ? file.via : undefined;
  return JSON.stringify([path, source, via]);
}
