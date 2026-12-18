import { HARNESSES } from "@/lib/contracts/models";
import {
  validateLiveCliTurn, validateLivePriorMessage, validateLiveTimelineEntry, validateLiveTimelinePage, type Validator,
} from "@/lib/contracts/validators-generated.cjs";

import { isAgentUuid, type LiveChatCapabilities, type LivePriorMessage, type LiveTimelineEntryWire, type LiveWorkItemWire, type LiveConversationLink, type LiveSchedule, type LiveShell, type LiveSubagent, type LiveWorkspaceDocument } from "@/lib/contracts/types";

import { isChatView } from "./view-wire";
import { isChatAttachment, type ChatAttachment } from "./inbox-wire";
import { positiveInt64, record } from "./wire-values";

export interface LiveChatAgent extends LiveConversationLink {
  readonly node: string;
  readonly harness: string;
  readonly generation: number;
  readonly alias: string | null;
  readonly capabilities: LiveChatCapabilities & { readonly submit: boolean; readonly stop: boolean; readonly attachments?: true; readonly workspace_files?: true; readonly activity?: true };
}

const STATUS = ["received", "running", "completed", "failed", "reconciliation_required"] as const;
type TurnStatus = (typeof STATUS)[number];

type WireEntry = LiveTimelineEntryWire;

type WireWorkItem = LiveWorkItemWire;

/** A step of a turn's work as served; the flags the host always sends default when a step is built locally. */
export type LiveWorkItem = Omit<WireWorkItem, "show_timestamp" | "user_facing"> &
  Partial<Pick<WireWorkItem, "show_timestamp" | "user_facing">>;

/** A timeline entry: an inbox row as served, or a CLI turn laid out right after the row it follows. */
export type LiveTurn = Omit<WireEntry, "entry_kind" | "cli_turns" | "inbox_id_decimal" | "work_items"> & {
  readonly inbox_id_decimal?: string;
  readonly entry_kind?: WireEntry["entry_kind"] | "cli_turn";
  readonly work_items?: readonly LiveWorkItem[] | null;
};

export type PriorChatMessage = LivePriorMessage;

export interface LiveTimelinePage {
  readonly entries: LiveTurn[];
  readonly server_now?: string;
  readonly next_before_id: number | null;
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

function displayText(value: unknown): boolean {
  return value === undefined ||
    (typeof value === "string" && value.length <= 256 && value.trim().length > 0);
}

function lineage(value: Record<string, unknown>): boolean {
  const parent = value.parent_alias;
  if (parent !== undefined && (!positiveInt64(parent) || parent === value.alias)) return false;
  const ancestors = value.ancestors;
  if (ancestors === undefined) return true;
  if (!Array.isArray(ancestors) || ancestors.length === 0 || ancestors.length > 32) return false;
  const seen = new Set<unknown>([value.alias]);
  for (const entry of ancestors) {
    if (!record(entry) || !positiveInt64(entry.alias) || seen.has(entry.alias) || !displayText(entry.label)) return false;
    seen.add(entry.alias);
  }
  const first: unknown = ancestors[0];
  return record(first) && first.alias === parent;
}

function scheduleInstant(value: unknown): boolean {
  return value === null || (typeof value === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) &&
    Number.isFinite(Date.parse(value)));
}

function schedule(value: unknown): value is LiveSchedule {
  if (!record(value)) return false;
  const identity = value.source === "platform"
    ? integer(value.id, 1) && value.external_id === null
    : value.source === "harness" && value.id === null &&
      typeof value.external_id === "string" && value.external_id.length > 0;
  return identity && typeof value.name === "string" && value.name.trim().length > 0 &&
    (value.status === "scheduled" || value.status === "running" || value.status === "stopped" || value.status === "error") &&
    (value.trigger_kind === "at" || value.trigger_kind === "cron" || value.trigger_kind === "every") &&
    (value.cron_expr === null || typeof value.cron_expr === "string") &&
    (value.interval_seconds === null || integer(value.interval_seconds, 1)) &&
    (value.timezone === null || typeof value.timezone === "string") &&
    scheduleInstant(value.run_at) && scheduleInstant(value.next_launch_at);
}

