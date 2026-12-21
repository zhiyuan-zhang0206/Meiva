import type { components } from "./types-generated";
import type { LiveAgentStatus, LiveConversationLink } from "./chat-address";

export type AgentLivenessState = components["schemas"]["AgentLivenessState"];

export function isAgentWorking(
  agent: {
    readonly working?: boolean | null;
    readonly liveness?: AgentLivenessState | null;
    readonly status?: LiveAgentStatus | null;
  },
): boolean {
  if (agent.working != null) return agent.working;
  if (agent.liveness != null) return agent.liveness === "working";
  return agent.status === "running";
}

export function isAgentActive(
  agent: Pick<
    LiveConversationLink,
    | "working"
    | "active"
    | "liveness"
    | "status"
    | "active_shells_count"
    | "active_schedules"
    | "active_descendants_count"
    | "active_hidden_descendants_count"
    | "active_workers_count"
    | "shells"
  >,
): boolean {
  if (agent.active != null) return agent.active;
  if (agent.liveness != null) return agent.liveness === "working" || agent.liveness === "active";
  if (isAgentWorking(agent)) return true;
  return (agent.active_shells_count ?? agent.shells?.length ?? 0) > 0 ||
    (agent.active_schedules?.length ?? 0) > 0 ||
    (agent.active_descendants_count ?? agent.active_hidden_descendants_count ?? agent.active_workers_count ?? 0) > 0;
}

export function agentLivenessState(
  agent: {
    readonly liveness?: AgentLivenessState | null;
    readonly working?: boolean | null;
    readonly active?: boolean | null;
    readonly status?: LiveAgentStatus | null;
  },
): AgentLivenessState | undefined {
  if (agent.liveness != null) return agent.liveness;
  if (agent.working === true) return "working";
  if (agent.active === true) return "active";
  if (agent.working === false) {
    return agent.active === false || agent.status === "idling" ? "idle" : undefined;
  }
  if (agent.status === "running") return "working";
  if (agent.status === "idling") return "idle";
  return undefined;
}
