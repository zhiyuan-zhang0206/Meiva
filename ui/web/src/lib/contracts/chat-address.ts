import type { components } from "./types-generated";

type Schemas = components["schemas"];

export type AgentUuid = `${string}-${string}-${string}-${string}-${string}`;
export type ConversationAddress = number | AgentUuid;
export type AgentKind = NonNullable<Schemas["LiveRosterAgent"]["kind"]>;
export type LiveAgentStatus = NonNullable<Schemas["LiveRosterAgent"]["status"]>;
export type AgentLivenessState = Schemas["AgentLivenessState"];

export type LiveChatViewState = Schemas["ChatViewState"];
export type LiveChatViewChange = Schemas["ChatViewWrite"];

export type LiveContextUsage = Schemas["LiveContextUsage"];

export interface LiveConversationLink extends Partial<LiveInspectorMetadata> {
  readonly agent: AgentUuid;
  readonly alias?: string | null;
  readonly label?: string | null;
  readonly kind?: AgentKind;
  readonly status?: LiveAgentStatus;
  readonly working?: boolean;
  readonly active?: boolean;
  readonly liveness?: AgentLivenessState;
  /** When a cloud agent, which no host can observe, last called Meiva as itself. */
  readonly last_seen_at?: string | null;
  readonly last_active_at?: string | null;
  readonly parent?: Omit<Schemas["LiveAgentParent"], "agent"> & { readonly agent: AgentUuid };
  readonly chat_view?: LiveChatViewState | null;
  /** The Host of a move that is committed and not finished. */
  readonly moving_to?: string | null;
  /** The Agent the user nested this one under; `parent` says where it is shown. */
  readonly nested_under?: AgentUuid;
}

export function isExternalAgent(agent: Pick<LiveConversationLink, "kind" | "harness">): boolean {
  if (agent.kind === "external") return true;
  if (agent.kind === "cluster") return false;
  return agent.harness === "external_mcp" || agent.harness === "claude_duet";
}

export type LiveWorkspaceDocumentKind = "to-user";
/** A file the conversation's stream is asked to watch, in the wire's field names. */
export type WatchTarget =
  | { readonly document: LiveWorkspaceDocumentKind }
  | { readonly path: string; readonly source_item_id?: string; readonly via?: readonly string[] };

export interface LiveWorkspaceDocument {
  readonly content: string | null;
  readonly modified_at: string | null;
}

export interface LiveInspectorMetadata {
  readonly node: string;
  readonly harness: string;
  readonly llm_model?: string;
  readonly reasoning_effort?: string;
  readonly context_usage?: LiveContextUsage;
  readonly spawned_at?: string;
  readonly active_schedules?: readonly LiveSchedule[];
  readonly active_descendants_count?: number;
  readonly active_hidden_descendants_count?: number;
  readonly descendants?: readonly LiveDescendant[];
  readonly active_shells_count?: number;
  readonly active_schedules_count?: number;
  readonly shells?: readonly LiveShell[];
}

export type LiveDescendant = Schemas["LiveDescendant"];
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

export function isAgentUuid(value: unknown): value is AgentUuid {
  return typeof value === "string" && value.length === 36 &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
}
