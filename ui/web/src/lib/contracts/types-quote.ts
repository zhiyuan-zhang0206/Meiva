import type { AgentUuid } from "./chat-address";
import type { components } from "./types-generated";

// meiva:note
// A reader-selected snapshot, optionally linked to a durable source.
export type Quote = components["schemas"]["Quote"];
export type QuoteWire = components["schemas"]["Quote"];
export type HostMessageQuoteWire = components["schemas"]["HostMessageQuote"];
export type HostFileQuoteWire = components["schemas"]["HostFileQuote"];
export type HostQuoteInput = HostMessageQuoteWire | HostFileQuoteWire;

export type HostMessageQuote = Omit<Quote, "source_agent_id" | "source_item_id">
  & Pick<HostMessageQuoteWire, "source_item_id"> & {
  source_agent_id: AgentUuid;
  source_role: HostMessageQuoteWire["role"];
};

export interface HostFileQuote {
  readonly kind: "file";
  readonly source_agent_id: AgentUuid;
  readonly path: string;
  readonly text: string;
  readonly line_range?: string | null;
  readonly source_item_id?: string | null;
  readonly via?: readonly string[] | null;
}

export type HostQuote = HostMessageQuote | HostFileQuote;
export type ChatQuote = Quote | HostQuote;

export function isHostFileQuote(value: ChatQuote): value is HostFileQuote {
  return "kind" in value;
}

export function isHostMessageQuote(value: ChatQuote): value is HostMessageQuote {
  return typeof value.source_agent_id === "string" && !isHostFileQuote(value);
}

export function isHostQuote(value: ChatQuote): value is HostQuote {
  return typeof value.source_agent_id === "string";
}

export function toHostQuoteInput(quote: HostQuote): HostQuoteInput {
  if (isHostFileQuote(quote)) {
    return {
      kind: "file",
      path: quote.path,
      text: quote.text,
      ...(quote.line_range ? { line_range: quote.line_range } : {}),
      ...(quote.source_item_id ? { source_item_id: quote.source_item_id } : {}),
      ...(quote.via && quote.via.length > 0 ? { via: [...quote.via] } : {}),
    };
  }
  return {
    ...(quote.source_item_id ? { source_item_id: quote.source_item_id } : {}),
    text: quote.text,
    role: quote.source_role,
  };
}

export function fileQuoteLineParam(lineRange?: string | null): string | undefined {
  if (!lineRange) return undefined;
  return lineRange.replace(
    /^L([1-9]\d*)(?:-L([1-9]\d*))?$/,
    (_, start: string, end?: string) => (end ? `${start}-${end}` : start),
  );
}
