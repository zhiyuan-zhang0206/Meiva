import type { BackendTimelineItem } from "@/lib/contracts/types";
import type { LiveChatAgent, LiveTimelinePage, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";

export function currentTimelineItems(
  pages: readonly LiveTimelinePage[] | undefined,
  entries: readonly LiveTurn[],
  unavailable: string,
  agent: string,
): BackendTimelineItem[] {
  const prior: BackendTimelineItem[] = (pages?.at(-1)?.prior_messages ?? []).map((message) => {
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
      runtimeQuoteEligible: false,
      ...(input ? {} : { user_facing: true }),
    };
  });
  return [...prior, ...liveTimelineItems(entries, unavailable, agent)];
}

function liveTimelineItems(entries: readonly LiveTurn[], unavailable: string, agent: string): BackendTimelineItem[] {
  return entries.flatMap((entry) => {
    const origin = `owner-live:${agent}:${entry.generation}:${entry.inbox_id}`;
    const identityFor = (part: number) => ({ item_id: `${origin}:${part}`, reading_locator: `${origin}:${part}` });
    const base = { show_timestamp: false, created_at: null, runtimeQuoteEligible: false };
    const input: BackendTimelineItem = {
      ...base,
      ...identityFor(0),
      kind: "inbound_chat",
      payload: entry.input,
      source: entry.input_source === "operator" ? "user" : null,
      inbound_id: entry.inbox_id,
    };
    if (entry.reply !== null) {
      return [input, {
        ...base, ...identityFor(1), kind: "agent_chat", payload: entry.reply,
        source: null, inbound_id: null, user_facing: true,
      }];
    }
    return entry.reply_unavailable ? [input, {
      ...base, ...identityFor(1), kind: "system_marker", payload: `status:${unavailable}`,
      source: "system", inbound_id: null,
    }] : [input];
  });
}

export function currentLiveTurn(entries: readonly LiveTurn[], row: LiveChatAgent): LiveTurn | null {
  const running = entries.filter((entry) => entry.status === "running" && entry.generation === row.generation);
  return running.length === 1 ? running[0] : null;
}
