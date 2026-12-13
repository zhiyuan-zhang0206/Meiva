import type { components } from "./types-generated";

type Stats = components["schemas"]["StatsDashboard"];

export type NodeObservationState = "responding" | "unavailable" | "unverified";
export type NodeServiceKind = "entry_gateway" | "archive_owner_peer" | "local_agent_owner" | "agent_owner_peer";

export interface NodeStatusObservation {
  readonly node: string;
  readonly state: NodeObservationState;
  readonly observed_at: string | null;
  readonly services: readonly {
    readonly service: NodeServiceKind;
    readonly state: NodeObservationState | "degraded";
    readonly observed_at: string | null;
  }[];
  readonly agent_count: null;
  readonly up_since_at: null;
}

export interface NodeSystemStatus {
  readonly scope: "frozen_chat_nodes" | "live_node_owners";
  readonly observed_at: string;
  readonly nodes: readonly NodeStatusObservation[];
  readonly full_cluster_status: "unavailable";
}

export interface FrozenUsageDashboard extends Pick<Stats, "window_hours" | "tokens" |
  "cost_usd" | "subscription_cost_usd" | "usage_unpriced_calls" | "usage_incomplete_reports"> {
  readonly scope: "frozen_usage";
  readonly as_of: string;
  readonly manifest_sha256: string;
  readonly applied_window_hours: Stats["window_hours"];
  readonly openai_cost_usd: number | null;
  readonly anthropic_cost_usd: number | null;
  readonly google_cost_usd: number | null;
  readonly plugin_stats: null;
  readonly attention: null;
}