function subagent(value: unknown): boolean {
  if (!record(value)) return false;
  const source = value.source;
  const identity = source === "harness"
    ? (value.agent === undefined || value.agent === null) &&
      typeof value.external_id === "string" && value.external_id.length > 0 && value.external_id.length <= 128 &&
      (value.alias === undefined || value.alias === null) &&
      value.display_to_user === false
    : (source === undefined || source === "platform") &&
      isAgentUuid(value.agent) &&
      (value.external_id === undefined || value.external_id === null) &&
      (value.alias === null || positiveInt64(value.alias)) &&
      typeof value.display_to_user === "boolean";
  return identity &&
    (value.label === undefined || value.label === null || typeof value.label === "string") &&
    (value.status === "running" || value.status === "idling") &&
    HARNESSES.some((harness) => harness === value.harness) &&
    typeof value.node === "string" && value.node.length > 0 &&
    (value.model === undefined || value.model === null || typeof value.model === "string") &&
    (value.started_at === undefined || scheduleInstant(value.started_at)) &&
    (value.last_active_at === undefined || scheduleInstant(value.last_active_at)) &&
    [value.active_shells_count, value.active_schedules_count, value.active_workers_count]
      .every((count) => count === undefined || integer(count, 0));
}

function shell(value: unknown): value is LiveShell {
  if (!record(value) || value.kind !== "shell" || value.status !== "running" ||
      typeof value.inspectable !== "boolean") return false;
  const identity = value.source === "platform"
    ? typeof value.task_id === "string" && /^shell:[A-Za-z0-9_.:-]{1,128}$/.test(value.task_id) &&
      (value.harness === undefined || value.harness === null) &&
      integer(value.shell_session_id, 0)
    : value.source === "harness" &&
      typeof value.task_id === "string" && /^harness:[A-Za-z0-9_.:-]{1,128}$/.test(value.task_id) &&
      (value.harness === undefined || value.harness === null || HARNESSES.some((harness) => harness === value.harness)) &&
      (value.shell_session_id === undefined || value.shell_session_id === null) &&
      !value.inspectable;
  return identity &&
    (value.label === undefined || value.label === null || typeof value.label === "string") &&
    (value.started_at === undefined || scheduleInstant(value.started_at)) &&
    (value.uptime_seconds === undefined || value.uptime_seconds === null || integer(value.uptime_seconds, 0)) &&
    (value.expires_at === undefined || scheduleInstant(value.expires_at));
}

type OptionalSubagentField = "source" | "active_shells_count" | "active_schedules_count" | "active_workers_count";
type LiveSubagentWire = Omit<LiveSubagent, OptionalSubagentField> & Partial<Pick<LiveSubagent, OptionalSubagentField>>;
type LiveRosterRow = Omit<LiveChatAgent, "subagents"> & {
  readonly host_model?: unknown;
  readonly subagents?: readonly LiveSubagentWire[];
};

