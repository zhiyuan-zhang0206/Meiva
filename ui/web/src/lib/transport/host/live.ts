import {
  AGENT_ACTIVITY,
  AGENT_ATTACHMENT,
  AGENT_ATTACHMENT_DISCARD,
  AGENT_ATTACHMENT_PARTS,
  AGENT_CANCEL,
  AGENT_COMMANDS,
  AGENT_FILES,
  AGENT_INBOX,
  AGENT_QUESTION_ANSWERS,
  AGENT_QUESTIONS,
  AGENT_STEPS,
  AGENT_STREAM,
  AGENT_TIMELINE,
  AGENT_VIEW,
  AGENT_WORKSPACE_DOCUMENT,
  CHAT_LIVE_AGENTS,
  COMMANDS,
  USER_SEND_OPERATION_PREFIX,
} from "@/lib/contracts/constants-generated";
import { isAgentUuid, type AgentInspectStatistics, type AgentStepsSnapshot, type AgentUuid, type AnswerQuestions, type ChatQuote, type ConversationAddress, type CommandItem, type HostQuoteInput, type InboxDelivery, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";

import { ApiError } from "../api-error";
import { fillRoute, record } from "./wire-values";
import { readLiveQuestions, readQuestionsChanged } from "./live-question-wire";
import { parseAgentStepsSnapshot } from "./live-steps-wire";
import type { LiveChatFrame } from "./live-stream";
import { attachmentFileBlob, readWorkspaceFile, readWorkspaceList, stageHostAttachment, workspaceFileBlob, type HostAttachmentUpload, type HostWorkspace } from "./host-files";
import { validateAgentInspectStatistics, validateCommandItem, validateQuestionAnswerReceipt, validateQuote } from "./wire-validators-generated.cjs";
import {
  checkLiveSubmission,
  readLiveCancellation,
  readEarlierChatTimeline,
  readLiveRosterResult,
  readLiveTimeline,
  readLiveWorkspaceDocument,
  type LiveChatAgent,
  type LiveInboxTurn,
} from "./live-wire";

import { checkChatViewReceipt } from "./view-wire";

export type { HostAttachmentUpload, HostWorkspace } from "./host-files";
export type { LiveChatFrame } from "./live-stream";

export const LIVE_ROSTER = CHAT_LIVE_AGENTS;

export const INBOX_REJECTED_BEFORE_ADMISSION = "rejected-before-admission";

export function isRetryableLiveRosterError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.retryable && (error.status === 408 || error.status === 429 || error.status >= 500);
  }
  return error instanceof TypeError ||
    (error instanceof DOMException && (error.name === "TimeoutError" || error.name === "NetworkError"));
}

interface LiveSession {
  liveAgents: ReadonlyMap<AgentUuid, LiveChatAgent>;
}

type Request = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

/** A malformed row the roster or timeline reader left out. */
function reportSkippedRow(problem: string) {
  console.warn(`[live-chat] skipped ${problem}`);
}

function sameGrant(left: LiveChatAgent, right: LiveChatAgent): boolean {
  return left.node === right.node &&
    left.harness === right.harness && left.alias === right.alias;
}

function resource(
  row: LiveChatAgent,
  template: string,
  query = new URLSearchParams(),
  params: Readonly<Record<string, string>> = {},
): string {
  const path = fillRoute(template, { agent: row.agent, ...params });
  const parameters = query.size === 0 ? "" : `?${query}`;
  return `${path}${parameters}`;
}

function readLiveCommands(payload: unknown): CommandItem[] {
  const list = Array.isArray(payload)
    ? payload
    : (record(payload) && Array.isArray(payload.commands) ? payload.commands : null);
  if (list === null) throw new ApiError(502, "Invalid command catalog.");
  const items: CommandItem[] = [];
  for (const entry of list) {
    if (!validateCommandItem(entry)) throw new ApiError(502, "Invalid command catalog entry.");
    items.push(entry);
  }
  return items;
}

type Stream = (path: string, signal: AbortSignal, emit: (frame: LiveChatFrame) => void) => Promise<void>;

