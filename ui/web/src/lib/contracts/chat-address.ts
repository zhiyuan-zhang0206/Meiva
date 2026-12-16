import type { components } from "./types-generated";

type Schemas = components["schemas"];
type DistributiveOmit<T, K extends PropertyKey> = T extends unknown ? Omit<T, K> : never;

export type AgentUuid = `${string}-${string}-${string}-${string}-${string}`;
export type ConversationAddress = number | AgentUuid;
export type AgentKind = NonNullable<Schemas["LiveOperatorAgent"]["kind"]>;
export type LiveAgentStatus = "online" | NonNullable<Schemas["LiveOperatorAgent"]["status"]>;

export type LiveChatViewState = Schemas["ChatViewState"];
export type LiveChatViewChange = DistributiveOmit<Schemas["ChatViewWrite"], "operation_key">;

export interface LiveChatCapabilities {
  readonly set_chat_visibility?: boolean;
  readonly advance_chat_seen?: boolean;
  readonly mark_chat_unread?: boolean;
  readonly clear_chat_unread?: boolean;
}

export interface LiveConversationLink extends Partial<LiveInspectorMetadata> {
  readonly agent: AgentUuid;
  readonly alias?: string | null;
  readonly label?: string | null;
  readonly kind?: AgentKind;
  readonly status?: LiveAgentStatus;
  readonly client_name?: string | null;
  readonly last_seen_at?: string | null;
  readonly parent_alias?: string;
  readonly chat_view?: LiveChatViewState | null;
  readonly capabilities?: LiveChatCapabilities;
  readonly ancestors?: readonly { readonly alias: string; readonly label?: string }[];
}

export function isExternalAgent(agent: Pick<LiveConversationLink, "kind" | "harness">): boolean {
  if (agent.kind === "external") return true;
  if (agent.kind === "cluster") return false;
  return agent.harness === "external_mcp" || agent.harness === "claude_duet";
}

export type LiveWorkspaceDocumentKind = "to-user" | "ongoing";

export interface LiveWorkspaceDocument {
  readonly content: string | null;
  readonly modified_at: string | null;
}

export interface LiveInspectorMetadata {
  readonly node: string;
  readonly harness: string;
  readonly llm_model?: string;
  readonly reasoning_effort?: string;
  readonly spawned_at?: string;
  readonly active_schedules?: readonly LiveSchedule[];
  readonly active_workers_count?: number;
  readonly subagents?: readonly LiveSubagent[];
  readonly active_shells_count?: number;
  readonly shells?: readonly LiveShell[];
}

export type LiveSubagent = Schemas["LiveSubagent"];
export type LiveShell = Schemas["LiveShell"];
export type LiveSchedule = Schemas["ActiveSchedule"];

export function liveConversationLabel({
  agent,
  alias,
  label,
}: {
  readonly agent: string;
  readonly alias?: string | null;
  readonly label?: string | null;
}): string {
  if (alias == null) return label ?? agent;
  return label ? `#${alias} · ${label}` : `#${alias}`;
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
