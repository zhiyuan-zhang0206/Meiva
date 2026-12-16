import type { components } from "./types-generated";

export type NodeObservationState = "responding" | "unavailable" | "unverified";
export type NodeServiceKind = "entry_gateway" | "local_agent_host" | "agent_host_peer";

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
  readonly scope: "live_node_hosts";
  readonly observed_at: string;
  readonly nodes: readonly NodeStatusObservation[];
  readonly full_cluster_status: "unavailable";
}

export interface LiveHostUsage {
  readonly scope: "live_host_usage";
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
  readonly tokens: {
    readonly input: number;
    readonly output: number;
    readonly cache_read: number;
    readonly cache_hit_pct: number | null;
  } | null;
  readonly cost_usd: number | null;
  readonly subscription_cost_usd: number | null;
  readonly openai_cost_usd?: number | null;
  readonly anthropic_cost_usd?: number | null;
  readonly google_cost_usd?: number | null;
  readonly attention?: components["schemas"]["StatsAttention"] | null;
}

export interface SubscriptionWindow {
  readonly group: "default" | "gemini" | "claude_gpt";
  readonly name: "primary" | "secondary" | "session" | "weekly";
  readonly remaining_percent: number;
  readonly duration_minutes: number | null;
  readonly resets_at: string | null;
}

export interface SubscriptionBalance {
  readonly provider: "codex" | "claude" | "antigravity";
  readonly account: string;
  readonly node: string;
  readonly observed_at: string | null;
  readonly expires_at: string | null;
  readonly windows: readonly SubscriptionWindow[];
}

export interface LiveSubscriptionBalances {
  readonly observed_at: string;
  readonly entries: readonly SubscriptionBalance[];
  readonly unavailable_nodes: readonly string[];
}
