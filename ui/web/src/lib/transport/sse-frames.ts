import type { SystemEvent, TimelineDraftKind, TimelineSignal } from "../contracts/types";

const MAX_PARSE_FAILURES = 3;

export type SystemFrame =
  | { kind: "heartbeat" }
  | { kind: "events"; events: SystemEvent[] }
  | { kind: "malformed"; error: unknown };

// meiva:note
// A heartbeat (`{"role":"heartbeat"}`) is a liveness frame, not a business event,
// so it is classified and never fanned out. A batch frame (`[...]` from the
// all-events stream) keeps its object members and drops the rest instead of
// casting corrupt members into SystemEvents.
// meiva:link ui/web/src/docs/frontend-data-flow/frontend-data-flow.md
function isHeartbeatPayload(item: unknown): boolean {
  return typeof item === "object" && item !== null && "role" in item && item.role === "heartbeat";
}

function isSystemEventObject(item: unknown): item is SystemEvent {
  return typeof item === "object" && item !== null;
}

export function classifySystemFrame(raw: string): SystemFrame {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    return { kind: "malformed", error };
  }
  if (Array.isArray(parsed)) {
    const events: SystemEvent[] = [];
    for (const item of parsed) {
      if (!isSystemEventObject(item)) continue;
      if (isHeartbeatPayload(item)) continue;
      events.push(item);
    }
    return { kind: "events", events };
  }
  if (isHeartbeatPayload(parsed)) {
    return { kind: "heartbeat" };
  }
  return { kind: "events", events: isSystemEventObject(parsed) ? [parsed] : [] };
}

export function selectedAgentEvents(events: SystemEvent[], activeId: number | null): SystemEvent[] {
  if (activeId === null) return [];
  return events.filter((event) => event.agent_id === 0 || event.agent_id === activeId);
}

export function nextParseFailures(failures: number): { failures: number; reopen: boolean } {
  const next = failures + 1;
  return next >= MAX_PARSE_FAILURES ? { failures: 0, reopen: true } : { failures: next, reopen: false };
}

function isSequence(value: unknown): value is string {
  return typeof value === "string" && /^(0|[1-9][0-9]{0,18})$/.test(value)
    && BigInt(value) <= BigInt("9223372036854775807");
}

function isDraftKind(value: unknown): value is TimelineDraftKind {
  return (
    value === "input" ||
    value === "reply" ||
    value === "reasoning" ||
    value === "tool_call" ||
    value === "tool_result"
  );
}

function isOptionalBoolean(value: unknown): value is boolean | null | undefined {
  return value === undefined || value === null || typeof value === "boolean";
}

function isOptionalString(value: unknown): value is string | null | undefined {
  return value === undefined || value === null || typeof value === "string";
}

function isOptionalInt(value: unknown): value is number | null | undefined {
  return (
    value === undefined ||
    value === null ||
    (typeof value === "number" && Number.isSafeInteger(value))
  );
}

export function readTimelineSignal(
  value: unknown,
  onMissingStartedAt?: (agentId: number) => void,
): TimelineSignal | null {
  if (typeof value !== "object" || value === null || !("role" in value) || !("agent_id" in value)) return null;
  const { agent_id } = value;
  if (typeof agent_id !== "number" || !Number.isSafeInteger(agent_id) || agent_id <= 0) return null;
  if (value.role === "timeline_head" && "head_seq" in value && isSequence(value.head_seq)
      && "freshness" in value && (value.freshness === "fresh" || value.freshness === "stale")) {
    return { role: value.role, agent_id, head_seq: value.head_seq, freshness: value.freshness };
  }
  if (value.role === "timeline_draft" && "epoch" in value && typeof value.epoch === "number"
      && "context_id" in value && typeof value.context_id === "string"
      && "turn_id" in value && typeof value.turn_id === "string"
      && "block_id" in value && (value.block_id === null || typeof value.block_id === "string")
      && (!("kind" in value) || isDraftKind(value.kind))
      && "delta_seq" in value && isSequence(value.delta_seq) && value.delta_seq !== "0"
      && "op" in value && (value.op === "append" || value.op === "clear" || value.op === "replace")
      && "text" in value && typeof value.text === "string") {
    if (!("started_at" in value) || typeof value.started_at !== "string") {
      onMissingStartedAt?.(agent_id);
      return null;
    }
    const endedAt = "ended_at" in value ? value.ended_at : null;
    const done = "done" in value ? value.done : undefined;
    const source = "source" in value ? value.source : undefined;
    const inboundId = "inbound_id" in value ? value.inbound_id : undefined;
    const browserSendId = "browser_send_id" in value ? value.browser_send_id : undefined;
    const isError = "is_error" in value ? value.is_error : undefined;
    if (
      (endedAt !== null && typeof endedAt !== "string") ||
      !isOptionalBoolean(done) ||
      !isOptionalString(source) ||
      !isOptionalInt(inboundId) ||
      !isOptionalString(browserSendId) ||
      !isOptionalBoolean(isError)
    ) {
      return null;
    }
    const kind: TimelineDraftKind = "kind" in value && isDraftKind(value.kind) ? value.kind : "reply";
    return {
      role: value.role, agent_id, epoch: value.epoch, context_id: value.context_id,
      turn_id: value.turn_id, block_id: value.block_id, kind, delta_seq: value.delta_seq,
      op: value.op, text: value.text, started_at: value.started_at, ended_at: endedAt,
      ...(done !== undefined ? { done } : {}),
      ...(source !== undefined ? { source } : {}),
      ...(inboundId !== undefined ? { inbound_id: inboundId } : {}),
      ...(browserSendId !== undefined ? { browser_send_id: browserSendId } : {}),
      ...(isError !== undefined ? { is_error: isError } : {}),
    };
  }
  return null;
}
