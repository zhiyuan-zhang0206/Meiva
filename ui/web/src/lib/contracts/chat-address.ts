export type AgentUuid = `${string}-${string}-${string}-${string}-${string}`;
export type ConversationAddress = number | AgentUuid;

export interface LiveConversationLink {
  readonly agent: AgentUuid;
  readonly alias?: string | null;
  readonly label?: string | null;
}

export function liveConversationAddress({ agent, alias }: LiveConversationLink): ConversationAddress {
  const numeric = Number(alias);
  return Number.isSafeInteger(numeric) && numeric > 0 && String(numeric) === alias ? numeric : agent;
}

export function legacyConversationId(address: ConversationAddress | null): number | null {
  return typeof address === "number" ? address : null;
}

export function isAgentUuid(value: unknown): value is AgentUuid {
  return typeof value === "string" && value.length === 36 &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
}
