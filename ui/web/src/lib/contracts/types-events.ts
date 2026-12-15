import type { ChatQuote } from "./types-quote";
import type { UserMessage } from "./types-user-delivery";
import type { components } from "./types-generated";

type Schemas = components["schemas"];

interface FrozenChatEvidence {
  readonly legacyId: string;
  readonly createdAt: string;
  readonly seen: boolean | null;
  readonly attachmentUnavailable: boolean;
}

export interface BackendTimelineItem {
  readonly item_id: string;
  readonly payload: string;
  readonly kind: "inbound_chat" | "inbound_compact_summary" | "inbound_compact_request"
    | "attach" | "agent_chat" | "agent_code" | "agent_reasoning" | "code_output"
    | "system_prompt" | "system_marker";
  readonly show_timestamp: boolean;
  readonly reading_locator?: string | null;
  readonly browser_send_id?: string | null;
  readonly publication_key?: string | null;
  readonly quote?: ChatQuote | null;
  readonly activity_pending?: boolean | null;
  readonly source_message_id?: string | null;
  readonly source_inbound_id?: number | null;
  readonly source_block_idx?: number | null;
  readonly compact_id?: string | null;
  readonly reasoning_tokens?: number | null;
  readonly images?: string[] | null;
  readonly image_dimensions?: (Schemas["ImageDimensions"] | null)[] | null;
  readonly files?: Schemas["TimelineUploadFile"][] | null;
  readonly image_captions?: string[] | null;
  readonly sdk_calls?: Schemas["SdkCall"][] | null;
  readonly source: string | null;
  readonly created_at: string | null;
  readonly started_at?: string | null;
  readonly ended_at?: string | null;
  readonly inbound_id: number | null;
  readonly user_facing?: boolean;
  readonly partial?: boolean;
  readonly runtimeSeq?: string;
  readonly runtimePickup?: "pickup" | "steer";
  readonly runtimeDisplayOpenedAt?: number;
  readonly runtimeTurnBoundary?: "turn_opened" | "turn_ended";
  readonly runtimeQuoteEligible?: boolean;
  readonly ownerSendNotSubmitted?: true;
  readonly ownerWorkTurn?: {
    readonly id: string;
    readonly startedAt: string | null;
    readonly endedAt: string | null;
    readonly active: boolean;
  };
  readonly llmWaiting?: boolean;
  readonly interrupted?: boolean;
  readonly execPending?: true;
  readonly rawChatPayload?: string;
  readonly nonHumanWake?: boolean;
  readonly explicitVisibility?: boolean;
  readonly deliveryMode?: UserMessage["mode"];
  readonly userDelivery?: UserMessage;
  readonly frozenChat?: FrozenChatEvidence;
}

export type ConnectionEvent =
  | { type: "open" }
  | { type: "reconnecting" }
  | { type: "closed" }
  | { type: "parse-failed"; raw: string; error: unknown };

export type ConnectionState = Exclude<ConnectionEvent["type"], "parse-failed">;

interface BaseEvent {
  readonly agent_id: number;
}

export interface ChatStartEvent extends BaseEvent {
  readonly role: "chat_start";
  readonly item_id: string;
  readonly non_human_wake?: boolean;
  readonly explicit_visibility?: boolean;
  readonly delivery_mode?: UserMessage["mode"] | null;
  readonly source_message_id?: string | null;
}
export interface ChatDeltaEvent extends BaseEvent {
  readonly role: "chat_delta";
  readonly item_id: string;
  readonly content: string;
  readonly non_human_wake?: boolean;
  readonly explicit_visibility?: boolean;
  readonly delivery_mode?: UserMessage["mode"] | null;
  readonly source_message_id?: string | null;
}
export interface CompactRequestEvent extends BaseEvent {
  readonly role: "compact_request";
  readonly content: string;
}
export interface CompactDoneEvent extends BaseEvent {
  readonly role: "compact_done";
}
export interface CompactStartedEvent extends BaseEvent {
  readonly role: "compact_started";
  readonly compact_id: string;
  readonly started_at: string;
  readonly mode: "request" | "auto";
}
export interface CompactFinishedEvent extends BaseEvent {
  readonly role: "compact_finished";
  readonly compact_id: string;
  readonly status: "success" | "failure" | "replaced";
  readonly finished_at: string;
}
export interface CodeStartEvent extends BaseEvent {
  readonly role: "code_start";
  readonly item_id: string;
}
export interface CodeDeltaEvent extends BaseEvent {
  readonly role: "code_delta";
  readonly item_id: string;
  readonly content: string;
}
export interface ReasoningStartEvent extends BaseEvent {
  readonly role: "reasoning_start";
  readonly item_id: string;
}
export interface ReasoningDeltaEvent extends BaseEvent {
  readonly role: "reasoning_delta";
  readonly item_id: string;
  readonly content: string;
}
export interface ExecStartEvent extends BaseEvent {
  readonly role: "exec_start";

