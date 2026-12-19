import {
  validateAgentRoster, validateLiveHostModel, validateLiveRosterAgent,
  validateLiveCliTurn, validateLivePriorMessage, validateLiveTimelineEntry, validateLiveTimelinePage, type Validator,
} from "./wire-validators-generated.cjs";

import type { AgentUuid, LiveCliTurnWire, LivePriorMessageWire, LiveTimelineEntryWire, LiveWorkItemWire, LiveConversationLink, LiveRosterAgentWire, LiveWorkspaceDocument } from "@/lib/contracts/types";

import { isChatAttachment, type ChatAttachment } from "./inbox-wire";
import { positiveInt64, record } from "./wire-values";

export interface LiveChatAgent extends LiveConversationLink {
  readonly node: string;
  readonly harness: string;
  readonly alias: string | null;
  readonly capabilities: LiveRosterAgentWire["capabilities"];
}

const STATUS = ["received", "running", "completed", "failed", "reconciliation_required"] as const;
type TurnStatus = (typeof STATUS)[number];

type WireEntry = LiveTimelineEntryWire;
type WireCliTurn = LiveCliTurnWire;

type WireWorkItem = LiveWorkItemWire;

/** A step of a turn's work as served; the flags the host always sends default when a step is built locally. */
export type LiveWorkItem = Omit<WireWorkItem, "show_timestamp" | "user_facing"> &
  Partial<Pick<WireWorkItem, "show_timestamp" | "user_facing">>;

export type LiveInboxTurn = Omit<WireEntry, "inbox_id_decimal" | "work_items"> & {
  readonly inbox_id_decimal?: string;
  readonly work_items?: readonly LiveWorkItem[] | null;
};

export type LiveCliTurn = Omit<WireCliTurn, "result"> & {
  readonly result?: WireCliTurn["result"];
};

/** A timeline entry: an inbox row or a CLI turn, each with its own `timeline_key`. */
export type LiveTurn = LiveInboxTurn | LiveCliTurn;

export type PriorChatMessage = LivePriorMessageWire;

export interface LiveTimelinePage {
  readonly entries: LiveTurn[];
  readonly server_now?: string;
  readonly next_cursor: string | null;
  readonly attached_run_status?: "running" | "idle" | "unavailable";
  readonly prior_messages?: readonly PriorChatMessage[];
  readonly next_before_prior_id?: string | null;
}

export function readLiveWorkspaceDocument(value: unknown): LiveWorkspaceDocument {
  if (record(value)) {
    if (value.content === null && value.modified_at === null) return { content: null, modified_at: null };
    if (typeof value.content === "string" && typeof value.modified_at === "string" &&
        /(?:Z|\+00:00)$/.test(value.modified_at) && Number.isFinite(Date.parse(value.modified_at))) {
      return { content: value.content, modified_at: value.modified_at };
    }
  }
  throw new Error("Invalid live workspace document.");
}

function integer(value: unknown, minimum: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= minimum;
}

function status(value: unknown): value is TurnStatus {
  return STATUS.some((known) => known === value);
}

function acyclicLineage(agents: readonly LiveChatAgent[]): boolean {
  const parents = new Map<AgentUuid, AgentUuid>();
  for (const { agent, parent } of agents) {
    if (parent) parents.set(agent, parent.agent);
  }
  for (const start of parents.keys()) {
    const seen = new Set<AgentUuid>();
    let agent: AgentUuid | undefined = start;
    while (agent !== undefined) {
      if (seen.has(agent)) return false;
      seen.add(agent);
      const parent = parents.get(agent);
      parents.delete(agent);
      agent = parent;
    }
  }
  return true;
}

function validRosterIdentity(row: LiveRosterAgentWire): boolean {
  const { alias, parent, active_schedules, shells, subagents, chat_view } = row;
  return (alias === null || positiveInt64(alias)) &&
    (parent?.alias == null || positiveInt64(parent.alias)) &&
    (!chat_view || ((chat_view.seen_seq === "0" || positiveInt64(chat_view.seen_seq)) &&
      (chat_view.manual_unread_revision === null || positiveInt64(chat_view.manual_unread_revision)))) &&
    (active_schedules?.every((item) => item.source === "platform"
      ? item.id !== null && item.external_id === null
      : item.id === null && item.external_id !== null) ?? true) &&
    (shells?.every((item) => item.source === "platform"
      ? item.task_id.startsWith("shell:") && item.shell_session_id != null && item.harness == null
      : item.task_id.startsWith("harness:") && item.shell_session_id == null && !item.inspectable) ?? true) &&
    (subagents?.every((item) => item.source === "harness"
      ? item.agent == null && item.external_id != null && item.alias == null && !item.display_to_user
      : item.agent != null && item.external_id == null && (item.alias === null || positiveInt64(item.alias))) ?? true);
}

