import type { Quote } from "@/lib/contracts/types";
import type {
  QuestionsFeed,
  AttentionCounts,
  AgentInspectStatistics,
  AgentInspectLive,
  BackgroundTaskDetail,
  AgentMessageEnqueued,
  AgentRow,
  WireAgentRow,
  WireAgentRoster,
  WireAgentDirectoryPage,
  AgentRoster,
  AgentDirectoryPage,
  ConversationSnapshotResponse,
  ContextBreakdownResponse,
  CommandItem,
  DeliveredUploadAcceptance,
  DeliveredUploadStatus,
  StagedFile,
  PendingInbound,
  RunTimelineContext,
  RunTimelineLinkContent,
  RunTimelineLinks,
  RunTimelineMessages,
  RunTimelineResponse,
  ShellCapture,
  TimelineResponse,
  TokenUsageResponse,
  ReplySuggestionResponse,
} from "../../contracts/types";
import type { RuntimeTimelineResponse } from "../../contracts/types";
import { isAgentStatus, projectAgentStatus } from "../../contracts/types";
import { agentShellPath, backgroundTaskPath, commandsPath, inspectStatisticsPath, listAgentsPath } from "./routes/agent-routes";
import { createControlApi } from "./api-control";
import { agentQuestionsPath } from "./routes/control-routes";
import type { Http } from "./http";
import { sendMessageWithReconciliation } from "./message-delivery";
import { INSPECT_REQUEST_TIMEOUT_MS } from "./plans";
import { runtimeTimelinePath, type RuntimeTimelineSelector } from "./runtime-timeline-route";
import {
  runTimelineContextPath,
  runTimelineLinkContentPath,
  runTimelineLinksPath,
  runTimelineMessagesPath,
  runTimelinePath,
  timelinePath,
  type RunTimelineWindow,
} from "./routes/timeline-routes";
import {
  deleteStagedUploadFile,
  getUploadDeliveryStatus,
  stageUploadFile,
  submitUploadedFiles,
} from "./upload-delivery";

export type Api = ReturnType<typeof createApi>;

