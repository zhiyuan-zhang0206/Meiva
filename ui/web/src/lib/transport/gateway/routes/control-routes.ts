import { withQuery } from "./route-query";

export function agentQuestionsPath(agentId: number): string {
  return withQuery("/api/questions/open", new URLSearchParams({ agent_id: String(agentId) }));
}

export function memoryNotePath(path: string): string {
  return `/api/memory/note?${new URLSearchParams({ path }).toString()}`;
}
