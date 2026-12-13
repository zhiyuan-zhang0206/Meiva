import { isAgentUuid, type AgentUuid } from "./chat-address";
import type { components } from "./types-generated";

// meiva:note
// A reader-selected snapshot with durable provenance and a display locator.
export type Quote = components["schemas"]["Quote"];

export interface OwnerQuoteInput {
  readonly source_item_id: string;
  readonly text: string;
  readonly role: "user" | "assistant";
}

export type OwnerQuote = Omit<Quote, "source_agent_id"> & {
  source_agent_id: AgentUuid;
  source_role: OwnerQuoteInput["role"];
};
export type ChatQuote = Quote | OwnerQuote;

export function isOwnerQuote(value: ChatQuote): value is OwnerQuote {
  return typeof value.source_agent_id === "string";
}

export function isQuote(value: unknown): value is Quote {
  return isChatQuote(value) && !isOwnerQuote(value);
}

export function isChatQuote(value: unknown): value is ChatQuote {
  if (typeof value !== "object" || value === null) return false;
  return "source_agent_id" in value &&
    (typeof value.source_agent_id === "number" || (isAgentUuid(value.source_agent_id) &&
      "source_role" in value && (value.source_role === "user" || value.source_role === "assistant"))) &&
    "source_item_id" in value && typeof value.source_item_id === "string" &&
    "author" in value && typeof value.author === "string" &&
    (!("created_at" in value) || value.created_at === null || typeof value.created_at === "string") &&
    "text" in value && typeof value.text === "string" && value.text.trim().length > 0 &&
    Array.from(value.text).length <= 4000 &&
    (!("source_message_id" in value) || value.source_message_id === null || typeof value.source_message_id === "string") &&
    (!("source_inbound_id" in value) || value.source_inbound_id === null || typeof value.source_inbound_id === "number") &&
    (!("source_block_idx" in value) || value.source_block_idx === null || typeof value.source_block_idx === "number");
}


export function quoteRequest(quote?: Quote): { quote?: Quote; quote_v2?: components["schemas"]["QuoteV2"] } {
  if (!quote) return {};
  return quote.source_seq
    ? { quote_v2: { source_key: quote.source_item_id, seq: quote.source_seq, selection: quote.text } }
    : { quote };
}
