import type { AgentUuid, BackendTimelineItem, OwnerQuote, PendingChatMessage } from "@/lib/contracts/types";
import { agentSource } from "@/lib/format/inbound-source";
import type { LiveChatAgent, LiveTimelinePage, LiveTurn, PriorChatMessage } from "@/lib/transport/frozen-chat/live-wire";

function earlierMessages(terminal: LiveTimelinePage | undefined, pages: readonly LiveTimelinePage[]) {
  const seen = new Set<string>();
  const result: PriorChatMessage[] = [];
  for (const page of [terminal, ...pages]) {
    for (const message of (page?.prior_messages ?? []).toReversed()) {
      if (seen.has(message.id)) continue;
      seen.add(message.id);
      result.push(message);
    }
  }
  return result.reverse();
}

export function currentTimelineItems(
  pages: readonly LiveTimelinePage[] | undefined,
  entries: readonly LiveTurn[],
  unavailable: string,
  agent: AgentUuid,
  olderPages: readonly LiveTimelinePage[] = [],
): BackendTimelineItem[] {
  const prior: BackendTimelineItem[] = earlierMessages(pages?.at(-1), olderPages).map((message) => {
    const id = `owner-prior:${agent}:${message.id}`;
    const input = message.role === "user";
    return {
      item_id: id,
      reading_locator: id,
      kind: input ? "inbound_chat" : "agent_chat",
      source: input ? "user" : null,
      payload: message.content,
      created_at: message.created_at,
      show_timestamp: true,
      inbound_id: null,
      runtimeQuoteEligible: true,
      ...(input ? {} : { user_facing: true }),
    };
  });
  return [...prior, ...liveTimelineItems(entries, unavailable, agent)];
}

function pendingOperatorInput(entry: LiveTurn) {
  return entry.status === "received" && entry.input_source === "operator";
}

function ownerQuote(entry: LiveTurn, agent: AgentUuid): OwnerQuote | undefined {
  if (!entry.quote) return undefined;
  return {
    source_agent_id: agent, source_item_id: entry.quote.source_item_id,
    source_role: entry.quote.role, author: entry.quote.role === "user" ? "User" : "Agent",
    text: entry.quote.text, created_at: null,
  };
}

export function ownerFiles(entry: Pick<LiveTurn, "attachments" | "generation">, agent: AgentUuid) {
  return entry.attachments?.map(({ id, ...file }) => ({
    ...file, url: `owner-attachment:${agent}:${entry.generation}:${id}`,
  }));
}

export function livePendingMessages(entries: readonly LiveTurn[], agent: AgentUuid): PendingChatMessage[] {
  return entries.filter(pendingOperatorInput).map((entry) => ({
    id: entry.inbox_id, source: "user", sender: "user", content: entry.input,
    browser_send_id: entry.browser_send_id, images: null, quote: ownerQuote(entry, agent), files: ownerFiles(entry, agent),
  }));
}

function isPublicWork(item: NonNullable<LiveTurn["work_items"]>[number]) {
  return item.kind === "agent_chat" && item.user_facing === true;
}

function liveTimelineItems(entries: readonly LiveTurn[], unavailable: string, agent: AgentUuid): BackendTimelineItem[] {
  return entries.filter((entry) => !pendingOperatorInput(entry)).flatMap((entry) => {
    const origin = `owner-live:${agent}:${entry.generation}:${entry.inbox_id}`;
    const identityFor = (part: number) => ({ item_id: `${origin}:${part}`, reading_locator: `${origin}:${part}` });
    const base = { show_timestamp: false, created_at: null, runtimeQuoteEligible: false };
    const ownerWorkTurn = {
      id: origin, active: entry.status === "running" && entry.reply === null,
      startedAt: entry.started_at ?? null, endedAt: entry.ended_at ?? null,
    };
    const inputTime = entry.input_created_at ?? null;
    const input: BackendTimelineItem = {
      ...identityFor(0),
      kind: "inbound_chat",
      payload: entry.input,
      created_at: inputTime,
      show_timestamp: inputTime !== null,
      source: entry.input_source === "operator" ? "user"
        : agentSource(entry.input_origin ?? null, entry.input_sender_label, entry.input_sender_alias),
      ownerWorkTurn,
      inbound_id: entry.inbox_id,
      browser_send_id: entry.browser_send_id,
      runtimeQuoteEligible: entry.input_source === "operator",
      ...(entry.input_source === "operator" && entry.status === "failed" && entry.failure_reason === "not_submitted"
        ? { ownerSendNotSubmitted: true } : {}),
      quote: ownerQuote(entry, agent),
      files: ownerFiles(entry, agent),
    };
    const settled = entry.status === "completed" && entry.reply !== null;
    const work = (entry.work_items ?? []).filter((item) => !settled || !isPublicWork(item)).map((item): BackendTimelineItem => ({
      ...base,
      ...item,
      item_id: `${origin}:work:${item.item_id}`,
      source: item.source ?? null,
      created_at: item.created_at ?? null,
      show_timestamp: item.created_at !== undefined,
      inbound_id: null,
      ownerWorkTurn: isPublicWork(item) ? undefined : ownerWorkTurn,
      partial: ownerWorkTurn.active && item.activity_pending === true,
    }));
    if (entry.reply !== null) {
      const replyTime = entry.reply_created_at ?? null;
      return [input, ...work, {
        ...identityFor(1), kind: "agent_chat", payload: entry.reply,
        created_at: replyTime, show_timestamp: replyTime !== null,
        source: null, inbound_id: null, user_facing: true, runtimeQuoteEligible: true,
      }];
    }
    return entry.reply_unavailable ? [input, ...work, {
      ...base, ...identityFor(1), kind: "system_marker", payload: `status:${unavailable}`,
      source: "system", inbound_id: null,
    }] : [input, ...work];
  });
}

export function currentLiveTurn(entries: readonly LiveTurn[], row: LiveChatAgent): LiveTurn | null {
  const running = entries.filter((entry) => entry.status === "running" && entry.generation === row.generation);
  return running.length === 1 ? running[0] : null;
}
