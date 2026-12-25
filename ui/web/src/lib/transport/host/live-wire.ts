import {
  validateAttachedSendReceipt, validateCancelTurnReceipt, validateCompactQueuedReceipt,
  validateLiveRosterAgent, validateSendReceipt, validateTimelineItemV4, validateTimelinePageV4,
  validateWorkspaceDocumentResponse, validateAttachmentInfo, type Validator,
} from "./wire-validators-generated.cjs";

import { isAgentUuid } from "@/lib/contracts/types";
import type {
  AgentUuid, LiveConversationLink, LiveRosterAgentWire, LiveWorkspaceDocument,
  TimelineItemV4Wire, TimelinePageV4Wire,
} from "@/lib/contracts/types";

import { positiveInt64, record } from "./wire-values";

export interface LiveChatAgent extends LiveConversationLink {
  readonly node: string;
  readonly harness: string;
  readonly alias: string | null;
  readonly capabilities: LiveRosterAgentWire["capabilities"];
}

export type TimelineItemV4 = TimelineItemV4Wire;
export type TimelinePageV4 = TimelinePageV4Wire;

export function readLiveWorkspaceDocument(value: unknown): LiveWorkspaceDocument {
  if (!validateWorkspaceDocumentResponse(value)) throw new Error("Invalid live workspace document.");
  return { content: value.content, modified_at: value.modified_at };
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
  const { alias, parent, active_schedules, shells, descendants, chat_view } = row;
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
    (descendants?.every((item) => item.source === "harness"
      ? item.agent == null && item.external_id != null && item.alias == null && !item.display_to_user
      : item.agent != null && item.external_id == null && (item.alias === null || positiveInt64(item.alias))) ?? true);
}

function liveAgent(row: LiveRosterAgentWire): LiveChatAgent {
  return {
    ...row,
    kind: row.kind ?? undefined,
    status: row.status ?? undefined,
    working: row.working ?? undefined,
    active: row.active ?? undefined,
    liveness: row.liveness ?? undefined,
    parent: row.parent ?? undefined,
    nested_under: isAgentUuid(row.nested_under) ? row.nested_under : undefined,
    fork_source_agent: isAgentUuid(row.fork_source_agent) ? row.fork_source_agent : undefined,
    spawned_at: row.spawned_at ?? undefined,
    context_usage: row.context_usage ?? undefined,
    llm_model: row.host_model?.model ?? row.llm_model ?? undefined,
    reasoning_effort: row.host_model ? row.host_model.reasoning_effort ?? undefined : row.reasoning_effort ?? undefined,
    active_schedules: row.active_schedules ?? undefined,
    shells: row.shells ?? undefined,
    active_descendants_count: row.active_descendants_count ?? undefined,
    descendants: row.descendants?.map((worker) => ({
      ...worker,
      source: worker.source ?? "platform",
      active_shells_count: worker.active_shells_count ?? 0,
      active_schedules_count: worker.active_schedules_count ?? 0,
    })),
    last_seen_at: row.last_seen_at ?? undefined,
    label: row.label ?? undefined,
  };
}

/** The Host that applied a write and how far it had written: the list shows it from there on. */
export interface AppliedAt {
  readonly node: string;
  readonly seq: number;
}

/** What one Host said last: how far it had written, and the release it runs. */
export interface ListedHost {
  readonly seq: number;
  readonly release: string | null;
}

/** A frame of the held Agent list: all of it (`reset`), then what differs. */
export interface ListFrame {
  readonly reset: boolean;
  readonly agents: readonly LiveChatAgent[];
  readonly removed: readonly string[];
  readonly unavailableHosts: readonly string[];
  /** Hosts that were asked and have not answered yet. */
  readonly pendingHosts: readonly string[];
  readonly hosts: Readonly<Record<string, ListedHost>>;
}

export type ListEvent =
  | ({ readonly type: "roster" } & ListFrame)
  | { readonly type: "changed"; readonly kind: "notifications" | "schedules" | "balances" }
  | { readonly type: "ping" };

export interface AgentList {
  readonly agents: readonly LiveChatAgent[];
  readonly unavailableHosts: readonly string[];
  readonly pendingHosts: readonly string[];
  readonly hosts: Readonly<Record<string, ListedHost>>;
  /** Rows kept from before a reconnect, of Hosts that have not answered this stream yet. */
  readonly carried: ReadonlySet<AgentUuid>;
}

function names(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((name) => typeof name === "string");
}

function listedHosts(value: unknown): Record<string, ListedHost> {
  if (!record(value)) throw new Error("Invalid Agent list frame.");
  return Object.fromEntries(Object.entries(value).map(([node, host]) => {
    if (!record(host) || !Number.isSafeInteger(host.seq) ||
        (host.release !== null && typeof host.release !== "string")) {
      throw new Error("Invalid Agent list frame.");
    }
    return [node, { seq: Number(host.seq), release: host.release }];
  }));
}

function listedAgent(row: unknown): LiveChatAgent {
  if (!validateLiveRosterAgent(row) || !validRosterIdentity(row)) throw new Error("Invalid live Chat agent.");
  return liveAgent(row);
}

