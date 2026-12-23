// Frontend type surface — HTTP wire schemas (Pydantic models) are derived from
// types-generated.ts; user-facing projections are explicit overlays.
//
// Edit a backend Pydantic model → `./scripts/codegen/codegen-types.sh` regenerates
// types-generated.ts → consumers don't need to change import paths to
// pick up the new schema (re-export names here are stable). The
// pre-commit hook enforces codegen ↔ schema sync; drift fails the commit.

import type { AgentUuid, LiveConversationLink } from "./chat-address";
import type { ChatQuote } from "./types-quote";
import type { components } from "./types-generated";

export type { LiveHostUsage, LiveSubscriptionBalances, NodeObservationState, NodeStatusObservation, NodeSystemStatus, SubscriptionBalance, SubscriptionWindow } from "./types-node-status";

export type { BackendTimelineItem, TimelineItemKind, TimelineItemStatus } from "./types-events";

type Schemas = components["schemas"];

export type StepItem = Readonly<Schemas["StepItem"]>;
export type AgentStepsSnapshotWire = Schemas["AgentStepsSnapshot"];
export type AgentStepsSnapshot = Readonly<Omit<AgentStepsSnapshotWire, "steps">> & {
  readonly steps: readonly StepItem[];
};
// Each schema a generated host wire validator checks, as `<Schema>Wire`.
export type AuthAckWire = Schemas["AuthAck"];
export type AuthCheckWire = Schemas["AuthCheck"];
export type BrowserErrorWire = Schemas["BrowserError"];
export type CommandsResponseWire = Schemas["CommandsResponse"];
export type InboxSubmissionWire = Schemas["InboxSubmission"];
export type QuestionSubmissionWire = Schemas["QuestionSubmission"];
export type LabelSubmissionWire = Schemas["LabelSubmission"];
export type LabelResultWire = Schemas["LabelResult"];
export type AgentRosterWire = Schemas["AgentRoster"];
export type LiveHostModelWire = Schemas["LiveHostModel"];
// Ajv leaves omitted worker fields absent. The view fills the Pydantic defaults.
type RosterWorker = Schemas["LiveDescendant"];
type WorkerDefaults = "source" | "active_shells_count" | "active_schedules_count";
type RosterWorkerWire = Omit<RosterWorker, WorkerDefaults> & Partial<Pick<RosterWorker, WorkerDefaults>>;
export type LiveRosterAgentWire = Omit<Schemas["LiveRosterAgent"], "agent" | "parent" | "descendants"> & {
  agent: AgentUuid;
  parent?: LiveConversationLink["parent"] | null;
  descendants?: RosterWorkerWire[] | null;
};
export type TimelinePageV4Wire = Schemas["TimelinePageV4"];
export type TimelineItemV4Wire = Schemas["TimelineItemV4"];
export type TimelineItemMetaWire = Schemas["TimelineItemMeta"];
export type ItemUpsertFrameWire = Schemas["ItemUpsertFrame"];
export type ItemDeltaFrameWire = Schemas["ItemDeltaFrame"];
export type ResyncFrameWire = Schemas["ResyncFrame"];
export type TimelineStreamFrameWire = Schemas["TimelineStreamFrame"];
export type HarnessNoteDescriptorWire = Schemas["HarnessNoteDescriptor"];
export type InboxDelivery = Schemas["InboxDelivery"];
export type NotificationWire = Schemas["Notification"];
export type NotificationSnapshotWire = Schemas["NotificationSnapshot"];

export type PendingQuestion = Schemas["PendingQuestion"];
export type PendingQuestionWire = Schemas["PendingQuestion"];
export type OpenQuestionsFeedWire = Schemas["OpenQuestionsFeed"];
export type QuestionsChangedWire = Schemas["QuestionsChanged"];
export type QuestionDisplay = PendingQuestion;
export type AnswerQuestions = Schemas["AnswerQuestions"];
// meiva:note
// What one submission came to: every open question settled, or the open set changed meanwhile and
// nothing was settled (the latest set comes back).
export type QuestionSpec = PendingQuestion["question"];
export type QuestionAnswer = Schemas["QuestionAnswer"];
export type QuestionAnswerReceiptWire = Schemas["QuestionAnswerReceipt"];
export type SendReceiptWire = Schemas["SendReceipt"];
export type AttachedSendReceiptWire = Schemas["AttachedSendReceipt"];
export type CancelTurnReceiptWire = Schemas["CancelTurnReceipt"];
export type CompactQueuedReceiptWire = Schemas["CompactQueuedReceipt"];
export type ChatViewStateWire = Schemas["ChatViewState"];
export type ChatViewReceiptWire = Schemas["ChatViewReceipt"];

export interface PendingChatMessage {
  readonly id: number;
  readonly source: string | null;
  readonly sender: "user" | "agent" | "automation" | "system";
  readonly content: string;
  readonly images: string[] | null;
  readonly browser_send_id?: string | null;
  readonly quote?: ChatQuote | null;
  readonly files?: readonly TimelineUploadFile[] | null;
}

export type AttentionFocusIn = Schemas["AttentionFocusIn"];

// --- Per-agent inspector panel ---

export const INSPECTOR_ACTIVITY_WINDOWS = [null, 0, 1, 24, 168] as const;

export type AgentInspectStatistics = Schemas["AgentInspectStatistics"];
export type AgentInspectStatisticsWire = Schemas["AgentInspectStatistics"];
export type AgentCost = Schemas["AgentCost"];
export type AgentCostWire = Schemas["AgentCost"];
export type InspectorScheduleInfo = Schemas["ActiveSchedule"] & {
  readonly enabled: boolean;
  readonly harness?: Schemas["Harness"] | null;
  readonly machine: string;
};

