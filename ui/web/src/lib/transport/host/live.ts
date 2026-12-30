import {
  AGENT_ACTIVITY,
  AGENT_ATTACHMENT,
  AGENT_ATTACHMENT_DISCARD,
  AGENT_ATTACHMENT_PARTS,
  AGENT_CANCEL,
  AGENT_COMMANDS,
  AGENT_FILE_MEDIA,
  AGENT_FILES,
  AGENT_FORK,
  AGENT_INBOX,
  AGENT_LABEL,
  AGENT_NEST,
  AGENT_PREVIEW_TOKEN,
  AGENT_QUESTION_ANSWERS,
  AGENT_QUESTIONS,
  AGENT_STEPS,
  AGENT_STREAM,
  AGENT_TIMELINE,
  AGENT_VIEW,
  AGENT_WORKSPACE_DOCUMENT,
  CHAT_LIVE_AGENTS_STREAM,
  COMMANDS,
  PREVIEW_ROOT,
  USER_SEND_OPERATION_PREFIX,
} from "@/lib/contracts/constants-generated";
import { isAgentUuid, type WatchTarget, type AgentUuid, type AgentInspectStatistics, type AgentStepsSnapshot, type AnswerQuestions, type ChatQuote, type CommandItem, type ForkResultWire, type ForkSubmissionWire, type HostQuoteInput, type InboxDelivery, type InboxSubmissionWire, type LabelSubmissionWire, type QuestionSubmissionWire, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";

import { ApiError } from "../api-error";
import { fillRoute, record } from "./wire-values";
import { readLiveQuestions, readQuestionsChanged } from "./wire/live-question-wire";
import { parseAgentStepsSnapshot } from "./wire/live-steps-wire";
import type { LiveChatFrame } from "./live-stream";
import { attachmentFileBlob, readWorkspaceFile, readWorkspaceList, stageHostAttachment, type HostAttachmentUpload, type HostWorkspace } from "./host-files";
import { validateAgentInspectStatistics, validateAttachmentDiscarded, validateCommandsResponse, validateForkResult, validateForkSubmission, validateHostFileQuote, validateLabelResult, validateLabelSubmission, validateQuestionAnswerReceipt, validateQuote } from "./wire-validators-generated.cjs";
import {
  applyListFrame,
  checkLiveSubmission,
  readLiveCancellation,
  readTimelinePageV4,
  readLiveWorkspaceDocument,
  type AgentList,
  type AppliedAt,
  type LiveChatAgent,
} from "./live-wire";
import { createListFollower, LIST_IDLE_MS, readListStream, type ListSubscriber, type ListSubscription } from "./live-list";

import { checkChatViewReceipt } from "./wire/view-wire";

export type { HostAttachmentUpload, HostWorkspace } from "./host-files";
export type { LiveChatFrame } from "./live-stream";
export type { AppliedAt } from "./live-wire";
export type { ListChange, ListState, ListSubscriber, ListSubscription } from "./live-list";

function appliedAt(reply: unknown): AppliedAt {
  const applied = record(reply) ? reply.applied : undefined;
  if (!record(applied) || typeof applied.node !== "string" || !Number.isSafeInteger(applied.seq)) {
    throw new ApiError(502, "Invalid write receipt.");
  }
  return { node: applied.node, seq: Number(applied.seq) };
}

export const INBOX_REJECTED_BEFORE_ADMISSION = "rejected-before-admission";

interface LiveSession {
  roster: AgentList | null;
}

// meiva:note
// The one list failure that revokes what the session already holds. Any other (a timeout, a 5xx,
// a dropped connection) leaves the last rows and their action grants standing.
export function isSessionRefusal(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 401 || error.status === 403);
}

type Request = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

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
  const parameters = new URLSearchParams(query);
  // The serving Host asks the row's Host straight away.
  parameters.set("host", row.node);
  return `${path}?${parameters}`;
}

export function readLiveCommands(payload: unknown): CommandItem[] {
  if (!validateCommandsResponse(payload)) throw new ApiError(502, "Invalid command catalog.");
  return payload.commands;
}

type Stream = (path: string, signal: AbortSignal, emit: (frame: LiveChatFrame) => void, onActivity?: () => void) => Promise<void>;

type Open = (path: string, signal: AbortSignal) => Promise<Response>;

const SEND_TIMEOUT_MS = 30_000;