function agent(value: unknown): value is LiveRosterRow {
  return record(value) && isAgentUuid(value.agent) && integer(value.generation, 0) &&
    typeof value.node === "string" && value.node.length > 0 &&
    typeof value.harness === "string" && value.harness.length > 0 &&
    (value.alias === null || positiveInt64(value.alias)) &&
    (value.kind === undefined || value.kind === "cluster" || value.kind === "external") &&
    (value.status === undefined || value.status === "online" || value.status === "running" || value.status === "idling") &&
    (value.client_name === undefined || value.client_name === null || typeof value.client_name === "string") &&
    (value.last_seen_at === undefined || value.last_seen_at === null || scheduleInstant(value.last_seen_at)) &&
    (value.label === null || displayText(value.label)) && displayText(value.llm_model) &&
    displayText(value.reasoning_effort) &&
    (value.spawned_at === undefined || (typeof value.spawned_at === "string" &&
      /(?:Z|\+00:00)$/.test(value.spawned_at) && Number.isFinite(Date.parse(value.spawned_at)))) &&
    (value.active_schedules === undefined || (Array.isArray(value.active_schedules) && value.active_schedules.every(schedule))) &&
    (value.active_shells_count === undefined || integer(value.active_shells_count, 0)) &&
    (value.shells === undefined || (Array.isArray(value.shells) && value.shells.every(shell))) &&
    (value.active_workers_count === undefined || integer(value.active_workers_count, 0)) &&
    (value.subagents === undefined || (Array.isArray(value.subagents) && value.subagents.every(subagent))) &&
    lineage(value) && (value.chat_view == null || isChatView(value.chat_view)) &&
    record(value.capabilities) && typeof value.capabilities.submit === "boolean" &&
    typeof value.capabilities.stop === "boolean" &&
    (value.capabilities.attachments === undefined || value.capabilities.attachments === true) &&
    (value.capabilities.workspace_files === undefined || value.capabilities.workspace_files === true) &&
    (value.capabilities.activity === undefined || value.capabilities.activity === true) &&
    [value.capabilities.set_chat_visibility, value.capabilities.advance_chat_seen,
      value.capabilities.mark_chat_unread, value.capabilities.clear_chat_unread]
      .every((permission) => permission === undefined || typeof permission === "boolean");
}

function liveAgent(row: LiveRosterRow): LiveChatAgent {
  const { subagents, ...fields } = row;
  const agent = subagents === undefined ? fields : {
    ...fields,
    subagents: subagents.map((worker) => ({
      ...worker,
      source: worker.source ?? "platform",
      active_shells_count: worker.active_shells_count ?? 0,
      active_schedules_count: worker.active_schedules_count ?? 0,
      active_workers_count: worker.active_workers_count ?? 0,
    })),
  };
  const rawModel = row.host_model;
  if (!record(rawModel)) return agent;
  const { model, reasoning_effort: effort } = rawModel;
  if (typeof model !== "string" || !displayText(model) ||
      (effort !== null && (typeof effort !== "string" || !displayText(effort)))) return agent;
  return { ...agent, llm_model: model, reasoning_effort: effort ?? undefined };
}

export function readLiveRosterResult(value: unknown): {
  agents: LiveChatAgent[];
  incompleteNodes: ReadonlySet<string>;
} {
  if (!record(value) || !Array.isArray(value.agents) || !value.agents.every(agent) ||
      new Set(value.agents.map(({ agent }) => agent)).size !== value.agents.length) {
    throw new Error("Invalid live Chat roster.");
  }
  const nodes: unknown = value.incomplete_nodes;
  if ("incomplete_nodes" in value && (!Array.isArray(nodes) ||
      !nodes.every((node: unknown) => typeof node === "string" && node.trim().length > 0))) {
    throw new Error("Invalid live Chat roster nodes.");
  }
  return { agents: value.agents.map(liveAgent), incompleteNodes: new Set<string>(Array.isArray(nodes) ? nodes : []) };
}

function readPriorMessages(value: readonly unknown[], cursor: number | null): readonly PriorChatMessage[] {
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
  return record(value) && integer(value.inbox_id, 0) ? `inbox row ${value.inbox_id}` : "a row without an inbox id";
}

/** The CLI turns following `row` (0: before every row) as entries, newest first like the page. */
function cliEntries(turns: readonly unknown[] | null | undefined, row: number, report: Report): LiveTurn[] {
  const entries: LiveTurn[] = [];
  for (const turn of turns ?? []) {
    if (!validateLiveCliTurn(turn)) {
      report(`malformed CLI turn after inbox row ${row}: ${problem(validateLiveCliTurn)}`);
      continue;
    }
    const { result: _result, publication_id: _id, ...fields } = turn;
    entries.push({ ...fields, entry_kind: "cli_turn", inbox_id: row, inbox_id_decimal: String(row), status: "completed", input: "", input_source: "other", input_origin: "cli" });
  }
  return entries.reverse();
}

