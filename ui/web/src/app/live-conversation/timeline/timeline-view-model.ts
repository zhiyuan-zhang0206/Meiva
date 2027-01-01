import { classifyAssistantReply } from "@/components/timeline/model/visibility";
import type {
  AgentUuid,
  BackendTimelineItem,
  HostQuote,
  TimelineItemV4Wire,
} from "@/lib/contracts/types";

import type { LocalTimelineItem } from "./timeline";

function hostQuote(item: TimelineItemV4Wire, agent: AgentUuid): HostQuote | undefined {
  const q = item.meta?.quote;
  if (!q) return undefined;
  if ("kind" in q) {
    return {
      kind: "file",
      source_agent_id: agent,
      path: q.path,
      text: q.text,
      ...(q.line_range ? { line_range: q.line_range } : {}),
      ...(q.source_item_id ? { source_item_id: q.source_item_id } : {}),
      ...(q.via?.length ? { via: [...q.via] } : {}),
    };
  }
  return {
    source_agent_id: agent,
    ...(q.source_item_id ? { source_item_id: q.source_item_id } : {}),
    source_role: q.role,
    author: q.role === "user" ? "User" : "Agent",
    text: q.text,
    created_at: null,
  };
}

export function isTimelinePreview(item: Pick<TimelineItemV4Wire, "item_id">): boolean {
  return item.item_id.startsWith("preview:");
}

/** Give a durable input its preview position without changing its identity or cursor. */
export function itemsInContextOrder(ordered: readonly LocalTimelineItem[]): LocalTimelineItem[] {
  const placements = new Map<number, LocalTimelineItem>();
  const inbox = new Map<number, LocalTimelineItem>();
  for (const local of ordered) {
    if (local.item.inbox_id == null) continue;
    (isTimelinePreview(local.item) ? placements : inbox).set(local.item.inbox_id, local);
  }
  const history: LocalTimelineItem[] = [];
  const turns = new Map<string | null | undefined, LocalTimelineItem[]>();
  for (const local of ordered) {
    if (!isTimelinePreview(local.item)) {
      if (local.item.inbox_id == null || !placements.has(local.item.inbox_id)) history.push(local);
      continue;
    }
    const turn = turns.get(local.item.turn_id) ?? [];
    turns.set(local.item.turn_id, turn);
    if (local.item.inbox_id == null) {
      turn.push(local);
      continue;
    }
    const input = inbox.get(local.item.inbox_id);
    if (input && placements.get(local.item.inbox_id) === local) {
      turn.push({
        ...input,
        item: { ...input.item, status: "completed", turn_id: local.item.turn_id },
      });
    }
  }
  return history.concat(...turns.values());
}

export function toBackendTimelineItem(
  local: LocalTimelineItem,
  agent: AgentUuid,
): BackendTimelineItem {
  const { item } = local;
  const meta = item.meta ?? {};
  const streaming = item.status === "streaming";
  const pending = item.status === "pending";
  return {
    item_id: item.item_id,
    reading_locator: item.item_id,
    seq: item.seq,
    rev: item.rev,
    turn_id: item.turn_id ?? null,
    parent_item_id: item.parent_item_id ?? null,
    kind: item.kind,
    status: item.status,
    note_type: item.note_type ?? null,
    note_harness: item.note_harness ?? null,
    body_state: item.body_state,
    source: item.source ?? null,
    payload: item.payload,
    created_at: item.created_at ?? null,
    started_at: item.started_at ?? null,
    ended_at: item.ended_at ?? null,
    show_timestamp: item.show_timestamp,
    inbound_id: item.inbox_id ?? null,
    reply_mode: meta.reply_mode ?? null,
    non_human_wake: meta.non_human_wake ?? null,
    explicit_visibility: meta.explicit_visibility ?? null,
    browser_send_id: meta.browser_send_id ?? null,
    quote: hostQuote(item, agent) ?? null,
    images: meta.images ? [...meta.images] : null,
    image_dimensions: meta.image_dimensions ? [...meta.image_dimensions] : null,
    markdown_image_dimensions: meta.markdown_image_dimensions ? { ...meta.markdown_image_dimensions } : null,
    image_captions: meta.image_captions ? [...meta.image_captions] : null,
    files: meta.files ? [...meta.files] : meta.attachments?.map(({ id, ...file }) => ({
      ...file,
      url: `host-attachment:${agent}:${id}`,
    })) ?? null,
    sdk_calls: meta.sdk_calls ? [...meta.sdk_calls] : null,
    reasoning_tokens: meta.reasoning_tokens ?? null,
    input_sender_alias: meta.input_sender_alias ?? null,
    tool_name: meta.tool_name ?? null,
    tool_use_id: meta.tool_use_id ?? null,
    tool_is_error: meta.tool_is_error ?? null,
    failure_reason: meta.failure_reason ?? null,
    failure_detail: meta.failure_detail ?? null,
    activity_pending: streaming || pending ? true : null,
    partial: streaming ? true : undefined,
    interrupted: item.status === "interrupted" ? true : undefined,
    runtimeSeq: item.seq,
    runtimeQuoteMode: quoteMode(item),
  };
}

function quoteMode(item: TimelineItemV4Wire) {
  if (item.body_state === "unavailable") return "unavailable";
  if (item.status === "streaming" || isTimelinePreview(item)) {
    return isVisibleAssistant(item) ? "snapshot" : "unavailable";
  }
  return "anchored";
}

function isVisibleAssistant(item: TimelineItemV4Wire): boolean {
  if (item.kind !== "assistant_message") return false;
  return classifyAssistantReply({
    kind: item.kind,
    payload: item.payload,
    source: item.source,
    reply_mode: item.meta?.reply_mode ?? null,
    non_human_wake: item.meta?.non_human_wake ?? null,
    explicit_visibility: item.meta?.explicit_visibility ?? null,
  }).userFacing;
}

export function latestSuggestions(items: readonly LocalTimelineItem[]): string[] {
  for (let i = items.length - 1; i >= 0; i -= 1) {
    const item = items[i].item;
    if (!isTimelinePreview(item) && isVisibleAssistant(item)) {
      return item.meta?.suggestions ? [...item.meta.suggestions] : [];
    }
  }
  return [];
}

/** The newest loaded timeline position, of any kind: reading the tail sees everything up to it. */
export function tailSeq(items: readonly LocalTimelineItem[]): string | null {
  return items.findLast(({ item }) => !isTimelinePreview(item))?.item.seq ?? null;
}

/** Whether a message waits for a turn that has yet to take it. */
export function hasWaitingInput(items: readonly LocalTimelineItem[]): boolean {
  return items.some(({ item }) => item.status === "pending");
}
