import type { ChatQuote } from "./types-quote";
import type { components } from "./types-generated";

type Schemas = components["schemas"];

export type TimelineItemKind =
  | "user_message"
  | "assistant_message"
  | "reasoning"
  | "tool_call"
  | "tool_call_output"
  | "system_note";

export type TimelineItemStatus =
  | "pending"
  | "streaming"
  | "completed"
  | "failed"
  | "interrupted";

export interface BackendTimelineItem {
  readonly item_id: string;
  readonly payload: string;
  readonly kind: TimelineItemKind;
  readonly status?: TimelineItemStatus;
  readonly seq?: string;
  readonly rev?: string;
  readonly turn_id?: string | null;
  readonly parent_item_id?: string | null;
  readonly note_type?: string | null;
  readonly note_harness?: string | null;
  readonly body_state?: "available" | "unavailable" | "truncated";
  readonly show_timestamp: boolean;
  readonly reading_locator?: string | null;
  readonly browser_send_id?: string | null;
  readonly quote?: ChatQuote | null;
  readonly activity_pending?: boolean | null;
  readonly source_message_id?: string | null;
  readonly source_inbound_id?: number | null;
  readonly source_block_idx?: number | null;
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
  readonly reply_mode?: "naive" | "prefix" | "bridge" | null;
  readonly non_human_wake?: boolean | null;
  readonly explicit_visibility?: boolean | null;
  readonly input_sender_label?: string | null;
  readonly input_sender_alias?: string | null;
  readonly tool_name?: string | null;
  readonly tool_use_id?: string | null;
  readonly tool_is_error?: boolean | null;
  readonly failure_reason?: string | null;
  readonly failure_detail?: string | null;
  readonly partial?: boolean;
  readonly runtimeSeq?: string;
  readonly runtimePickup?: "pickup" | "steer";
  readonly runtimeDisplayOpenedAt?: number;
  readonly runtimeTurnBoundary?: "turn_opened" | "turn_ended";
  readonly runtimeQuoteEligible?: boolean;
  readonly queued?: true;
  readonly hostWorkTurn?: {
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
}
