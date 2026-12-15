import type { components } from "./types-generated";

export type AgentUuid = `${string}-${string}-${string}-${string}-${string}`;
export type ConversationAddress = number | AgentUuid;
export type AgentKind = "cluster" | "external";
export type LiveAgentStatus = "online" | "running" | "idling";

export interface LiveChatViewState {
  readonly hidden: boolean;
  readonly unread: boolean;
  readonly seen_id: string;
  readonly manual_unread_revision: string | null;
}

export type LiveChatViewChange =
  | { readonly action: "set_chat_visibility"; readonly hidden: boolean }
  | { readonly action: "advance_chat_seen"; readonly up_to_id: string }
  | { readonly action: "mark_chat_unread" }
  | { readonly action: "clear_chat_unread"; readonly observed_revision: string };

export interface LiveChatCapabilities {
  readonly set_chat_visibility?: boolean;
  readonly advance_chat_seen?: boolean;
  readonly mark_chat_unread?: boolean;
  readonly clear_chat_unread?: boolean;
  readonly mark_displays_read?: boolean;
}

export interface LiveConversationLink extends Partial<LiveInspectorMetadata> {
  readonly agent: AgentUuid;
  readonly alias?: string | null;
  readonly label?: string | null;
  readonly kind?: AgentKind;
  readonly status?: LiveAgentStatus;
  readonly client_name?: string | null;
  readonly last_seen_at?: string | null;
  readonly unread_count?: number;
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
}

export interface LiveSubagent {
  readonly agent: AgentUuid;
  readonly alias: string | null;
  readonly label: string | null;
  readonly status: "running" | "idling";
  readonly harness: components["schemas"]["Harness"];
  readonly node: string;
  readonly model: string | null;
  readonly last_active_at: string | null;
  readonly display_to_user: boolean;
  readonly active_shells_count: number;
  readonly active_schedules_count: number;
  readonly active_workers_count: number;
}

export interface LiveSchedule {
  readonly id: number | null;
  readonly external_id: string | null;
  readonly source: "platform" | "harness";
  readonly name: string;
  readonly status: "scheduled" | "running" | "stopped" | "error";
  readonly trigger_kind: "at" | "cron" | "every";
  readonly cron_expr: string | null;
  readonly interval_seconds: number | null;
  readonly run_at: string | null;
  readonly timezone: string | null;
  readonly next_launch_at: string | null;
}

export function liveConversationLabel({ agent, alias, label }: LiveConversationLink): string {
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
