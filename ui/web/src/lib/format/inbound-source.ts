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

interface AgentSenderDisplay {
  readonly label?: string | null;
  readonly alias?: string | null;
}

/** Keep the sender identity in the source and carry optional display metadata as query parameters. */
export function agentSource(source: string | null, label?: string, alias?: string): string | null {
  if (!source?.startsWith(AGENT_PREFIX) || (!label && !alias)) return source;
  const params = new URLSearchParams();
  if (label) params.set("label", label);
  if (alias) params.set("alias", alias);
  return `${source}?${params}`;
}

export function inboundAgentSender(source: string, roster?: ReadonlyMap<string, AgentSenderDisplay>) {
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
