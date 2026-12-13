export type NodeObservationState = "responding" | "unavailable" | "unverified";
export type NodeServiceKind = "entry_gateway" | "local_agent_owner" | "agent_owner_peer";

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
  readonly scope: "live_node_owners";
  readonly observed_at: string;
  readonly nodes: readonly NodeStatusObservation[];
  readonly full_cluster_status: "unavailable";
}

export interface LiveOwnerUsage {
  readonly scope: "live_owner_usage";
  readonly node: string;
  readonly as_of: string;
  readonly window_hours: 0 | 1 | 6 | 24 | 72 | 168 | 720;
  readonly recording_since: string;
  readonly activity: {
    readonly agents: number;
    readonly started: number;
    readonly completed: number;
    readonly failed: number;
    readonly reconciliation_required: number;
  } | null;
  readonly running: number;
  readonly tokens: null;
  readonly cost_usd: null;
  readonly subscription_cost_usd: null;
}
