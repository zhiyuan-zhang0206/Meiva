import type { AgentRow, FrozenChatAgent, FrozenChatRoster, FrozenChatTimelineEntry, FrozenChatTimelinePage } from "../../contracts/types";

const LAST_SIGNED_ID = "9223372036854775807";

export function frozenId(value: unknown): value is string {
  return typeof value === "string" && /^[1-9][0-9]{0,18}$/.test(value) &&
    (value.length < 19 || value <= LAST_SIGNED_ID);
}

export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function textOrNull(value: unknown): value is string | null {
  return typeof value === "string" || value === null;
}

function date(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function legacyAlias(value: unknown): value is string {
  return frozenId(value) && Number.isSafeInteger(Number(value));
}

function harness(value: unknown): value is FrozenChatAgent["harness"] {
  return value === "meiva" || value === "claude_code" || value === "codex" || value === "antigravity";
}

function agent(value: unknown): value is FrozenChatAgent {
  return record(value) && legacyAlias(value.alias) && typeof value.agent === "string" &&
    typeof value.owner === "string" && harness(value.harness) && textOrNull(value.original_machine) &&
    textOrNull(value.label) && (value.parent_alias === null || legacyAlias(value.parent_alias));
}

function tree(agents: readonly FrozenChatAgent[]): boolean {
  const parents = new Map(agents.map(({ alias, parent_alias }) => [alias, parent_alias]));
  if (parents.size !== agents.length || new Set(agents.map((row) => row.agent)).size !== agents.length) return false;
  for (const row of agents) {
    let ancestor = row.parent_alias;
    const visited = new Set([row.alias]);
    while (ancestor !== null) {
      const parent = parents.get(ancestor);
      if (parent === undefined || visited.has(ancestor)) return false;
      visited.add(ancestor);
      ancestor = parent;
    }
  }
  return true;
}

export function readFrozenRoster(value: unknown): FrozenChatRoster {
  if (!record(value) || !Array.isArray(value.agents) || !value.agents.every(agent) ||
      !date(value.snapshot_at) || !tree(value.agents)) {
    throw new Error("Invalid signed Chat roster");
  }
  const digest = value.manifest_sha256;
  if (digest !== undefined && (typeof digest !== "string" || !/^[0-9a-f]{64}$/.test(digest))) {
    throw new Error("Invalid signed Chat manifest digest");
  }
  return {
    agents: value.agents, snapshot_at: value.snapshot_at,
    ...(digest !== undefined ? { manifest_sha256: digest } : {}),
  };
}

function timelineEntry(value: unknown): value is FrozenChatTimelineEntry {
  return record(value) && frozenId(value.id) && frozenId(value.legacy_id) && date(value.created_at) &&
    textOrNull(value.content) && value.reply_unavailable === (value.content === null) &&
    typeof value.attachment_unavailable === "boolean" &&
    ((value.kind === "input" && value.seen === null) || (value.kind === "reply" && typeof value.seen === "boolean"));
}

export function readFrozenTimeline(value: unknown): FrozenChatTimelinePage {
  if (!record(value) || !Array.isArray(value.entries) || !value.entries.every(timelineEntry) ||
      (value.next_after_id !== null && (!frozenId(value.next_after_id) || value.next_after_id !== value.entries.at(-1)?.id))) {
    throw new Error("Invalid signed Chat timeline");
  }
  return { entries: value.entries, next_after_id: value.next_after_id };
}

export function frozenAgentRow(row: FrozenChatAgent): AgentRow {
  return {
    agent_id: Number(row.alias), agent_uuid: row.agent, label: row.label, harness: row.harness,
    machine: row.original_machine ?? row.owner, display_to_user: true,
    spawner: row.parent_alias === null ? "" : `agent:${row.parent_alias}`,
    fork_source_agent_id: null,
    status: "idling", liveness_state: "unknown", spawned_at: "", last_active_at: "", last_inbound_at: "",
    supports_vision: null, llm_model: null, reasoning_effort: null, has_pending_question: false,
    has_unread_user_messages: false,
    capabilities: { can_fork: false, can_compact: false, can_attach: false, can_restart_while_running: false, has_context_meter: false },
  };
}
