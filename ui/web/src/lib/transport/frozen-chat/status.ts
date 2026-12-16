import type {
  LiveHostUsage, LiveSubscriptionBalances, NodeObservationState, NodeStatusObservation,
  NodeSystemStatus, SubscriptionBalance, SubscriptionWindow,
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
  if (service !== "entry_gateway" && service !== "local_agent_host" && service !== "agent_host_peer") return invalid();
  return {
    service,
    state: service === "local_agent_host" && data.state === "degraded" ? "degraded" : state(data.state),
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
  if (data.scope !== "live_node_hosts" || data.full_cluster_status !== "unavailable" || !Array.isArray(data.nodes)) {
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

function readLiveTokens(value: unknown): LiveHostUsage["tokens"] {
  if (value === null) return null;
  const row = object(value);
  let cacheHit: number | null = null;
  if (row.cache_hit_pct !== null) {
    cacheHit = nonnegative(row.cache_hit_pct);
    if (cacheHit > 100) return invalid();
  }
  return {
    input: count(row.input),
    output: count(row.output),
    cache_read: count(row.cache_read),
    cache_hit_pct: cacheHit,
  };
}

function readOptionalCost(value: unknown): number | null | undefined {
  if (value === undefined) return undefined;
  if (value === null) return null;
  return nonnegative(value);
}

function readOptionalAttention(value: unknown): LiveHostUsage["attention"] | undefined {
  if (value === undefined) return undefined;
  if (value === null) return null;
  const row = object(value);
  return {
    switches: count(row.switches),
    looks: count(row.looks),
    glances: count(row.glances),
    looks_without_message: count(row.looks_without_message),
    focused_seconds: nonnegative(row.focused_seconds),
    mean_look_seconds: row.mean_look_seconds === null ? null : nonnegative(row.mean_look_seconds),
    quiet_seconds: row.quiet_seconds === null ? null : nonnegative(row.quiet_seconds),
    messages: count(row.messages),
  };
}

export function readNodeUsage(value: unknown, hours: LiveHostUsage["window_hours"]): LiveHostUsage {
  const data = object(value);
  if (data.scope !== "live_host_usage" || data.window_hours !== hours ||
      typeof data.node !== "string" || data.node.trim() === "") return invalid();
  const tokens = readLiveTokens(data.tokens);
  const costUsd = data.cost_usd === null ? null : nonnegative(data.cost_usd);
  const subCostUsd = data.subscription_cost_usd === null ? null : nonnegative(data.subscription_cost_usd);
  const openaiCost = readOptionalCost(data.openai_cost_usd);
  const anthropicCost = readOptionalCost(data.anthropic_cost_usd);
  const googleCost = readOptionalCost(data.google_cost_usd);
  const attention = readOptionalAttention(data.attention);
  const observed = data.activity === null ? null : object(data.activity);
  const activity = observed === null ? null : {
    agents: count(observed.agents), started: count(observed.started), completed: count(observed.completed),
    failed: count(observed.failed), reconciliation_required: count(observed.reconciliation_required),
  };
  const asOf = instant(data.as_of);
  const since = instant(data.recording_since);
  if (Date.parse(since) > Date.parse(asOf)) return invalid();
  return {
    scope: data.scope, node: data.node, as_of: asOf, window_hours: hours, recording_since: since,
    activity, running: count(data.running), tokens, cost_usd: costUsd, subscription_cost_usd: subCostUsd,
    ...(openaiCost !== undefined ? { openai_cost_usd: openaiCost } : {}),
    ...(anthropicCost !== undefined ? { anthropic_cost_usd: anthropicCost } : {}),
    ...(googleCost !== undefined ? { google_cost_usd: googleCost } : {}),
    ...(attention !== undefined ? { attention } : {}),
  };
}

function readSubscriptionWindow(value: unknown): SubscriptionWindow {
  const row = object(value);
  const { group, name } = row;
  const remaining = nonnegative(row.remaining_percent);
  const duration = row.duration_minutes === null ? null : count(row.duration_minutes);
  if (
    (group !== "default" && group !== "gemini" && group !== "claude_gpt") ||
    (name !== "primary" && name !== "secondary" && name !== "session" && name !== "weekly") ||
    remaining > 100 || duration === 0
  ) return invalid();
  return { group, name, remaining_percent: remaining, duration_minutes: duration,
    resets_at: row.resets_at === null ? null : instant(row.resets_at) };
}

function readSubscriptionBalance(value: unknown, asOf: string): SubscriptionBalance {
  const row = object(value);
  const { provider, account, node } = row;
  if (
    (provider !== "codex" && provider !== "claude" && provider !== "antigravity") ||
    typeof account !== "string" || !/^[a-z0-9][a-z0-9_-]{0,39}$/.test(account) ||
    typeof node !== "string" || !node.trim() || node.length > 80 ||
    !Array.isArray(row.windows) || row.windows.length > 4
  ) return invalid();
  const observed = row.observed_at === null ? null : instant(row.observed_at);
  const expires = row.expires_at === null ? null : instant(row.expires_at);
  const windows = row.windows.map(readSubscriptionWindow);
  if (observed === null || expires === null) {
    if (observed !== expires || windows.length > 0) return invalid();
  } else if (!windows.length || Date.parse(observed) > Date.parse(asOf) ||
      Date.parse(observed) >= Date.parse(expires)) return invalid();
  const slots = new Set<string>();
  for (const window of windows) {
    const valid = provider === "codex"
      ? window.group === "default" && (window.name === "primary" || window.name === "secondary")
      : (provider === "claude" ? window.group === "default" : window.group !== "default") &&
        (window.name === "session" || window.name === "weekly");
    const slot = `${window.group}/${window.name}`;
    if (!valid || slots.has(slot)) return invalid();
    slots.add(slot);
  }
  return { provider, account, node, observed_at: observed, expires_at: expires, windows };
}

export function readNodeBalances(value: unknown): LiveSubscriptionBalances {
  const row = object(value);
  const observed = instant(row.observed_at);
  if (!Array.isArray(row.entries) || row.entries.length > 128 ||
      !Array.isArray(row.unavailable_nodes)) return invalid();
  const entries = row.entries.map((entry) => readSubscriptionBalance(entry, observed));
  if (entries.length !== new Set(entries.map(({ provider, account }) => `${provider}/${account}`)).size) return invalid();
  const nodes = row.unavailable_nodes.map((node: unknown) => {
    if (typeof node !== "string" || !node.trim() || node.length > 80) return invalid();
    return node;
  });
  if (nodes.length !== new Set(nodes).size) return invalid();
  return { observed_at: observed, entries, unavailable_nodes: nodes };
}
