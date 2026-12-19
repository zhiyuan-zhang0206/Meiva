import type { ChatQuote } from "./types-quote";
import type { components } from "./types-generated";

type Schemas = components["schemas"];

export interface BackendTimelineItem {
  readonly item_id: string;
  readonly payload: string;
  readonly kind: "inbound_chat" | "inbound_compact_summary" | "inbound_compact_request"
    | "attach" | "agent_chat" | "agent_code" | "agent_reasoning" | "code_output"
    | "system_prompt" | "system_marker";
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
  readonly user_facing?: boolean;
  readonly partial?: boolean;
  readonly runtimeSeq?: string;
  readonly runtimePickup?: "pickup" | "steer";
  readonly runtimeDisplayOpenedAt?: number;
  readonly runtimeTurnBoundary?: "turn_opened" | "turn_ended";
  readonly runtimeQuoteEligible?: boolean;
  readonly hostSendNotSubmitted?: true;
  readonly hostSendFailureDetail?: string;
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