export function createLiveChatClient(authorize: () => LiveSession, request: Request, stream: Stream) {
  const incompleteSessions = new WeakSet<LiveSession>();

  function requireGrant(row: LiveChatAgent, action: keyof LiveChatAgent["capabilities"]) {
    const current = authorize().liveAgents.get(row.agent);
    if (!current || !sameGrant(current, row) || !current.capabilities[action]) {
      throw new ApiError(403, "The live Chat action is unavailable.");
    }
    return current;
  }

  function requireScope(session: LiveSession, row: LiveChatAgent) {
    const current = session.liveAgents.get(row.agent);
    if (authorize() !== session || !current || !sameGrant(current, row)) {
      throw new ApiError(409, "The live Chat scope changed.");
    }
  }

  function scopedFileRequest(row: LiveChatAgent, action: "workspace_files" | "attachments") {
    const session = authorize();
    requireGrant(row, action);
    return async (
      template: string,
      signal?: AbortSignal,
      body?: unknown,
      query = new URLSearchParams(),
      params: Readonly<Record<string, string>> = {},
    ) => {
      requireScope(session, row);
      requireGrant(row, action);
      const result = await request(resource(row, template, query, params), signal, body);
      requireScope(session, row);
      requireGrant(row, action);
      return result;
    };
  }

  return {
    workspace(row: LiveChatAgent): HostWorkspace {
      return {
        list: async (path, signal) => readWorkspaceList(await scopedFileRequest(row, "workspace_files")(
          AGENT_FILES, signal, undefined, new URLSearchParams(path ? { path } : {}), { mode: "list" },
        )),
        content: async (path, signal, sourceItemId, via) => readWorkspaceFile(await scopedFileRequest(row, "workspace_files")(
          AGENT_FILES, signal, undefined, fileQuery(path, sourceItemId, via), { mode: "content" },
        ), sourceItemId !== undefined),
        file: (path, signal, sourceItemId, via) => {
          const scoped = scopedFileRequest(row, "workspace_files");
          return workspaceFileBlob((offset, version) => {
            const query = fileQuery(path, sourceItemId, via);
            query.set("offset", String(offset));
            if (version !== undefined) query.set("version", version);
            return scoped(AGENT_FILES, signal, undefined, query, { mode: "raw" });
          });
        },
      };
    },
    attachmentUploads(row: LiveChatAgent, digest: Pick<SubtleCrypto, "digest">): HostAttachmentUpload {
      return {
        stage: (file, progress, signal) => {
          const scoped = scopedFileRequest(row, "attachments");
          return stageHostAttachment(
            (id, body, partSignal) => scoped(AGENT_ATTACHMENT_PARTS, partSignal, body, new URLSearchParams(), { attachment: encodeURIComponent(id) }),
            digest, file, progress, signal,
          );
        },
        discard: async (id) => {
          await scopedFileRequest(row, "attachments")(AGENT_ATTACHMENT_DISCARD, undefined, {}, new URLSearchParams(), { attachment: encodeURIComponent(id) });
        },
      };
    },
    readAttachment(row: LiveChatAgent, id: string, signal: AbortSignal) {
      const scoped = scopedFileRequest(row, "attachments");
      return attachmentFileBlob((offset) => scoped(AGENT_ATTACHMENT, signal, undefined,
        new URLSearchParams({ offset: String(offset) }), { attachment: encodeURIComponent(id) }));
    },
    hasIncompleteNodes(): boolean {
      try {
        return incompleteSessions.has(authorize());
      } catch {
        return false;
      }
    },
    // `focus` is the Agent being opened: the hosts list it even when it is a hidden worker.
    async roster(signal: AbortSignal, focus: ConversationAddress | null = null) {
      const session = authorize();
      const path = focus === null ? LIVE_ROSTER : `${LIVE_ROSTER}?${new URLSearchParams({ focus: String(focus) })}`;
      try {
        const { agents: rows, incompleteNodes } = readLiveRosterResult(await request(path, signal), reportSkippedRow);
        if (incompleteNodes.size > 0) incompleteSessions.add(session);
        else incompleteSessions.delete(session);
        const agents = new Map(rows.map((row) => [row.agent, row]));
        for (const previous of session.liveAgents.values()) {
          if (incompleteNodes.has(previous.node) && !agents.has(previous.agent)) {
            agents.set(previous.agent, previous);
          }
        }
        session.liveAgents = agents;
        return [...agents.values()];
      } catch (error: unknown) {
        if (signal.aborted) throw error;
        if (!isRetryableLiveRosterError(error)) {
          incompleteSessions.delete(session);
          session.liveAgents = new Map();
        }
        if (error instanceof ApiError && [403, 404, 405].includes(error.status)) return [];
        throw error;
      }
    },
    async timeline(agent: AgentUuid, before: string | null, signal: AbortSignal, expected?: LiveChatAgent, prior?: "latest") {
      const session = authorize();
      const row = session.liveAgents.get(agent);
      if (!row) throw new ApiError(404, "Unknown live Chat agent.");
      if (expected && !sameGrant(row, expected)) throw new ApiError(409, "The live Chat scope changed.");
      if (before !== null && (typeof before !== "string" || before.length === 0)) {
        throw new ApiError(422, "Invalid live Chat cursor.");
      }
      const query = new URLSearchParams({ order: "desc", limit: "32" });
      if (before !== null) query.set("before", before);
      if (prior !== undefined) query.set("before_prior_id", prior);
      const payload = await request(resource(row, AGENT_TIMELINE, query), signal);
      const signedIn = authorize();
      const current = signedIn.liveAgents.get(agent);
      if (signedIn !== session || !current || !sameGrant(current, row)) {
        throw new ApiError(409, "The live Chat scope changed.");
      }
      return readLiveTimeline(payload, before, reportSkippedRow);
    },
    async earlierTimeline(row: LiveChatAgent, before: string, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams({
        order: "desc", before_prior_id: before,
      });
      const payload = await request(resource(row, AGENT_TIMELINE, query), signal);
      requireScope(session, row);
      return readEarlierChatTimeline(payload, before, reportSkippedRow);
    },
    async questions(row: LiveChatAgent, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const payload = await request(resource(row, AGENT_QUESTIONS), signal);
      requireScope(session, row);
      return readLiveQuestions(payload);
    },
    async commands(signal?: AbortSignal): Promise<CommandItem[]> {
      authorize();
      const payload = await request(COMMANDS, signal);
      return readLiveCommands(payload);
    },
    async agentCommands(row: LiveChatAgent, signal?: AbortSignal): Promise<CommandItem[]> {
      const session = authorize();
      requireScope(session, row);
      const payload = await request(resource(row, AGENT_COMMANDS), signal);
      requireScope(session, row);
      return readLiveCommands(payload);
    },
    async steps(row: LiveChatAgent, signal?: AbortSignal): Promise<AgentStepsSnapshot | undefined> {
      const session = authorize();
      requireScope(session, row);
      try {
        const payload = await request(resource(row, AGENT_STEPS), signal);
        requireScope(session, row);
        return parseAgentStepsSnapshot(payload);
      } catch (error: unknown) {
        if (error instanceof ApiError && (error.status === 404 || error.status === 405)) {
          requireScope(session, row);
          return undefined;
        }
        throw error;
      }
    },
    async answerQuestions(row: LiveChatAgent, answers: AnswerQuestions, key: string) {
      const session = authorize();
      requireGrant(row, "submit");
      const operationKey = `${USER_SEND_OPERATION_PREFIX}${key}`;
      const reply = await request(resource(row, AGENT_QUESTION_ANSWERS), undefined, {
          operation_key: operationKey, answers,
      });
      requireScope(session, row);
      if (record(reply) && reply.code === "questions_changed") {
        return { kind: "changed", open: readQuestionsChanged(reply) } as const;
      }
      if (!validateQuestionAnswerReceipt(reply) || reply.agent !== row.agent ||
          reply.operation_key !== operationKey) {
        throw new ApiError(502, "Invalid question response receipt.");
      }
      return { kind: "settled" } as const;
    },
    async workspaceDocument(row: LiveChatAgent, kind: LiveWorkspaceDocumentKind, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const payload = await request(resource(row, AGENT_WORKSPACE_DOCUMENT, new URLSearchParams(), { kind }), signal);
      requireScope(session, row);
      return readLiveWorkspaceDocument(payload);
    },
    async activity(row: LiveChatAgent, hours: number | null, signal: AbortSignal): Promise<AgentInspectStatistics> {
      const session = authorize();
      requireGrant(row, "activity");
      const query = new URLSearchParams();
      if (hours !== null) query.set("hours", String(hours));
      const payload = await request(resource(row, AGENT_ACTIVITY, query), signal);
      requireScope(session, row);
      if (!validateAgentInspectStatistics(payload)) {
        throw new ApiError(502, "Invalid agent activity statistics response.");
      }
      return payload;
    },
    async watch(row: LiveChatAgent, signal: AbortSignal, emit: (frame: LiveChatFrame) => void) {
      const session = authorize();
      requireScope(session, row);
      const url = resource(row, AGENT_STREAM);
      await stream(url, signal, (frame) => {
        if (signal.aborted) return;
        requireScope(session, row);
        emit(frame);
      });
    },
    prepareSubmit(row: LiveChatAgent) {
      const session = authorize();
      requireGrant(row, "submit");
      return async (operationKey: string, content: string, quote?: HostQuoteInput, attachments: readonly string[] = [], delivery?: InboxDelivery) => {
        if (authorize() !== session) throw new ApiError(403, "The live Chat session changed.");
        const current = requireGrant(row, "submit");
        if (attachments.length > 0) requireGrant(row, "attachments");
        const receipt = await request(resource(current, AGENT_INBOX), undefined, {
          operation_key: operationKey, content, ...(delivery ? { delivery } : {}), ...(quote ? { quote } : {}), ...(attachments.length > 0 ? { attachment_ids: attachments } : {}),
        });
        return checkLiveSubmission(receipt, current, operationKey);
      };
    },
    async changeChatView(row: LiveChatAgent, change: LiveChatViewChange, key: string) {
      const session = authorize();
      const current = requireGrant(row, change.action);
      const reply = await request(resource(current, AGENT_VIEW), undefined, {
        ...change, operation_key: key,
      });
      requireScope(session, row);
      return checkChatViewReceipt(reply, row, key);
    },
    async stop(row: LiveChatAgent, turn: LiveInboxTurn) {
      const current = requireGrant(row, "stop");
      const inbox = turn.inbox_id_decimal;
      if (turn.status !== "running" || turn.cancel_requested !== false ||
          !Number.isSafeInteger(turn.inbox_id) || turn.inbox_id <= 0 || inbox !== String(turn.inbox_id)) {
        throw new ApiError(409, "The live turn cannot be stopped.");
      }
      const reply = await request(resource(current, AGENT_CANCEL, new URLSearchParams(), { inbox_id: inbox }), undefined, {});
      return readLiveCancellation(reply, current, inbox);
    },
  };
}

function fileQuery(path: string, sourceItemId?: string, via?: readonly string[]): URLSearchParams {
  const query = new URLSearchParams({ path });
  if (sourceItemId !== undefined) query.set("source_item_id", sourceItemId);
  via?.forEach((step) => query.append("via", step));
  return query;
}

export type LiveChatClient = ReturnType<typeof createLiveChatClient>;

export function isChatQuote(value: unknown): value is ChatQuote {
  if (validateQuote(value)) return true;
  if (!record(value)) return false;
  if (!("source_agent_id" in value) || !isAgentUuid(value.source_agent_id)) return false;
  if (!("source_role" in value) || (value.source_role !== "user" && value.source_role !== "assistant")) return false;
  return "source_item_id" in value && typeof value.source_item_id === "string" &&
    "author" in value && typeof value.author === "string" &&
    "text" in value && typeof value.text === "string" && value.text.trim().length > 0 &&
    Array.from(value.text).length <= 4000;
}
