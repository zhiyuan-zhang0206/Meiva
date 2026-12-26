import type { components } from "./types-generated";
import type { LiveAgentStatus, LiveConversationLink } from "./chat-address";

export type AgentLivenessState = components["schemas"]["AgentLivenessState"];

/** Whether an agent runs, and in which turn, as its host pushes it to the open conversation. */
export interface AgentRunState {
  // An attached agent's turn belongs to its own client, so it runs without one.
  readonly activeTurnId: string | null;
  readonly status: components["schemas"]["RunStateFrame"]["run_status"];
  /** When the turn in progress began, on the host's clock; absent while that is not known. */
  readonly turnStartedAt?: string | null;
}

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
    | "has_live_background"
    | "active_shells_count"
    | "active_schedules"
    | "active_schedules_count"
    | "active_descendants_count"
    | "shells"
  >,
): boolean {
  if (agent.active != null) return agent.active;
  if (agent.liveness != null) return agent.liveness === "working" || agent.liveness === "active";
  if (isAgentWorking(agent) || agent.has_live_background) return true;
  return (agent.active_shells_count ?? agent.shells?.length ?? 0) > 0 ||
    (agent.active_schedules_count ?? agent.active_schedules?.length ?? 0) > 0 ||
    (agent.active_descendants_count ?? 0) > 0;
}

export function agentLivenessState(
  agent: {
    readonly liveness?: AgentLivenessState | null;
    readonly working?: boolean | null;
    readonly active?: boolean | null;
    readonly has_live_background?: boolean | null;
    readonly status?: LiveAgentStatus | null;
  },
): AgentLivenessState | undefined {
  if (agent.liveness != null) return agent.liveness;
  if (agent.working === true) return "working";
  if (agent.active === true || agent.has_live_background) return "active";
  if (agent.working === false) {
    return agent.active === false || agent.status === "idling" ? "idle" : undefined;
  }
  if (agent.status === "running") return "working";
  if (agent.status === "idling") return "idle";
  return undefined;
}

/** A roster row that runs exactly when the agent's open conversation says it does. */
export function withRunState<Row extends Parameters<typeof isAgentActive>[0]>(row: Row, run: AgentRunState): Row {
  const working = run.status === "running";
  if (row.liveness === "unavailable" || working === isAgentWorking(row)) return row;
  const next = { ...row, working, status: working ? "running" : "idling", active: undefined, liveness: undefined } as const;
  const active = isAgentActive(next);
  return { ...next, active, liveness: agentLivenessState({ ...next, active }) };
}