function liveAgent(row: LiveRosterAgentWire, hostModel: unknown): LiveChatAgent {
  const settings = validateLiveHostModel(hostModel) ? hostModel : undefined;
  return {
    ...row,
    kind: row.kind ?? undefined,
    status: row.status ?? undefined,
    parent: row.parent ?? undefined,
    spawned_at: row.spawned_at ?? undefined,
    context_usage: row.context_usage ?? undefined,
    llm_model: settings?.model ?? row.llm_model ?? undefined,
    reasoning_effort: settings ? settings.reasoning_effort ?? undefined : row.reasoning_effort ?? undefined,
    active_schedules: row.active_schedules ?? undefined,
    active_workers_count: row.active_workers_count ?? undefined,
    shells: row.shells ?? undefined,
    subagents: row.subagents?.map((worker) => ({
      ...worker,
      source: worker.source ?? "platform",
      active_shells_count: worker.active_shells_count ?? 0,
      active_schedules_count: worker.active_schedules_count ?? 0,
      active_workers_count: worker.active_workers_count ?? 0,
    })),
  };
}

export function readLiveRosterResult(value: unknown, report: Report): {
  agents: LiveChatAgent[];
  incompleteNodes: ReadonlySet<string>;
} {
  if (!validateAgentRoster(value)) {
    throw new Error(`Invalid live Chat roster: ${problem(validateAgentRoster)}.`);
  }
  const agents: LiveChatAgent[] = [];
  for (const [index, raw] of value.agents.entries()) {
    const { host_model, ...row } = record(raw) ? raw : {};
    if (!validateLiveRosterAgent(row)) {
      report(`malformed roster row ${index + 1}: ${problem(validateLiveRosterAgent)}`);
    } else if (!validRosterIdentity(row)) {
      report(`roster row ${index + 1} has inconsistent IDs or activity sources`);
    } else {
      agents.push(liveAgent(row, host_model));
    }
  }
  if (new Set(agents.map(({ agent }) => agent)).size !== agents.length || !acyclicLineage(agents)) {
    throw new Error("Invalid live Chat roster lineage.");
  }
  return { agents, incompleteNodes: new Set(value.incomplete_nodes) };
}

function readPriorMessages(value: readonly unknown[], cursor: string | null): readonly PriorChatMessage[] {
  const messages: PriorChatMessage[] = [];
  for (const message of value) {
    if (cursor !== null || !validateLivePriorMessage(message)) throw new Error("Invalid prior Chat messages.");
    messages.push(message);
  }
  const seen = new Set<string>();
  let previous = -Infinity;
  for (const message of messages) {
    const at = Date.parse(message.created_at);
    if (seen.has(message.id) || at < previous) throw new Error("Invalid prior Chat ordering.");
    seen.add(message.id);
    previous = at;
  }
  return messages;
}

function readPriorCursor(value: string | null | undefined): string | null | undefined {
  if (value === "latest") throw new Error("Invalid earlier Chat cursor.");
  return value;
}

type Report = (problem: string) => void;

function problem(validate: Validator<unknown>): string {
  const first = validate.errors?.at(0);
  return first === undefined ? "invalid" : `${first.instancePath || "/"} ${first.message ?? "invalid"}`;
}

function rowLabel(value: unknown): string {
  if (record(value) && integer(value.inbox_id, 0)) return `inbox row ${value.inbox_id}`;
  return record(value) && typeof value.timeline_key === "string"
    ? value.timeline_key : "a row without a timeline key";
}

function readTimelineCursor(value: unknown): string | null {
  if (value === null) return null;
  if (typeof value !== "string" ||
      !(value.startsWith("seq1:") || value.startsWith("attached:"))) {
    throw new Error("Invalid live Chat timeline cursor.");
  }
  if (value.startsWith("seq1:") && !positiveInt64(value.slice("seq1:".length))) {
    throw new Error("Invalid live Chat timeline cursor.");
  }
  return value;
}

