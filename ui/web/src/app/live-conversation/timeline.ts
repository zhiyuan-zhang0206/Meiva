import type { BackendTimelineItem } from "@/lib/contracts/types";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";

export function liveTimelineItems(entries: readonly LiveTurn[], unavailable: string, agent: string): BackendTimelineItem[] {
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