// meiva:note
// Every endpoint is written against the Http client it is given, so the same
// definitions run against the real gateway in the app and against a local server
// in tests. Paths and bodies come from the *-routes and request-plan modules;
// this file joins a plan to the response type it decodes. The timeout and caller
// cancellation stay connected through headers and body consumption, the Inspector
// client budget leaves serialization and network headroom above the backend work
// budget, and HTTP rejection keeps its status separate from network failure.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
export function createApi(http: Http) {
  const { send: f, ok, jsonTimed: jsonWithTimeout } = http;
  return {
    head: (path: string): Promise<Response> => f(path, { method: "HEAD" }),

    getTimeline: (
      agentId: number,
      opts?: { limit?: number; before?: string; signal?: AbortSignal },
    ): Promise<TimelineResponse> => {
      return f(timelinePath(agentId, opts), { signal: opts?.signal }).then(ok<TimelineResponse>);
    },

    getRuntimeTimeline: (
      agentId: number, selector?: RuntimeTimelineSelector, signal?: AbortSignal,
    ): Promise<RuntimeTimelineResponse> => {
      return f(runtimeTimelinePath(agentId, selector), { signal }).then(ok<RuntimeTimelineResponse>);
    },

    getTokenUsage: (agentId: number, signal?: AbortSignal): Promise<TokenUsageResponse> => {
      return f(`/api/agents/${agentId}/token-usage`, { signal }).then(ok<TokenUsageResponse>);
    },

    getReplySuggestion: (agentId: number, signal: AbortSignal): Promise<ReplySuggestionResponse> => {
      return f(`/api/agents/${agentId}/reply-suggestion`, { method: "POST", signal }).then(
        ok<ReplySuggestionResponse>,
      );
    },

    getConversationSnapshot: (
      agentId: number,
      signal?: AbortSignal,
      includeTimeline = true,
    ): Promise<ConversationSnapshotResponse> => {
      const path = `/api/agents/${agentId}/conversation-snapshot`;
      return f(includeTimeline ? path : `${path}?include_timeline=false`, { signal }).then(
        ok<ConversationSnapshotResponse>,
      );
    },

    getContextBreakdown: (agentId: number): Promise<ContextBreakdownResponse> => {
      return f(`/api/agents/${agentId}/context-breakdown`).then(ok<ContextBreakdownResponse>);
    },

    getRunTimeline: (
      agentId: number,
      options?: RunTimelineWindow & { signal?: AbortSignal },
    ): Promise<RunTimelineResponse> => {
      return jsonWithTimeout<RunTimelineResponse>(
        runTimelinePath(agentId, options),
        {},
        INSPECT_REQUEST_TIMEOUT_MS,
        options?.signal,
        "run timeline",
      );
    },

    getRunTimelineLinks: (
      agents: readonly number[],
      timeWindow: { from: string; to: string },
    ): Promise<RunTimelineLinks> => {
      return f(runTimelineLinksPath(agents, timeWindow)).then(ok<RunTimelineLinks>);
    },

    getRunTimelineLinkContent: (
      ref: { inbound_id: number } | { question_id: number },
    ): Promise<RunTimelineLinkContent> => {
      return f(runTimelineLinkContentPath(ref)).then(ok<RunTimelineLinkContent>);
    },

    getRunTimelineContext: (agentId: number, at: number, snapshot?: string): Promise<RunTimelineContext> => {
      return f(runTimelineContextPath(agentId, at, snapshot)).then(ok<RunTimelineContext>);
    },

    getRunTimelineMessages: (
      agentId: number,
      range: { start: number; end: number; limit?: number; full?: boolean; snapshot?: string },
    ): Promise<RunTimelineMessages> => {
      return f(runTimelineMessagesPath(agentId, range)).then(ok<RunTimelineMessages>);
    },

    getAgentInspectStatistics: (
      agentId: number,
      hours?: number | null,
      signal?: AbortSignal,
    ): Promise<AgentInspectStatistics> => {
      return jsonWithTimeout<AgentInspectStatistics>(
        inspectStatisticsPath(agentId, hours),
        {},
        INSPECT_REQUEST_TIMEOUT_MS,
        signal,
        "Inspector request",
      );
    },

    getAgentInspectLive: (
      agentId: number,
      signal?: AbortSignal,
    ): Promise<AgentInspectLive> => {
      return jsonWithTimeout<AgentInspectLive>(
        `/api/agents/${agentId}/inspect/live`,
        {},
        INSPECT_REQUEST_TIMEOUT_MS,
        signal,
        "Inspector live request",
      ).then((inspect) => {
        if (!isAgentStatus(inspect.status)) throw new Error(`Unknown agent status: ${inspect.status}`);
        return inspect;
      });
    },

    getBackgroundTask: (
      agentId: number,
      taskId: string,
      cursor?: string,
      signal?: AbortSignal,
    ): Promise<BackgroundTaskDetail> => {
      return jsonWithTimeout<BackgroundTaskDetail>(
        backgroundTaskPath(agentId, taskId, cursor),
        { cache: "no-store" },
        INSPECT_REQUEST_TIMEOUT_MS,
        signal,
        "Background task request",
      );
    },

    getAgentShell: (agentId: number, sessionId: number, lines?: number, signal?: AbortSignal): Promise<ShellCapture> => {
      return f(agentShellPath(agentId, sessionId, lines), { signal }).then(ok<ShellCapture>);
    },

    getPendingMessages: (agentId: number, signal?: AbortSignal): Promise<PendingInbound[]> => {
      return f(`/api/agents/${agentId}/pending`, { signal }).then(ok<PendingInbound[]>);
    },

    getCommands: (agentId?: number | null): Promise<CommandItem[]> => {
      return f(commandsPath(agentId)).then(ok<CommandItem[]>);
    },

    sendMessage: (
      agentId: number,
      content: string,
      clientMessageId: string,
      quote?: Quote,
      options?: { reconcileFirst?: boolean },
    ): Promise<AgentMessageEnqueued> => {
      return sendMessageWithReconciliation(http, agentId, content, clientMessageId, quote, options?.reconcileFirst);
    },

    // meiva:note
    // One agent's whole open set, in question id order: the answer form needs exactly that set, so it
    // is not read from the fleet-wide feed, which the server cuts at a display limit.
    getAttentionCounts: (): Promise<AttentionCounts> => f("/api/attention/counts").then(ok<AttentionCounts>),
    getAgentQuestions: (agentId: number): Promise<QuestionsFeed> => {
      return f(agentQuestionsPath(agentId))
        .then(ok<QuestionsFeed["awaiting"]>)
        .then((awaiting) => ({ awaiting }));
    },

    getAgentRoster: (signal?: AbortSignal): Promise<AgentRoster> =>
      f("/api/agents/roster", { signal }).then(ok<WireAgentRoster>).then((roster) => ({
        agents: roster.agents.map(projectAgentStatus), ancestors: roster.ancestors,
      })),

    listAgents: (options: { query?: string; beforeId?: number; limit?: number; displayToUser?: boolean; signal?: AbortSignal } = {}): Promise<AgentDirectoryPage> => {
      return f(listAgentsPath(options), { signal: options.signal }).then(ok<WireAgentDirectoryPage>)
        .then((page) => ({ ...page, agents: page.agents.map(projectAgentStatus) }));
    },

    getAgent: (agentId: number, signal?: AbortSignal): Promise<AgentRow> =>
      f(`/api/agents/${agentId}`, { signal }).then(ok<WireAgentRow>).then(projectAgentStatus),

    stageUploadFile: (
      agentId: number,
      file: File,
      operationKey: string = http.newOperationKey(),
      onProgress?: (pct: number) => void,
      signal?: AbortSignal,
    ): Promise<StagedFile> => stageUploadFile(http, agentId, file, operationKey, onProgress, signal),

    deleteStagedUploadFile: (
      agentId: number,
      fileId: string,
    ): Promise<void> => deleteStagedUploadFile(http, agentId, fileId),

    submitUploadedFiles: (
      agentId: number,
      fileIds: readonly string[],
      text: string,
      operationKey: string,
      quote?: Quote,
    ): Promise<DeliveredUploadAcceptance> =>
      submitUploadedFiles(http, agentId, fileIds, text, operationKey, quote),

    getUploadDeliveryStatus: (
      agentId: number,
      batchId: string,
      signal?: AbortSignal,
    ): Promise<DeliveredUploadStatus> => getUploadDeliveryStatus(http, agentId, batchId, signal),

    newOperationKey: http.newOperationKey,

    ...createControlApi(http),
  };
}
