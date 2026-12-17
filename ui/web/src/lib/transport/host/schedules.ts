import type {
  NodeScheduleScope,
  NodeScheduleScopeIssue,
  NodeSchedulesSnapshot,
  NodeScheduleTarget,
  ScheduleLogsView,
  ScheduleRunView,
  ScheduleSummary,
} from "../../contracts/types";
import { ApiError } from "../api-error";

const SCHEDULES = "/api/schedules";

export interface NodeSchedulesClient {
  list(signal?: AbortSignal): Promise<NodeSchedulesSnapshot>;
  get(target: NodeScheduleTarget, signal?: AbortSignal): Promise<ScheduleSummary>;
  start(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  stop(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  runNow(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  delete(target: NodeScheduleTarget): Promise<{ status: string }>;
  runs(target: NodeScheduleTarget, limit?: number, signal?: AbortSignal): Promise<ScheduleRunView[]>;
  logs(target: NodeScheduleTarget, lines?: number, signal?: AbortSignal): Promise<ScheduleLogsView>;
}

function invalid(): never {
  throw new ApiError(502, "The node returned invalid Schedules data.");
}

function asObject(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return invalid();
  return Object.fromEntries(Object.entries(value));
}

function asString(value: unknown): string {
  return typeof value === "string" ? value : invalid();
}

function asNullableString(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return asString(value);
}

function asInt(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) return invalid();
  return value;
}

function asNullableInt(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  return asInt(value);
}

function asBool(value: unknown): boolean {
  return typeof value === "boolean" ? value : invalid();
}

function asInstant(value: unknown): string {
  if (
    typeof value !== "string" ||
    !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value) ||
    !Number.isFinite(Date.parse(value))
  ) {
    return invalid();
  }
  return value;
}

function asNullableInstant(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return asInstant(value);
}

function asScope(value: unknown): NodeScheduleScope {
  if (value === "machine" || value === "local_agent" || value === "external") return value;
  return invalid();
}

function asTrigger(value: unknown): ScheduleSummary["trigger_kind"] {
  if (value === "at" || value === "cron" || value === "every") return value;
  return invalid();
}

function asPlacementStatus(value: unknown): ScheduleSummary["placement_status"] {
  if (
    value === "ok" ||
    value === "unregistered" ||
    value === "paused" ||
    value === "stopped" ||
    value === "offline"
  ) {
    return value;
  }
  return invalid();
}

function readEntry(value: unknown, fallbackObservedAt?: string): ScheduleSummary {
  const row = asObject(value);
  const id = asInt(row.id);
  if (id < 1) return invalid();
  const host = asString(row.host);
  const scope = asScope(row.scope);
  const scopeAgent = asNullableString(row.scope_agent);
  if ((scope === "local_agent") !== (scopeAgent !== null)) return invalid();
  const scheduleKey = asString(row.schedule_key);
  if (!scheduleKey) return invalid();
  const created = row.created_at === null || row.created_at === undefined
    ? (fallbackObservedAt ?? "1970-01-01T00:00:00Z")
    : asInstant(row.created_at);
  const updated = row.updated_at === null || row.updated_at === undefined
    ? (fallbackObservedAt ?? "1970-01-01T00:00:00Z")
    : asInstant(row.updated_at);
  return {
    id,
    schedule_key: scheduleKey,
    host,
    scope,
    scope_agent: scopeAgent,
    name: asString(row.name),
    description: asNullableString(row.description),
    command: asString(row.command),
    enabled: asBool(row.enabled),
    status: asString(row.status),
    last_error: asNullableString(row.last_error),
    created_at: created,
    updated_at: updated,
    machine: asString(row.machine),
    host_plugin: asNullableString(row.plugin_name),
    host_agent_id: asNullableInt(row.agent_id),
    created_by_agent_id: asNullableInt(row.created_by_agent_id),
    managed: asBool(row.managed),
    trigger_kind: asTrigger(row.trigger_kind),
    run_at: asNullableInstant(row.run_at),
    cron_expr: asNullableString(row.cron_expr),
    interval_seconds: asNullableInt(row.interval_seconds),
    timezone: asString(row.timezone),
    timeout_seconds: asInt(row.timeout_seconds),
    next_launch_at: asNullableInstant(row.next_launch_at),
    placement_status: asPlacementStatus(row.placement_status),
    placement_reason: asNullableString(row.placement_reason),
  };
}

function readScopeIssue(value: unknown): NodeScheduleScopeIssue {
  const row = asObject(value);
  const reason = asString(row.reason);
  if (!reason.trim()) return invalid();
  return {
    host: asString(row.host),
    scope: asScope(row.scope),
    scope_agent: asNullableString(row.scope_agent),
    agent_id: asNullableInt(row.agent_id),
    reason,
  };
}

export function readNodeSchedulesSnapshot(value: unknown): NodeSchedulesSnapshot {
  const data = asObject(value);
  const observedAt = asInstant(data.observed_at);
  if (
    !Array.isArray(data.schedules) ||
    !Array.isArray(data.unavailable_nodes) ||
    !Array.isArray(data.unavailable_scopes)
  ) {
    return invalid();
  }
  const schedules = data.schedules.map((entry) => readEntry(entry, observedAt));
  if (new Set(schedules.map((entry) => entry.schedule_key)).size !== schedules.length) return invalid();
  const unavailableNodes = data.unavailable_nodes.map((node: unknown) => {
    const text = asString(node);
    if (!text.trim()) return invalid();
    return text;
  });
  if (new Set(unavailableNodes).size !== unavailableNodes.length) return invalid();
  const unavailableScopes = data.unavailable_scopes.map(readScopeIssue);
  return {
    observed_at: observedAt,
    schedules,
    unavailable_nodes: unavailableNodes,
    unavailable_scopes: unavailableScopes,
  };
}

function readRuns(value: unknown): ScheduleRunView[] {
  if (!Array.isArray(value)) return invalid();
  return value.map((item) => {
    const row = asObject(item);
    const id = asInt(row.id);
    if (id < 1) return invalid();
    if (row.ok !== null && typeof row.ok !== "boolean") return invalid();
    return {
      id,
      ran_at: asInstant(row.ran_at),
      ok: row.ok,
      agent_id: asNullableInt(row.agent_id),
      note: asNullableString(row.note),
      scheduled_for: asNullableInstant(row.scheduled_for),
    };
  });
}

function readLogs(value: unknown): ScheduleLogsView {
  const row = asObject(value);
  if (!Array.isArray(row.lines)) return invalid();
  return {
    source: asString(row.source),
    lines: row.lines.map(asString),
  };
}

function readDeleteReply(value: unknown): { status: string } {
  const row = asObject(value);
  return { status: asString(row.status) };
}

function targetQuery(
  target: NodeScheduleTarget,
  extra?: Record<string, string>,
): URLSearchParams {
  const query = new URLSearchParams({
    host: target.host,
    scope: target.scope,
    id: String(target.id),
  });
  if (target.scope_agent != null) query.set("scope_agent", target.scope_agent);
  if (extra) {
    for (const [k, v] of Object.entries(extra)) query.set(k, v);
  }
  return query;
}

function targetBody(target: NodeScheduleTarget): NodeScheduleTarget {
  return {
    host: target.host,
    scope: target.scope,
    id: target.id,
    scope_agent: target.scope_agent,
  };
}

type RequestLive = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

export function createNodeSchedulesClient(requestLive: RequestLive): NodeSchedulesClient {
  return {
    async list(signal) {
      return readNodeSchedulesSnapshot(await requestLive(SCHEDULES, signal));
    },
    async get(target, signal) {
      return readEntry(await requestLive(`${SCHEDULES}/item?${targetQuery(target)}`, signal));
    },
    async start(target) {
      return readEntry(await requestLive(`${SCHEDULES}/start`, undefined, targetBody(target)));
    },
    async stop(target) {
      return readEntry(await requestLive(`${SCHEDULES}/stop`, undefined, targetBody(target)));
    },
    async runNow(target) {
      return readEntry(await requestLive(`${SCHEDULES}/run-now`, undefined, targetBody(target)));
    },
    async delete(target) {
      return readDeleteReply(await requestLive(`${SCHEDULES}/delete`, undefined, targetBody(target)));
    },
    async runs(target, limit = 50, signal) {
      const query = targetQuery(target, { limit: String(limit) });
      return readRuns(await requestLive(`${SCHEDULES}/runs?${query}`, signal));
    },
    async logs(target, lines = 200, signal) {
      const query = targetQuery(target, { lines: String(lines) });
      return readLogs(await requestLive(`${SCHEDULES}/logs?${query}`, signal));
    },
  };
}
