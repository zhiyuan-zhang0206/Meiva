import {
  INSPECTOR_ACTIVITY_WINDOWS, type AgentInspectStatistics, type FrozenChatAgent,
  type FrozenInspectorFacts, type OngoingDocument,
} from "../../contracts/types";
import { ApiError } from "../gateway/plans";

export type FrozenContextKind = "to-user" | "ongoing" | "inspector";

export function frozenContextUnavailable(status = 503, retryable = false) {
  return new ApiError(status, "Frozen context is unavailable.", {
    code: "frozen_context_unavailable", retryable,
  });
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function optionalText(value: unknown): value is string | null | undefined {
  return value === undefined || value === null || typeof value === "string";
}

function optionalInstant(value: unknown): value is string | null | undefined {
  return optionalText(value) &&
    (value == null || (/T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value))));
}

type Cost = AgentInspectStatistics["cost"];
type ActivityWindow = (typeof INSPECTOR_ACTIVITY_WINDOWS)[number];

const AMOUNTS = ["cost_usd", "cost_usd_api", "cost_usd_subscription"] as const satisfies readonly (keyof Cost)[];
const COUNTS = [
  "unpriced_calls", "unpriced_calls_api", "unpriced_calls_subscription", "llm_calls",
  "incomplete_usage_reports", "tokens_in", "tokens_out", "tokens_cached", "tokens_reasoning",
] as const satisfies readonly (keyof Cost)[];

function nonnegative(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function readCost(value: unknown): value is Cost {
  if (!record(value)) return false;
  const cache = value.cache_hit_pct;
  return AMOUNTS.every((key) => nonnegative(value[key])) &&
    COUNTS.every((key) => nonnegative(value[key]) && Number.isSafeInteger(value[key])) &&
    (cache === null || (nonnegative(cache) && cache <= 100));
}

function preciseInstant(stamp: string): string | null {
  const match = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$/.exec(stamp);
  if (!match) return null;
  const [, base, fraction = "", offset] = match;
  const second = Date.parse(base + offset);
  return Number.isFinite(second) ? `${second}.${fraction.replace(/0+$/, "")}` : null;
}

function validWindow(row: unknown, hours: ActivityWindow, alias: string): row is AgentInspectStatistics {
  return record(row) && typeof row.agent_id === "number" && Number.isSafeInteger(row.agent_id) &&
    String(row.agent_id) === alias && row.window_hours === hours && row.applied_window_hours === hours &&
    readCost(row.cost);
}

function readActivity(value: unknown, alias: string, snapshotAt: string): FrozenInspectorFacts["activity"] {
  if (value === undefined) return undefined;
  if (!record(value) || typeof value.as_of !== "string" || !Array.isArray(value.windows) ||
      value.windows.length !== INSPECTOR_ACTIVITY_WINDOWS.length) throw frozenContextUnavailable(502);
  const asOf = preciseInstant(value.as_of);
  if (asOf === null || asOf !== preciseInstant(snapshotAt)) throw frozenContextUnavailable(502);
  const input = value.windows;
  const windows = INSPECTOR_ACTIVITY_WINDOWS.map((hours, index) => {
    const row: unknown = input[index];
    if (!validWindow(row, hours, alias)) throw frozenContextUnavailable(502);
    return row;
  });
  return { as_of: value.as_of, windows };
}

export function readFrozenInspector(
  value: unknown, expected: FrozenChatAgent, manifest: string, snapshotAt: string,
): FrozenInspectorFacts {
  if (!record(value)) throw frozenContextUnavailable(502);
  const row = value;
  const { spawned_at, llm_model, reasoning_effort } = row;
  if (row.state !== "ready" || row.agent !== expected.agent || row.alias !== expected.alias ||
      row.owner !== expected.owner || row.harness !== expected.harness || row.manifest_sha256 !== manifest ||
      !optionalInstant(spawned_at) || !optionalText(llm_model) || !optionalText(reasoning_effort)) {
    throw frozenContextUnavailable(502);
  }
  const activity = readActivity(row.activity, expected.alias, snapshotAt);
  return {
    state: "ready", agent: expected.agent, alias: expected.alias, owner: expected.owner, harness: expected.harness,
    manifest_sha256: manifest, spawned_at, llm_model, reasoning_effort, ...(activity ? { activity } : {}),
  };
}

export function readFrozenContext(value: unknown): OngoingDocument {
  if (typeof value !== "object" || value === null || !("state" in value)) {
    throw frozenContextUnavailable(502);
  }
  if (value.state === "unavailable") throw frozenContextUnavailable();
  if (!("modified_at" in value) || !("version" in value)) throw frozenContextUnavailable(502);
  const { modified_at, version } = value;
  if (modified_at !== null && (typeof modified_at !== "string" || !Number.isFinite(Date.parse(modified_at)))) {
    throw frozenContextUnavailable(502);
  }
  if (version !== null && (typeof version !== "string" || !/^[0-9a-f]{64}$/.test(version))) {
    throw frozenContextUnavailable(502);
  }
  if (value.state === "empty") {
    if ("content" in value && value.content !== null) throw frozenContextUnavailable(502);
    return { content: null, modified_at, version };
  }
  if (value.state !== "ready" || !("content" in value) || typeof value.content !== "string" ||
      value.content.trim().length === 0 || version === null) {
    throw frozenContextUnavailable(502);
  }
  return { content: value.content, modified_at, version };
}