// --- Workspace files ---

export type WorkspaceFileResponse = Schemas["WorkspaceFileResponse"];
export type WorkspaceDirListing = Schemas["WorkspaceDirListing"];
export type WorkspaceFileResponseWire = Schemas["WorkspaceFileResponse"];
export type WorkspaceDirListingWire = Schemas["WorkspaceDirListing"];
export type WorkspaceDocumentResponseWire = Schemas["WorkspaceDocumentResponse"];
export type AttachmentInfoWire = Schemas["AttachmentInfo"];
export type AttachmentWindowWire = Schemas["AttachmentWindow"];
export type AttachmentStagedWire = Schemas["AttachmentStaged"];
export type AttachmentDiscardedWire = Schemas["AttachmentDiscarded"];

// --- File Upload ---

export type TimelineUploadFile = Schemas["TimelineUploadFile"];

// --- Schedules ---

export type NodeScheduleScope = Schemas["HostScheduleScope"];
export type NodeScheduleTarget = Schemas["HostScheduleTarget"];

export type ScheduleSummary = Schemas["HostScheduleEntry"];
export type ScheduleSummaryWire = Schemas["HostScheduleEntry"];
export type HostScheduleEntryWire = Schemas["HostScheduleEntry"];

export type NodeScheduleScopeIssue = Schemas["HostScheduleScopeIssue"];
export type NodeScheduleScopeIssueWire = Schemas["HostScheduleScopeIssue"];
export type HostScheduleScopeIssueWire = Schemas["HostScheduleScopeIssue"];

export type NodeSchedulesSnapshot = Schemas["HostSchedulesSnapshot"];
type HostSchedulesSnapshotSchema = Schemas["HostSchedulesSnapshot"];
export type HostSchedulesSnapshotWire = Omit<HostSchedulesSnapshotSchema, "unavailable_scopes"> & {
  readonly unavailable_scopes?: HostSchedulesSnapshotSchema["unavailable_scopes"];
};
export type NodeSchedulesSnapshotWire = HostSchedulesSnapshotWire;

export type ScheduleRunView = Schemas["ScheduleRunView"];
export type ScheduleRunViewWire = Schemas["ScheduleRunView"];
export type ScheduleLogsView = Schemas["ScheduleLogsView"];
export type ScheduleLogsViewWire = Schemas["ScheduleLogsView"];
export type ScheduleDeleteReplyWire = Schemas["ScheduleDeleteReply"];

// --- Status / usage ---

type NodeStatusSnapshotSchema = Schemas["NodeStatusSnapshot"];
export type NodeStatusSnapshotWire = Omit<NodeStatusSnapshotSchema, "scope" | "full_cluster_status"> & {
  readonly scope?: NodeStatusSnapshotSchema["scope"];
  readonly full_cluster_status?: NodeStatusSnapshotSchema["full_cluster_status"];
};
type LiveHostUsageSchema = Schemas["LiveHostUsage"];
export type LiveHostUsageWire = Omit<LiveHostUsageSchema, "scope"> & {
  readonly scope?: LiveHostUsageSchema["scope"];
};
type LiveSubscriptionBalancesSchema = Schemas["LiveSubscriptionBalances"];
export type LiveSubscriptionBalancesWire = LiveSubscriptionBalancesSchema;
export type StatsWindowHours = Schemas["StatsWindowHours"];

// --- Agent creation ---

export type CreateAgentModelOption = Schemas["CreateAgentModelOption"];
export type CreateAgentHarnessOption = Schemas["CreateAgentHarnessOption"];
export type CreateAgentMachineRow = Schemas["CreateAgentMachineRow"];
export type CreateAgentOptionsSnapshot = Schemas["CreateAgentOptionsSnapshot"];
export type CreateAgentOptionsSnapshotWire = Schemas["CreateAgentOptionsSnapshot"];
export type CreateAgentSubmission = Schemas["CreateAgentSubmission"];
export type CreateAgentSubmissionWire = Schemas["CreateAgentSubmission"];
export type CreateAgentResult = Schemas["CreateAgentResult"];
export type CreateAgentResultWire = Schemas["CreateAgentResult"];

// --- Composer commands (registered prompt templates) ---

export type CommandItem = Schemas["CommandItem"];
export type CommandItemWire = Schemas["CommandItem"];

export { type ChatQuote, type HostQuote, type HostQuoteInput, type Quote, type QuoteWire, isHostQuote } from "./types-quote";

export { MAX_LABEL_LENGTH, validateLabelDraft } from "./label";
export { agentLivenessState, isAgentActive, isAgentWorking, withRunState, type AgentLivenessState, type AgentRunState } from "./liveness";
export { isAgentUuid, isExternalAgent, liveConversationAddress, liveConversationLabel, type AgentUuid, type ConversationAddress, type LiveAgentStatus, type LiveChatViewChange, type LiveChatViewState, type LiveContextUsage, type LiveConversationLink, type LiveInspectorMetadata, type LiveSchedule, type LiveShell, type LiveDescendant, type LiveWorkspaceDocument, type LiveWorkspaceDocumentKind } from "./chat-address";

/** A file of a message as drawn; `sending` while its bytes are still on their way to the host. */
export type DrawnFile = TimelineUploadFile & { readonly sending?: boolean };

/** An uploaded file a message names, with the bytes the page still holds. */
export interface SentFile {
  readonly id: string;
  readonly name: string;
  readonly size: number;
  readonly contentType: string;
  readonly blob: Blob;
  /**
   * Set while its upload has not finished, and resolves to the uploaded file; until then `id` only
   * names it within this page.
   */
  readonly upload?: Promise<SentFile>;
}