export function createLiveChatClient(authorize: () => LiveSession, request: Request, stream: Stream, open: Open) {
  const follower = createListFollower({
    current() {
      try {
        return authorize().roster;
      } catch {
        return null;
      }
    },
    async read(focus, signal, emit) {
      const session = authorize();
      const path = focus === null ? CHAT_LIVE_AGENTS_STREAM
        : `${CHAT_LIVE_AGENTS_STREAM}?${new URLSearchParams({ focus: String(focus) })}`;
      // A connection that never answers is given up like one that fell silent.
      const connect = new AbortController();
      const timer = setTimeout(() => connect.abort(new Error("The Agent list did not answer.")), LIST_IDLE_MS);
      try {
        const response = await open(path, AbortSignal.any([signal, connect.signal]));
        clearTimeout(timer);
        await readListStream(response, (event) => {
          if (authorize() !== session) throw new ApiError(409, "The live Chat session changed.");
          if (event.type === "roster") session.roster = applyListFrame(session.roster, event);
          emit(event);
        });
      } catch (error: unknown) {
        if (!signal.aborted && isSessionRefusal(error)) session.roster = null;
        throw error;
      } finally {
        clearTimeout(timer);
      }
    },
  });

  // A Host that cannot be reached, or has not answered yet, has no rows in the list: what is asked
  // of one of its Agents failed to get there, which is not a refusal.
  function requireReached(session: LiveSession, row: LiveChatAgent) {
    const list = session.roster;
    if (list && !list.agents.some(({ agent }) => agent === row.agent) &&
        (list.unavailableHosts.includes(row.node) || list.pendingHosts.includes(row.node))) {
      throw new ApiError(503, "The agent's Host is unreachable.");
    }
  }

  function requireRow(row: LiveChatAgent) {
    requireReached(authorize(), row);
    const current = authorize().roster?.agents.find(({ agent }) => agent === row.agent);
    if (!current || !sameGrant(current, row)) throw new ApiError(403, "The live Chat action is unavailable.");
    return current;
  }

  function requireGrant(row: LiveChatAgent, action: keyof LiveChatAgent["capabilities"]) {
    const current = requireRow(row);
    if (!current.capabilities[action]) throw new ApiError(403, "The live Chat action is unavailable.");
    return current;
  }

  function requireScope(session: LiveSession, row: LiveChatAgent) {
    requireReached(session, row);
    const current = session.roster?.agents.find(({ agent }) => agent === row.agent);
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
        list: async (path, signal, sourceItemId, via) => {
          const query = path || sourceItemId !== undefined || (via && via.length > 0)
            ? fileQuery(path ?? "", sourceItemId, via)
            : new URLSearchParams();
          return readWorkspaceList(await scopedFileRequest(row, "workspace_files")(
            AGENT_FILES, signal, undefined, query, { mode: "list" },
          ));
        },
        content: async (path, signal, sourceItemId, via) => readWorkspaceFile(await scopedFileRequest(row, "workspace_files")(
          AGENT_FILES, signal, undefined, fileQuery(path, sourceItemId, via), { mode: "content" },
        )),
        preview: async (path, signal, sourceItemId, via) => {
          const reply = await scopedFileRequest(row, "workspace_files")(
            AGENT_PREVIEW_TOKEN, signal, { path, source_item_id: sourceItemId, via },
          );
          if (!record(reply) || typeof reply.token !== "string" || !/^[\w-]+$/.test(reply.token) ||
              typeof reply.url !== "string" || !reply.url.startsWith(`${PREVIEW_ROOT}/${reply.token}/`) ||
              typeof reply.base_path !== "string" || (reply.base_path && !reply.base_path.startsWith("/"))) {
            throw new ApiError(502, "Invalid HTML preview.");
          }
          return { url: reply.url, basePath: reply.base_path };
        },
        url: (path, sourceItemId, via) => resource(row, AGENT_FILE_MEDIA, fileQuery(path, sourceItemId, via)),
      };
    },
    attachmentUploads(row: LiveChatAgent, digest: Pick<SubtleCrypto, "digest">): HostAttachmentUpload {
      return {
        stage: (file, progress, signal, attachmentId) => {
          const scoped = scopedFileRequest(row, "attachments");
          return stageHostAttachment(
            (id, body, partSignal) => scoped(AGENT_ATTACHMENT_PARTS, partSignal, body, new URLSearchParams(), { attachment: encodeURIComponent(id) }),
            digest, file, progress, signal, attachmentId,
          );
        },
        discard: async (id) => {
          const reply = await scopedFileRequest(row, "attachments")(AGENT_ATTACHMENT_DISCARD, undefined, {}, new URLSearchParams(), { attachment: encodeURIComponent(id) });
          if (!validateAttachmentDiscarded(reply)) throw new ApiError(502, "Invalid attachment discard receipt.");
        },
      };
    },
    readAttachment(row: LiveChatAgent, id: string, signal: AbortSignal) {
      const scoped = scopedFileRequest(row, "attachments");
      return attachmentFileBlob((offset) => scoped(AGENT_ATTACHMENT, signal, undefined,
        new URLSearchParams({ offset: String(offset) }), { attachment: encodeURIComponent(id) }));
    },
    /** The held Agent list: pushed while a subscriber wants it open. */
    followList: (subscriber: ListSubscriber): ListSubscription => follower.follow(subscriber),
    retryList: (): void => follower.retry(),
    async timeline(
      row: LiveChatAgent,
      options: { beforeSeq?: string; afterSeq?: string; limit?: number },
      signal: AbortSignal,
    ) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams({ limit: String(options.limit ?? 128) });
      if (options.beforeSeq !== undefined) query.set("before_seq", options.beforeSeq);
      if (options.afterSeq !== undefined) query.set("after_seq", options.afterSeq);
      const payload = await request(resource(row, AGENT_TIMELINE, query), signal);
      requireScope(session, row);
      return readTimelinePageV4(payload);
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
    async steps(row: LiveChatAgent, signal?: AbortSignal): Promise<AgentStepsSnapshot> {
      const session = authorize();
      requireScope(session, row);
      const payload = await request(resource(row, AGENT_STEPS), signal);
      requireScope(session, row);
      return parseAgentStepsSnapshot(payload);
    },
    async answerQuestions(row: LiveChatAgent, answers: AnswerQuestions, key: string) {
      const session = authorize();
      requireRow(row);
      const operationKey = `${USER_SEND_OPERATION_PREFIX}${key}`;
      const body: QuestionSubmissionWire = { operation_key: operationKey, answers };
      const reply = await request(resource(row, AGENT_QUESTION_ANSWERS), undefined, body);
      requireScope(session, row);
      if (record(reply) && reply.code === "questions_changed") {
        return { kind: "changed", open: readQuestionsChanged(reply) } as const;
      }
      if (!validateQuestionAnswerReceipt(reply) || reply.agent !== row.agent ||
          reply.operation_key !== operationKey) {
        throw new ApiError(502, "Invalid question response receipt.");
      }
      return { kind: "settled", applied: appliedAt(reply) } as const;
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
      requireRow(row);
      const query = new URLSearchParams();
      if (hours !== null) query.set("hours", String(hours));
      const payload = await request(resource(row, AGENT_ACTIVITY, query), signal);
      requireScope(session, row);
      if (!validateAgentInspectStatistics(payload)) {
        throw new ApiError(502, "Invalid agent activity statistics response.");
      }
      return payload;
    },
    async watch(
      row: LiveChatAgent,
      signal: AbortSignal,
      emit: (frame: LiveChatFrame) => void,
      onActivity?: () => void,
      afterRev?: string,
      files: readonly WatchTarget[] = [],
    ) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams();
      if (afterRev !== undefined) query.set("after_rev", afterRev);
      files.forEach((file) => query.append("watch", JSON.stringify(file)));
      const url = resource(row, AGENT_STREAM, query);
      await stream(url, signal, (frame) => {
        if (signal.aborted) return;
        requireScope(session, row);
        emit(frame);
      }, onActivity);
    },
    prepareSubmit(row: LiveChatAgent) {
      const session = authorize();
      requireRow(row);
      return async (operationKey: string, content: string, quote?: HostQuoteInput, attachments: readonly string[] = [], delivery?: InboxDelivery) => {
        if (authorize() !== session) throw new ApiError(403, "The live Chat session changed.");
        const current = requireRow(row);
        if (attachments.length > 0) requireGrant(row, "attachments");
        const body: InboxSubmissionWire = {
          operation_key: operationKey, content, delivery, quote,
          ...(attachments.length > 0 ? { attachment_ids: [...attachments] } : {}),
        };
        // Sends go out one after another, so one that never answers would hold up all later ones.
        const receipt = await request(resource(current, AGENT_INBOX), AbortSignal.timeout(SEND_TIMEOUT_MS), body);
        return checkLiveSubmission(receipt, current, operationKey);
      };
    },
    async changeChatView(row: LiveChatAgent, change: LiveChatViewChange) {
      const session = authorize();
      const current = requireRow(row);
      const reply = await request(resource(current, AGENT_VIEW), undefined, change);
      requireScope(session, row);
      return { view: checkChatViewReceipt(reply, row), applied: appliedAt(reply) };
    },
    async setLabel(row: LiveChatAgent, label: string): Promise<{ label: string | null; applied: AppliedAt }> {
      const session = authorize();
      requireScope(session, row);
      const body: LabelSubmissionWire = { label };
      if (!validateLabelSubmission(body)) {
        throw new ApiError(422, "Invalid agent label.");
      }
      const reply = await request(resource(row, AGENT_LABEL), undefined, body);
      requireScope(session, row);
      if (!validateLabelResult(reply) || reply.agent !== row.agent) {
        throw new ApiError(502, "Invalid agent label receipt.");
      }
      return { label: reply.label, applied: appliedAt(reply) };
    },
    /** Nest an Agent under another, or with null put it back where it was born. */
    async nest(row: LiveChatAgent, nestedUnder: AgentUuid | null): Promise<AppliedAt> {
      const session = authorize();
      requireScope(session, row);
      const reply = await request(resource(row, AGENT_NEST), undefined, { nested_under: nestedUnder });
      requireScope(session, row);
      if (!record(reply) || !("agent" in reply) || reply.agent !== row.agent) {
        throw new ApiError(502, "Invalid agent nesting receipt.");
      }
      return appliedAt(reply);
    },
    /** Fork an Agent immediately when idle, or schedule it for turn end when running. */
    async fork(row: LiveChatAgent, options: { label?: string; prompt?: string }): Promise<ForkResultWire> {
      const session = authorize();
      requireScope(session, row);
      const body: ForkSubmissionWire = {
        label: options.label ?? "",
        ...(options.prompt !== undefined && options.prompt.length > 0 ? { prompt: options.prompt } : {}),
      };
      if (!validateForkSubmission(body)) {
        throw new ApiError(422, "Invalid fork request.");
      }
      const reply = await request(resource(row, AGENT_FORK), undefined, body);
      requireScope(session, row);
      if (!validateForkResult(reply) || reply.fork_source_agent !== row.agent) {
        throw new ApiError(502, "Invalid agent fork receipt.");
      }
      return reply;
    },
    async stop(row: LiveChatAgent, turnId: string) {
      const current = requireGrant(row, "stop");
      const reply = await request(resource(current, AGENT_CANCEL, new URLSearchParams(), { turn_id: turnId }), undefined, {});
      return readLiveCancellation(reply, current, turnId);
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

function orderedLineRange(value: string): boolean {
  const match = /^L([1-9]\d*)(?:-L([1-9]\d*))?$/.exec(value);
  if (!match) return false;
  return !match[2] || Number(match[2]) >= Number(match[1]);
}

function nonblankSingleLine(value: string): boolean {
  return value.trim().length > 0 && !value.includes("\0") && !value.includes("\r") && !value.includes("\n");
}

export function isChatQuote(value: unknown): value is ChatQuote {
  if (validateQuote(value)) return true;
  if (!record(value)) return false;
  if (!("source_agent_id" in value) || !isAgentUuid(value.source_agent_id)) return false;
  if ("kind" in value) {
    if (value.kind !== "file") return false;
    const { source_agent_id: _agent, ...wire } = value;
    if (!validateHostFileQuote(wire)) return false;
    if (!nonblankSingleLine(wire.path) || wire.text.trim().length === 0 || Array.from(wire.text).length > 4000) return false;
    if (wire.line_range != null && !orderedLineRange(wire.line_range)) return false;
    if (wire.via != null && !wire.via.every(nonblankSingleLine)) return false;
    return true;
  }
  if (!("source_role" in value) || (value.source_role !== "user" && value.source_role !== "assistant")) return false;
  return "source_item_id" in value && typeof value.source_item_id === "string" &&
    "author" in value && typeof value.author === "string" &&
    "text" in value && typeof value.text === "string" && value.text.trim().length > 0 &&
    Array.from(value.text).length <= 4000;
}
