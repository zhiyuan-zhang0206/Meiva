import type {
  FrozenUsageDashboard, NodeObservationState, NodeStatusObservation, NodeSystemStatus,
} from "../../contracts/types";
import { ApiError } from "../gateway/plans";

function invalid(): never {
  throw new ApiError(502, "The node returned invalid Status data.");
}

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return invalid();
  return Object.fromEntries(Object.entries(value));
}

function instant(value: unknown): string {
  if (typeof value !== "string" ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value) ||
      !Number.isFinite(Date.parse(value))) return invalid();
  return value;
}

function state(value: unknown): NodeObservationState {
  if (value === "responding" || value === "unavailable" || value === "unverified") return value;
  return invalid();
}

function readService(value: unknown): NodeStatusObservation["services"][number] {
  const data = object(value);
  const service = data.service;
  if (service !== "entry_gateway" && service !== "archive_owner_peer" && service !== "local_agent_owner" && service !== "agent_owner_peer") return invalid();
  return {
    service,
    state: service === "local_agent_owner" && data.state === "degraded" ? "degraded" : state(data.state),
    observed_at: data.observed_at === null ? null : instant(data.observed_at),
  };
}

function readNode(value: unknown): NodeStatusObservation {
  const data = object(value);
  if (typeof data.node !== "string" || data.node.trim() === "" || !Array.isArray(data.services) ||
      data.agent_count !== null || data.up_since_at !== null) return invalid();
  const services = data.services.map(readService);
  if (new Set(services.map(({ service }) => service)).size !== services.length) return invalid();
  return {
    node: data.node,
    state: state(data.state),
    observed_at: data.observed_at === null ? null : instant(data.observed_at),
    services,
    agent_count: null,
    up_since_at: null,
  };
}

export function readNodeStatus(value: unknown): NodeSystemStatus {
  const data = object(value);
  if ((data.scope !== "frozen_chat_nodes" && data.scope !== "live_node_owners") || data.full_cluster_status !== "unavailable" || !Array.isArray(data.nodes)) {
    return invalid();
  }
  const nodes = data.nodes.map(readNode);
  if (new Set(nodes.map(({ node }) => node)).size !== nodes.length) return invalid();
  return { scope: data.scope, full_cluster_status: data.full_cluster_status, observed_at: instant(data.observed_at), nodes };
}

function nonnegative(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return invalid();
  return value;
}

function count(value: unknown): number {
  const number = nonnegative(value);
  return Number.isSafeInteger(number) ? number : invalid();
}

function nullableNumber(value: unknown): number | null {
  return value === null ? null : nonnegative(value);
}

export function readFrozenUsage(value: unknown, hours: FrozenUsageDashboard["window_hours"]): FrozenUsageDashboard {
  const data = object(value);
  if (data.scope !== "frozen_usage" || data.window_hours !== hours || data.applied_window_hours !== hours ||
      typeof data.manifest_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(data.manifest_sha256) ||
      data.plugin_stats !== null || data.attention !== null) return invalid();
  const tokens = object(data.tokens);
  const hitPct = nullableNumber(tokens.cache_hit_pct);
  if (hitPct !== null && hitPct > 100) return invalid();
  return {
    scope: data.scope,
    as_of: instant(data.as_of),
    manifest_sha256: data.manifest_sha256,
    window_hours: hours,
    applied_window_hours: hours,
    tokens: { input: count(tokens.input), output: count(tokens.output), cache_read: count(tokens.cache_read), cache_hit_pct: hitPct },
    cost_usd: nonnegative(data.cost_usd),
    subscription_cost_usd: nonnegative(data.subscription_cost_usd),
    usage_unpriced_calls: count(data.usage_unpriced_calls),
    usage_incomplete_reports: count(data.usage_incomplete_reports),
    openai_cost_usd: nullableNumber(data.openai_cost_usd),
    anthropic_cost_usd: nullableNumber(data.anthropic_cost_usd),
    google_cost_usd: nullableNumber(data.google_cost_usd),
    plugin_stats: null,
    attention: null,
  };
}
