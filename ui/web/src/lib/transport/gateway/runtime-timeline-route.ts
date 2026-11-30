export type RuntimeTimelineSelector =
  | { after_seq: string; through_seq?: string }
  | { before_seq: string }
  | { around_seq: string }
  | { fence_after_seq: string }
  | { limit: number };

export function runtimeTimelinePath(agentId: number, selector?: RuntimeTimelineSelector): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(selector ?? {})) {
    if (value !== undefined) params.set(key, String(value));
  }
  const path = `/api/agents/${agentId}/timeline/v2`;
  return params.size ? `${path}?${params}` : path;
}