// meiva:note
// A page is checked as an envelope and then row by row, each against the validator generated from
// the host's own model (`base/agents/history/live_timeline.py`). A row that fails, or one out of
// order, is reported and left out, so one bad row never blanks the conversation. Rows are keyed and
// ordered by inbox id, newest first; the cursor is the inbox id of the page's last row. A CLI turn
// has no inbox row: it rides on the row it follows (`cli_turns`) or, before every row, on the page
// that reaches the start (`leading_cli_turns`), and is laid out as a display-only entry.
export function readLiveTimeline(value: unknown, before: number | null, report: Report): LiveTimelinePage {
  if (!validateLiveTimelinePage(value)) {
    throw new Error(`Invalid live Chat timeline: ${problem(validateLiveTimelinePage)}.`);
  }
  const entries: LiveTurn[] = [];
  let last = before;
  let accepted: number | null = null;
  for (const row of value.entries) {
    if (!validateLiveTimelineEntry(row)) {
      report(`malformed ${rowLabel(row)}: ${problem(validateLiveTimelineEntry)}`);
      continue;
    }
    if (row.inbox_id_decimal !== String(row.inbox_id)) {
      report(`${rowLabel(row)} lost precision`);
      continue;
    }
    if (last !== null && row.inbox_id >= last) {
      report(`${rowLabel(row)} out of order`);
      continue;
    }
    last = accepted = row.inbox_id;
    const { cli_turns: following, ...fields } = row;
    entries.push(...cliEntries(following, row.inbox_id, report), fields);
  }
  const cursor = value.next_before_id;
  if (cursor !== null && (value.entries.length === 0 ||
      (before !== null && cursor >= before) || (accepted !== null && cursor > accepted))) {
    throw new Error("Invalid live Chat timeline cursor.");
  }
  if (value.leading_cli_turns != null) {
    if (cursor === null) entries.push(...cliEntries(value.leading_cli_turns, 0, report));
    else report("leading CLI turns on a page that does not reach the start");
  }
  const earlier = readPriorCursor(value.next_before_prior_id);
  const prior = value.prior_messages == null ? undefined : readPriorMessages(value.prior_messages, cursor);
  if ((earlier !== undefined && cursor !== null) || (earlier != null && !prior?.length)) {
    throw new Error("Invalid earlier Chat cursor.");
  }
  return {
    entries,
    ...(value.server_now == null ? {} : { server_now: value.server_now }),
    next_before_id: cursor,
    ...(prior === undefined ? {} : { prior_messages: prior }),
    ...(earlier === undefined ? {} : { next_before_prior_id: earlier }),
  };
}

export function readEarlierChatTimeline(
  value: unknown, before: string, report: (problem: string) => void,
): LiveTimelinePage {
  const page = readLiveTimeline(value, null, report);
  if (page.entries.length !== 0 || page.next_before_id !== null ||
      page.prior_messages === undefined || page.next_before_prior_id === undefined ||
      page.next_before_prior_id === before) {
    throw new Error("Invalid earlier Chat page.");
  }
  return page;
}

export function checkLiveSubmission(value: unknown, agent: LiveChatAgent, operationKey: string) {
  if (!record(value) || value.agent !== agent.agent || value.operation_key !== operationKey ||
      !integer(value.generation, 0) || value.generation > agent.generation ||
      !integer(value.inbox_id, 1) || typeof value.inserted !== "boolean" ||
      (value.inserted && value.generation !== agent.generation)) {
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
      value.generation !== agent.generation || !status(value.status) || value.status === "received" ||
      typeof value.cancel_requested !== "boolean") {
    throw new Error("Invalid live Chat cancellation receipt.");
  }
  return { status: value.status, cancel_requested: value.cancel_requested };
}
