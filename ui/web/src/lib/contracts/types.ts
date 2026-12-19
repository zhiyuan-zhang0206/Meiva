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

export type { BackendTimelineItem } from "./types-events";

type Schemas = components["schemas"];

export type StepItem = Readonly<Schemas["StepItem"]>;
export type AgentStepsSnapshotWire = Schemas["AgentStepsSnapshot"];
export type AgentStepsSnapshot = Readonly<Omit<AgentStepsSnapshotWire, "steps">> & {
  readonly steps: readonly StepItem[];
};
// Each schema a generated host wire validator checks, as `<Schema>Wire`.
export type AgentRosterWire = Schemas["AgentRoster"];
export type LiveHostModelWire = Schemas["LiveHostModel"];
// Ajv leaves omitted worker fields absent. The view fills the Pydantic defaults.
type RosterWorker = Schemas["LiveSubagent"];
type WorkerDefaults = "source" | "active_shells_count" | "active_schedules_count" | "active_workers_count";
type RosterWorkerWire = Omit<RosterWorker, WorkerDefaults> & Partial<Pick<RosterWorker, WorkerDefaults>>;
export type LiveRosterAgentWire = Omit<Schemas["LiveRosterAgent"], "agent" | "parent" | "subagents"> & {
  agent: AgentUuid;
  parent?: LiveConversationLink["parent"] | null;
  subagents?: RosterWorkerWire[] | null;
};
export type LiveTimelinePageWire = Schemas["LiveTimelinePage"];
export type LiveTimelineEntryWire = Schemas["LiveTimelineEntry"];
export type InboxDelivery = Schemas["InboxDelivery"];
export type LiveCliTurnWire = Schemas["LiveCliTurn"];
export type LivePriorMessageWire = Schemas["LivePriorMessage"];
export type LiveWorkItemWire = Schemas["LiveWorkItem"];
export type NotificationWire = Schemas["Notification"];
export type NotificationSnapshotWire = Schemas["NotificationSnapshot"];

// meiva:note
// QuestionItem is the standalone feed element; QuestionSpec is what one question asks.
// AnswerQuestions is the one-shot submission body.
export type QuestionItem = Schemas["QuestionItem"];
export type QuestionDisplay = Pick<QuestionItem, "id" | "title" | "content" | "created_at" | "question">;
export type AnswerQuestions = Schemas["AnswerQuestions"];
// meiva:note
// What one submission came to: every open question settled, or the open set changed meanwhile and
// nothing was settled (the latest set comes back).
export type AnswerQuestionsResult = { kind: "settled" } | { kind: "changed"; open: QuestionItem[] };
export type QuestionSpec = NonNullable<Schemas["OpenQuestion"]["question"]>;
export type QuestionAnswer = Schemas["QuestionAnswer"];
export type PendingInbound = Schemas["PendingInbound"];
export type PendingChatMessage = Omit<PendingInbound, "created_at" | "quote"> & {
  quote?: ChatQuote | null;
};

export type AttentionFocusIn = Schemas["AttentionFocusIn"];

// --- Per-agent inspector panel ---

export const INSPECTOR_ACTIVITY_WINDOWS = [null, 0, 1, 24, 168] as const;

export type AgentInspectStatistics = Schemas["AgentInspectStatistics"];
export type InspectorScheduleInfo = Schemas["InspectorScheduleInfo"];
export type AgentCost = Schemas["AgentCost"];

// --- Workspace files ---

export type WorkspaceFileResponse = Schemas["WorkspaceFileResponse"];
export type WorkspaceDirListing = Schemas["WorkspaceDirListing"];

// --- File Upload ---

export type TimelineUploadFile = Schemas["TimelineUploadFile"];

// --- Schedules ---

export type NodeScheduleScope = Schemas["HostScheduleScope"];
export type NodeScheduleTarget = Schemas["HostScheduleTarget"];

export type ScheduleSummary = Schemas["HostScheduleEntry"];

export type NodeScheduleScopeIssue = Schemas["HostScheduleScopeIssue"];

export interface NodeSchedulesSnapshot {
  readonly observed_at: string;
  readonly schedules: readonly ScheduleSummary[];
  readonly unavailable_nodes: readonly string[];
  readonly unavailable_scopes: readonly NodeScheduleScopeIssue[];
}

export type ScheduleRunView = Schemas["ScheduleRunView"];
export type ScheduleLogsView = Schemas["ScheduleLogsView"];

// --- Composer commands (registered prompt templates) ---

export type CommandItem = Schemas["CommandItem"];

export { type ChatQuote, type HostQuote, type HostQuoteInput, type Quote, isChatQuote, isHostQuote, quoteRequest } from "./types-quote";

export { isAgentUuid, isExternalAgent, liveConversationAddress, liveConversationLabel, type AgentUuid, type ConversationAddress, type LiveAgentStatus, type LiveChatCapabilities, type LiveChatViewChange, type LiveChatViewState, type LiveContextUsage, type LiveConversationLink, type LiveInspectorMetadata, type LiveSchedule, type LiveShell, type LiveSubagent, type LiveWorkspaceDocument, type LiveWorkspaceDocumentKind } from "./chat-address";
