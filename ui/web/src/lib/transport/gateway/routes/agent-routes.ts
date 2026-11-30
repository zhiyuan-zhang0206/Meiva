import { withQuery } from "./route-query";

export function inspectStatisticsPath(agentId: number, hours?: number | null): string {
  const params = new URLSearchParams();
  if (hours != null) params.set("hours", String(hours));
  return withQuery(`/api/agents/${agentId}/inspect/statistics`, params);
}

export function backgroundTaskPath(agentId: number, taskId: string, cursor?: string): string {
  const params = new URLSearchParams();
  if (cursor !== undefined) params.set("cursor", cursor);
  return withQuery(`/api/agents/${agentId}/inspect/background-tasks/${encodeURIComponent(taskId)}`, params);
}

export function agentShellPath(agentId: number, sessionId: number, lines?: number): string {
  const qs = lines != null ? `?lines=${lines}` : "";
  return `/api/agents/${agentId}/shell/${sessionId}${qs}`;
}

export function commandsPath(agentId?: number | null): string {
  const qs = agentId != null ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return `/api/commands${qs}`;
}

export function listAgentsPath(options: {
  scope?: "live" | "terminated" | "all";
  query?: string;
  beforeId?: number;
  limit?: number;
  displayToUser?: boolean;
}): string {
  const params = new URLSearchParams({ scope: options.scope ?? "live", limit: String(options.limit ?? 100) });
  if (options.displayToUser !== undefined) params.set("display_to_user", String(options.displayToUser));
  if (options.query) params.set("query", options.query);
  if (options.beforeId != null) params.set("before_id", String(options.beforeId));
  return `/api/agents?${params.toString()}`;
}

export function toUserPath(agentId: number, files: readonly string[]): string {
  const query = new URLSearchParams(files.map((file) => ["file", file]));
  return `/api/agents/${agentId}/to-user${query.size ? `?${query.toString()}` : ""}`;
}
