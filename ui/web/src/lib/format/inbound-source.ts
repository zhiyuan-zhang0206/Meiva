// An inbound message's `source` tags who sent it (the envelope model in
// base/agents/messages/envelope.py). `external_agent:<subject>[:<instance>]` is an
// agent outside Meiva that declared itself, distinct from the user.

export const AGENT_PREFIX = "agent:";
export const EXTERNAL_AGENT_PREFIX = "external_agent:";

/** The declared sender of an `external_agent:<subject>[:<instance>]` source, as "subject" or "subject / instance". */
export function externalAgentName(source: string): string {
  const parts = source.slice(EXTERNAL_AGENT_PREFIX.length).split(":");
  return parts.length > 1 ? `${parts[0]} / ${parts[1]}` : parts[0];
}

export interface AgentSenderDisplay {
  readonly label?: string | null;
  readonly alias?: string | null;
}

export function inboundAgentSender(source: string, roster?: SenderRoster) {
  const [id, metadata] = source.slice(AGENT_PREFIX.length).split("?", 2);
  const params = new URLSearchParams(metadata);
  const known = roster?.get(id);
  const rosterLabel = known?.label?.trim();
  const label = rosterLabel === "" ? undefined : rosterLabel;

  return {
    id,
    label: label ?? params.get("label"),
    alias: known?.alias ?? params.get("alias"),
  };
}

export type SenderRoster = ReadonlyMap<string, AgentSenderDisplay>;

/**
 * How an Agent sender is named: its number never changes and is stored with the message, its name
 * can change and comes from the roster. The id is left only when neither is known.
 */
export function agentSenderName(source: string, roster?: SenderRoster, storedAlias?: string | null): string {
  const sender = inboundAgentSender(source, roster);
  const alias = storedAlias ?? sender.alias;
  if (sender.label && alias) return `${sender.label} (#${alias})`;
  if (alias) return `#${alias}`;
  return sender.label ?? `Agent ${sender.id}`;
}