// meiva:note
// A page is checked as an envelope and then row by row, each against the validator generated from
// the host's own model (`base/agents/history/live_timeline.py`). A row that fails, or repeats an
// already accepted key, is reported and left out, so one bad row never blanks the conversation.
// Rows are keyed and ordered by their own `timeline_key`, and one opaque `next_cursor` continues.
export function readLiveTimeline(value: unknown, before: string | null, report: Report): LiveTimelinePage {
  if (!validateLiveTimelinePage(value)) {
    throw new Error(`Invalid live Chat timeline: ${problem(validateLiveTimelinePage)}.`);
  }
  const entries: LiveTurn[] = [];
  const seen = new Set<string>();
  for (const row of value.entries) {
    if (record(row) && row.entry_kind === "cli_turn") {
      if (!validateLiveCliTurn(row)) {
        report(`malformed CLI turn: ${problem(validateLiveCliTurn)}`);
        continue;
      }
      if (row.publication_id_decimal !== String(row.publication_id)) {
        report(`CLI turn ${row.timeline_key} lost precision`);
        continue;
      }
      if (!positiveInt64(row.timeline_seq)) {
        report(`CLI turn ${row.timeline_key} has an invalid timeline sequence`);
        continue;
      }
      if (seen.has(row.timeline_key)) {
        report(`CLI turn ${row.timeline_key} repeated`);
        continue;
      }
      seen.add(row.timeline_key);
      entries.push(row);
      continue;
    }
    if (!validateLiveTimelineEntry(row)) {
      report(`malformed ${rowLabel(row)}: ${problem(validateLiveTimelineEntry)}`);
      continue;
    }
    if (row.inbox_id_decimal !== String(row.inbox_id)) {
      report(`${rowLabel(row)} lost precision`);
      continue;
    }
    if ((row.timeline_seq !== undefined && !positiveInt64(row.timeline_seq)) ||
        (row.publication_seq !== undefined && !positiveInt64(row.publication_seq))) {
      report(`${rowLabel(row)} has an invalid timeline sequence`);
      continue;
    }
    if (seen.has(row.timeline_key)) {
      report(`${rowLabel(row)} repeated`);
      continue;
    }
    seen.add(row.timeline_key);
    entries.push(row);
  }
  const cursor = readTimelineCursor(value.next_cursor);
  if (cursor !== null && (value.entries.length === 0 || (before !== null && cursor === before))) {
    throw new Error("Invalid live Chat timeline cursor.");
  }
  const earlier = readPriorCursor(value.next_before_prior_id);
  const prior = value.prior_messages == null ? undefined : readPriorMessages(value.prior_messages, cursor);
  if ((earlier !== undefined && cursor !== null) || (earlier != null && !prior?.length)) {
    throw new Error("Invalid earlier Chat cursor.");
  }
  return {
    entries,
    ...(value.server_now == null ? {} : { server_now: value.server_now }),
    next_cursor: cursor,
    ...(value.attached_run_status == null ? {} : { attached_run_status: value.attached_run_status }),
    ...(prior === undefined ? {} : { prior_messages: prior }),
    ...(earlier === undefined ? {} : { next_before_prior_id: earlier }),
  };
}

export function readEarlierChatTimeline(
  value: unknown, before: string, report: (problem: string) => void,
): LiveTimelinePage {
  const page = readLiveTimeline(value, null, report);
  if (page.entries.length !== 0 || page.next_cursor !== null ||
      page.prior_messages === undefined || page.next_before_prior_id === undefined ||
      page.next_before_prior_id === before) {
    throw new Error("Invalid earlier Chat page.");
  }
  return page;
}

export function checkLiveSubmission(value: unknown, agent: LiveChatAgent, operationKey: string) {
  if (!record(value) || value.agent !== agent.agent || value.operation_key !== operationKey ||
      !integer(value.inbox_id, 1) || typeof value.inserted !== "boolean") {
    throw new Error("Invalid live Chat delivery receipt.");
  }
  let attachments: ChatAttachment[] | undefined;
  if (value.attachment_payload !== undefined) {
    const payload: unknown = typeof value.attachment_payload === "string" ? JSON.parse(value.attachment_payload) : null;
    if (!record(payload) || !Array.isArray(payload.attachments) || !payload.attachments.every(isChatAttachment)) {
      throw new Error("Invalid live Chat attachment receipt.");
    }
    attachments = payload.attachments;
  }
  return { inboxId: value.inbox_id, inserted: value.inserted, attachments };
}

export function readLiveCancellation(value: unknown, agent: LiveChatAgent, inbox: string) {
  if (!record(value) || value.agent !== agent.agent || value.inbox_id_decimal !== inbox ||
      !status(value.status) || value.status === "received" ||
      typeof value.cancel_requested !== "boolean") {
    throw new Error("Invalid live Chat cancellation receipt.");
  }
  return { status: value.status, cancel_requested: value.cancel_requested };
}
