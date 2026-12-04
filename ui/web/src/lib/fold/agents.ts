// Lifecycle events are invalidation hints, never unversioned cache snapshots.
// Authoritative roster reads replace the whole visible tree.
import { inspectLiveQueryKey, type AgentRow, type SystemEvent } from "../contracts/types";
import type { FoldOutcome } from "./types";
import { NO_FOLD } from "./types";

export const AGENTS_QUERY_KEY = ["agents", "roster"] as const;
export const AGENT_DIRECTORY_QUERY_KEY = ["agent-directory"] as const;
export const AGENT_DETAIL_QUERY_KEY = ["agent-detail"] as const;

export function isAgentRunning(
  agent: Pick<AgentRow, "status" | "liveness_state"> | null | undefined,
): boolean {
  return agent?.status === "running" && agent.liveness_state !== "offline";
}

export function foldAgents(ev: SystemEvent): FoldOutcome {
  // meiva:note
  // question changes do not publish agent_updated, but change card counts.
  switch (ev.role) {
    case "agent_spawned":
    case "agent_updated":
    case "label_updated":
    case "question_asked":
    case "question_resolved":
      break;
    default:
      return NO_FOLD;
  }
  return { writes: [], invalidations: [
    { key: AGENTS_QUERY_KEY },
    { key: AGENT_DIRECTORY_QUERY_KEY },
    { key: [...AGENT_DETAIL_QUERY_KEY, ev.agent_id] },
    ...(ev.role === "agent_updated" ? [{ key: inspectLiveQueryKey(ev.agent_id) }] : []),
  ] };
}
