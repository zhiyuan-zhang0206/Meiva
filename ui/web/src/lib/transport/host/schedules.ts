import {
  SCHEDULES,
  SCHEDULES_DELETE,
  SCHEDULES_ITEM,
  SCHEDULES_LOGS,
  SCHEDULES_RUN_NOW,
  SCHEDULES_RUNS,
  SCHEDULES_START,
  SCHEDULES_STOP,
} from "@/lib/contracts/constants-generated";
import type {
  NodeScheduleScopeIssue,
  NodeSchedulesSnapshot,
  NodeScheduleTarget,
  ScheduleLogsView,
  ScheduleRunView,
  ScheduleSummary,
} from "../../contracts/types";
import { ApiError } from "../api-error";
import {
  validateHostScheduleEntry,
  validateHostScheduleScopeIssue,
  validateHostSchedulesSnapshot,
  validateScheduleDeleteReply,
  validateScheduleLogsView,
  validateScheduleRunView,
} from "./wire-validators-generated.cjs";

export interface NodeSchedulesClient {
  list(signal?: AbortSignal): Promise<NodeSchedulesSnapshot>;
  get(target: NodeScheduleTarget, signal?: AbortSignal): Promise<ScheduleSummary>;
  start(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  stop(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  runNow(target: NodeScheduleTarget): Promise<ScheduleSummary>;
  delete(target: NodeScheduleTarget): Promise<{ status: "deleted" }>;
  runs(target: NodeScheduleTarget, limit?: number, signal?: AbortSignal): Promise<ScheduleRunView[]>;
  logs(target: NodeScheduleTarget, lines?: number, signal?: AbortSignal): Promise<ScheduleLogsView>;
}

function invalid(): never {
  throw new ApiError(502, "The node returned invalid Schedules data.");
}

function readEntry(value: unknown): ScheduleSummary {
  if (!validateHostScheduleEntry(value) || value.id < 1) return invalid();
  return value;
}

function readScopeIssue(value: unknown): NodeScheduleScopeIssue {
  if (!validateHostScheduleScopeIssue(value) || !value.reason.trim()) return invalid();
  return value;
}

export function readNodeSchedulesSnapshot(value: unknown): NodeSchedulesSnapshot {
  if (!validateHostSchedulesSnapshot(value)) return invalid();
  const schedules = value.schedules.map(readEntry);
  if (new Set(schedules.map((entry) => entry.schedule_key)).size !== schedules.length) return invalid();
  const unavailableNodes = (value.unavailable_nodes ?? []).map((node) => {
    if (typeof node !== "string" || !node.trim()) return invalid();
    return node;
  });
  if (new Set(unavailableNodes).size !== unavailableNodes.length) return invalid();
  return {
    observed_at: value.observed_at,
    schedules,
    unavailable_nodes: unavailableNodes,
    unavailable_scopes: (value.unavailable_scopes ?? []).map(readScopeIssue),
  };
}

function readRuns(value: unknown): ScheduleRunView[] {
  if (!Array.isArray(value) || !value.every(validateScheduleRunView)) return invalid();
  return value;
}

function readLogs(value: unknown): ScheduleLogsView {
  if (!validateScheduleLogsView(value)) return invalid();
  return value;
}

function readDeleteReply(value: unknown): { status: "deleted" } {
  if (!validateScheduleDeleteReply(value)) return invalid();
  return { status: value.status };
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
      return readEntry(await requestLive(`${SCHEDULES_ITEM}?${targetQuery(target)}`, signal));
    },
    async start(target) {
      return readEntry(await requestLive(SCHEDULES_START, undefined, targetBody(target)));
    },
    async stop(target) {
      return readEntry(await requestLive(SCHEDULES_STOP, undefined, targetBody(target)));
    },
    async runNow(target) {
      return readEntry(await requestLive(SCHEDULES_RUN_NOW, undefined, targetBody(target)));
    },
    async delete(target) {
      return readDeleteReply(await requestLive(SCHEDULES_DELETE, undefined, targetBody(target)));
    },
    async runs(target, limit = 50, signal) {
      const query = targetQuery(target, { limit: String(limit) });
      return readRuns(await requestLive(`${SCHEDULES_RUNS}?${query}`, signal));
    },
    async logs(target, lines = 200, signal) {
      const query = targetQuery(target, { lines: String(lines) });
      return readLogs(await requestLive(`${SCHEDULES_LOGS}?${query}`, signal));
    },
  };
}
