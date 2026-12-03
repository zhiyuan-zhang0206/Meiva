import { withQuery } from "./route-query";

export function timelinePath(agentId: number, opts?: { limit?: number; before?: string }): string {
  const params = new URLSearchParams();
  if (opts?.limit != null) params.set("limit", String(opts.limit));
  if (opts?.before != null) params.set("before", opts.before);
  return withQuery(`/api/agents/${agentId}/timeline`, params);
}