export function readListEvent(value: unknown): ListEvent {
  if (!record(value)) throw new Error("Invalid Agent list frame.");
  if (value.type === "ping") return { type: "ping" };
  if (value.type === "changed" &&
      (value.kind === "notifications" || value.kind === "schedules" || value.kind === "balances")) {
    return { type: "changed", kind: value.kind };
  }
  const { type, reset, agents, removed, unavailable_hosts: unavailable, pending_hosts: pending, hosts } = value;
  if (type !== "roster" || typeof reset !== "boolean" || !Array.isArray(agents) ||
      !names(removed) || !names(unavailable) || !names(pending)) {
    throw new Error("Invalid Agent list frame.");
  }
  return {
    type, reset, agents: agents.map(listedAgent), removed,
    unavailableHosts: unavailable, pendingHosts: pending, hosts: listedHosts(hosts),
  };
}

// meiva:note
// A reconnected stream starts over while its own Host may still be asking the others: the rows of
// a Host that has not answered yet stand until it does. A Host that does not answer is named
// unavailable instead, and its rows go.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
export function applyListFrame(previous: AgentList | null, frame: ListFrame): AgentList {
  const pending = new Set(frame.pendingHosts);
  const rows = new Map(frame.reset ? [] : previous?.agents.map((row) => [row.agent, row]));
  const carried = new Set(frame.reset ? [] : previous?.carried);
  for (const agent of frame.removed) {
    if (isAgentUuid(agent)) rows.delete(agent);
  }
  for (const row of frame.agents) {
    rows.set(row.agent, row);
    carried.delete(row.agent);
  }
  if (frame.reset) {
    for (const row of previous?.agents ?? []) {
      if (pending.has(row.node) && !rows.has(row.agent)) {
        rows.set(row.agent, row);
        carried.add(row.agent);
      }
    }
  }
  for (const agent of carried) {
    const node = rows.get(agent)?.node;
    if (node !== undefined && pending.has(node)) continue;
    rows.delete(agent);
    carried.delete(agent);
  }
  const agents = [...rows.values()].sort((left, right) => (left.agent < right.agent ? -1 : 1));
  if (!acyclicLineage(agents)) throw new Error("Invalid live Chat roster.");
  return {
    agents, carried, unavailableHosts: frame.unavailableHosts,
    pendingHosts: frame.pendingHosts, hosts: frame.hosts,
  };
}

function problem(validate: Validator<unknown>): string {
  const first = validate.errors?.at(0);
  return first === undefined ? "invalid" : `${first.instancePath || "/"} ${first.message ?? "invalid"}`;
}

export function readTimelinePageV4(value: unknown): TimelinePageV4 {
  if (!validateTimelinePageV4(value)) {
    throw new Error(`Invalid Timeline v4 page: ${problem(validateTimelinePageV4)}.`);
  }
  const nonNegInt64 = (v: string) => v === "0" || positiveInt64(v);
  if (
    !nonNegInt64(value.head_seq) ||
    !nonNegInt64(value.head_rev) ||
    (value.next_before_seq != null && !positiveInt64(value.next_before_seq)) ||
    (value.next_after_seq != null && !nonNegInt64(value.next_after_seq)) ||
    (value.next_before_seq != null && value.next_after_seq != null)
  ) {
    throw new Error("Invalid Timeline v4 page: invalid cursor bounds.");
  }
  const items: TimelineItemV4[] = [];
  for (const raw of value.items) {
    if (!validateTimelineItemV4(raw)) {
      throw new Error(`Invalid Timeline v4 item: ${problem(validateTimelineItemV4)}.`);
    }
    items.push(raw);
  }
  if (new Set(items.map(({ item_id }) => item_id)).size !== items.length) {
    throw new Error("Invalid Timeline v4 page: duplicate item_id.");
  }
  return { ...value, items };
}

export function checkLiveSubmission(value: unknown, agent: LiveChatAgent, operationKey: string) {
  if (!record(value)) throw new Error("Invalid live Chat delivery receipt.");
  if (validateCompactQueuedReceipt(value)) {
    if (value.agent !== agent.agent || value.operation_key !== operationKey) {
      throw new Error("Invalid live Chat compaction receipt.");
    }
    return { kind: value.kind };
  }
  if ("attachment_payload" in value) {
    if (!validateAttachedSendReceipt(value) || value.agent !== agent.agent ||
        value.operation_key !== operationKey) {
      throw new Error("Invalid live Chat delivery receipt.");
    }
    let payload: unknown;
    try {
      payload = JSON.parse(value.attachment_payload);
    } catch {
      throw new Error("Invalid live Chat attachment receipt.");
    }
    if (!record(payload) || !Array.isArray(payload.attachments) ||
        !payload.attachments.every(validateAttachmentInfo)) {
      throw new Error("Invalid live Chat attachment receipt.");
    }
    return { inboxId: value.inbox_id, inserted: value.inserted, attachments: payload.attachments };
  }
  if (!validateSendReceipt(value) || value.agent !== agent.agent ||
      value.operation_key !== operationKey) {
    throw new Error("Invalid live Chat delivery receipt.");
  }
  return { inboxId: value.inbox_id, inserted: value.inserted, attachments: undefined };
}

export function readLiveCancellation(value: unknown, agent: LiveChatAgent, turnId: string) {
  if (!validateCancelTurnReceipt(value) || value.agent !== agent.agent || value.turn_id !== turnId) {
    throw new Error("Invalid live Chat cancellation receipt.");
  }
  return { cancel_requested: value.cancel_requested };
}
