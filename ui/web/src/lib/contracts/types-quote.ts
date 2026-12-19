import type { AgentUuid } from "./chat-address";
import type { components } from "./types-generated";

// meiva:note
// A reader-selected snapshot with durable provenance and a display locator.
export type Quote = components["schemas"]["Quote"];
export type QuoteWire = components["schemas"]["Quote"];

export interface HostQuoteInput {
  readonly source_item_id: string;
  readonly text: string;
  readonly role: "user" | "assistant";
}

export type HostQuote = Omit<Quote, "source_agent_id"> & {
  source_agent_id: AgentUuid;
  source_role: HostQuoteInput["role"];
};
export type ChatQuote = Quote | HostQuote;

export function isHostQuote(value: ChatQuote): value is HostQuote {
  return typeof value.source_agent_id === "string";
}