  readonly item_id: string;
  readonly call_item_id?: string | null;
}
export interface ExecOutputChunkEvent extends BaseEvent {
  readonly role: "exec_output_chunk";
  readonly item_id: string;
  readonly content: string;
  readonly keepalive?: boolean;
}
export interface ExecOutputEvent extends BaseEvent {
  readonly role: "exec_output";
  readonly item_id: string;
  readonly content: string;
  readonly call_item_id?: string | null;
}
export interface ErrorEvent extends BaseEvent {
  readonly role: "error";
  readonly content: string;
  readonly error_class?: string | null;
  readonly provider?: string | null;
  readonly status?: number | null;
  readonly reason?: string | null;
  readonly blocked?: boolean;
  readonly recovery?: string | null;
}
export interface CancelledEvent extends BaseEvent {
  readonly role: "cancelled";
}
export interface InboundArrivedEvent extends BaseEvent {
  readonly role: "inbound_arrived";
  readonly inbound_id: number;
  readonly kind: string;
  readonly source: string;
  readonly content: string;
}
export interface TokenUsageEvent extends BaseEvent {
  readonly role: "token_usage";
  readonly input_tokens: number;
  readonly output_tokens: number;
  readonly reasoning_tokens?: number;
}
export interface LLMDoneEvent extends BaseEvent {
  readonly role: "llm_done";
}
export interface InboundCommittedEvent extends BaseEvent {
  readonly role: "inbound_committed";
  readonly inbound_id: number;
}
export interface LabelUpdatedEvent extends BaseEvent {
  readonly role: "label_updated";
  readonly label: string | null;
}
export interface ToUserChangedEvent extends BaseEvent {
  role: "to_user_changed";
}

export interface OngoingChangedEvent extends BaseEvent {
  readonly role: "ongoing_changed";
}

export interface WorkspacePanelsResyncEvent extends BaseEvent {
  readonly role: "workspace_panels_resync";
  readonly agent_id: 0;
}

export type AgentSnapshot = Schemas["AgentRow"];

export interface AgentSpawnedEvent extends BaseEvent {
  readonly role: "agent_spawned";
}
export interface AgentUpdatedEvent extends BaseEvent {
  readonly role: "agent_updated";
}
export interface QuestionAskedEvent extends BaseEvent {
  readonly role: "question_asked";
  readonly question_id: number;
  readonly title: string;
}
export interface QuestionResolvedEvent extends BaseEvent {
  readonly role: "question_resolved";
  readonly question_id: number;
}

export interface NotificationEvent extends BaseEvent {
  readonly role: "notification";
  readonly notification_id: number;
  readonly category: string;
  readonly subject: string;
  readonly body: string | null;
  readonly href: string | null;
  readonly importance: string;
}

export type RuntimeTimelinePage = Omit<Schemas["TimelinePage"], "items"> & {
  items: (Schemas["RuntimeEventV2"] & { readonly frozenChat?: FrozenChatEvidence })[];
  readonly frozenChat?: true;
  readonly frozenChatManifestSha256?: string;
};

export interface TimelineHeadEvent extends BaseEvent {
  readonly role: "timeline_head";
  readonly head_seq: string;
  readonly freshness: "fresh" | "stale";
}

export type TimelineDraftKind = "input" | "reply" | "reasoning" | "tool_call" | "tool_result";

export interface TimelineDraftEvent extends BaseEvent {
  readonly role: "timeline_draft";
  readonly epoch: number;
  readonly context_id: string;
  readonly turn_id: string;
  readonly block_id: string | null;
  readonly kind: TimelineDraftKind;
  readonly delta_seq: string;
  readonly op: "append" | "clear" | "replace";
  readonly text: string;
  readonly started_at: string;
  readonly ended_at: string | null;
  readonly done?: boolean | null;
  readonly source?: string | null;
  readonly inbound_id?: number | null;
  readonly browser_send_id?: string | null;
  readonly is_error?: boolean | null;
}

export type TimelineSignal = TimelineHeadEvent | TimelineDraftEvent;

export type SystemEvent =
  | ChatStartEvent
  | ChatDeltaEvent
  | CompactRequestEvent
  | CompactDoneEvent
  | CompactStartedEvent
  | CompactFinishedEvent
  | CodeStartEvent
  | CodeDeltaEvent
  | ReasoningStartEvent
  | ReasoningDeltaEvent
  | ExecStartEvent
  | ExecOutputChunkEvent
  | ExecOutputEvent
  | ErrorEvent
  | CancelledEvent
  | InboundArrivedEvent
  | InboundCommittedEvent
  | LabelUpdatedEvent
  | ToUserChangedEvent
  | OngoingChangedEvent
  | WorkspacePanelsResyncEvent
  | TokenUsageEvent
  | LLMDoneEvent
  | AgentSpawnedEvent
  | AgentUpdatedEvent
  | QuestionAskedEvent
  | QuestionResolvedEvent
  | NotificationEvent
  | TimelineSignal;
