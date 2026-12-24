import type { ChatQuote, ConversationAddress } from "@/lib/contracts/types";
import { isChatQuote } from "@/lib/transport/host/live";
import type { BrowserStorage } from "@/lib/browser/browser";
import { readSession } from "@/lib/state/agent-session";

export const quoteKey = (id: ConversationAddress) => `composer-quote-${id}`;

export function readQuote(session: BrowserStorage, agentId: ConversationAddress): ChatQuote | null {
  try {
    const value: unknown = JSON.parse(readSession(session, quoteKey(agentId)) ?? "null");
    return isChatQuote(value) && value.source_agent_id === agentId ? value : null;
  } catch { return null; }
}

export const draftKey = (id: ConversationAddress) => `composer-draft-${id}`;
