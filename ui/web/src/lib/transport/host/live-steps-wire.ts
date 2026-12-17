import type { AgentStepsSnapshot, StepItem } from "@/lib/contracts/types";

import { record } from "./wire-values";

const STEP_STATUSES = ["pending", "in_progress", "done", "blocked", "skipped"] as const;

function utcOrOffsetInstant(value: unknown): value is string {
  return typeof value === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) &&
    Number.isFinite(Date.parse(value));
}

function isStepItem(value: unknown): value is StepItem {
  return record(value) && typeof value.title === "string" &&
    STEP_STATUSES.some((candidate) => candidate === value.status) &&
    (value.blocked_reason === null || typeof value.blocked_reason === "string") &&
    utcOrOffsetInstant(value.status_changed_at);
}

export function isAgentStepsSnapshot(value: unknown): value is AgentStepsSnapshot {
  return record(value) && Array.isArray(value.steps) && value.steps.every(isStepItem) &&
    (value.updated_at === null || utcOrOffsetInstant(value.updated_at)) &&
    typeof value.max_visible_items === "number" &&
    Number.isSafeInteger(value.max_visible_items) && value.max_visible_items >= 1;
}

export function parseAgentStepsSnapshot(value: unknown): AgentStepsSnapshot {
  if (!isAgentStepsSnapshot(value)) throw new Error("Invalid agent steps snapshot.");
  return value;
}
