import type { AgentUuid, AnswerQuestions, LiveChatViewChange, LiveWorkspaceDocumentKind, OwnerQuoteInput } from "@/lib/contracts/types";

import { ApiError } from "../gateway/plans";
import { record } from "./wire-values";
import { readLiveQuestions } from "./live-question-wire";
import type { LiveChatFrame } from "./live-stream";
import { ownerFileBlob, readWorkspaceFile, readWorkspaceList, stageOwnerAttachment, type OwnerAttachmentUpload, type OwnerWorkspace } from "./owner-files";
import {
  checkLiveSubmission,
  readLiveCancellation,
  readEarlierChatTimeline,
  readLiveRosterResult,
  readLiveTimeline,
  readLiveWorkspaceDocument,
  type LiveChatAgent,
  type LiveTurn,
} from "./live-wire";

import { checkChatViewReceipt } from "./view-wire";

export type { OwnerAttachmentUpload, OwnerWorkspace } from "./owner-files";
export type { LiveChatFrame } from "./live-stream";

export const LIVE_ROSTER = "/api/node/chat/live/agents";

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

function sameGrant(left: LiveChatAgent, right: LiveChatAgent): boolean {
  return left.node === right.node && left.generation === right.generation &&
    left.harness === right.harness && left.alias === right.alias;
}

function resource(row: LiveChatAgent, path: string, query = new URLSearchParams()): string {
  const parameters = query.size === 0 ? "" : `?${query}`;
  return `/api/node/agents/${row.agent}/${path}${parameters}`;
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
    return async (path: string, signal?: AbortSignal, body?: unknown, query = new URLSearchParams()) => {
      requireScope(session, row);
      requireGrant(row, action);
      query.set("generation", String(row.generation));
      const result = await request(resource(row, path, query), signal, body);
      requireScope(session, row);
      requireGrant(row, action);
      return result;
    };
  }

  return {
    workspace(row: LiveChatAgent): OwnerWorkspace {
      return {
        list: async (path, signal) => readWorkspaceList(await scopedFileRequest(row, "workspace_files")(
          "files/list", signal, undefined, new URLSearchParams(path ? { path } : {}),
        )),
        content: async (path, signal, sourceItemId, via) => readWorkspaceFile(await scopedFileRequest(row, "workspace_files")(
          "files/content", signal, undefined, fileQuery(path, sourceItemId, via),
        ), sourceItemId !== undefined),
        file: (path, signal, sourceItemId, via) => {
          const scoped = scopedFileRequest(row, "workspace_files");
          return ownerFileBlob((offset, version) => {
            const query = fileQuery(path, sourceItemId, via);
            query.set("offset", String(offset));
            if (version !== undefined) query.set("version", version);
            return scoped("files/raw", signal, undefined, query);
          });
        },
      };
    },
    attachmentUploads(row: LiveChatAgent, digest: Pick<SubtleCrypto, "digest">): OwnerAttachmentUpload {
      return {
        stage: (file, progress, signal) => stageOwnerAttachment(scopedFileRequest(row, "attachments"), digest, file, progress, signal),
        discard: async (id) => { await scopedFileRequest(row, "attachments")(`attachments/${encodeURIComponent(id)}/discard`, undefined, {}); },
      };
    },
    readAttachment(row: LiveChatAgent, id: string, signal: AbortSignal) {
      const scoped = scopedFileRequest(row, "attachments");
      return ownerFileBlob((offset) => scoped(`attachments/${encodeURIComponent(id)}`, signal, undefined,
        new URLSearchParams({ offset: String(offset) })));
    },
    hasIncompleteNodes(): boolean {
      try {
        return incompleteSessions.has(authorize());
      } catch {
        return false;
      }
    },
    async roster(signal: AbortSignal) {
      const session = authorize();
      try {
        const { agents: rows, incompleteNodes } = readLiveRosterResult(await request(LIVE_ROSTER, signal));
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
    async timeline(agent: AgentUuid, before: number | null, signal: AbortSignal, expected?: LiveChatAgent, prior?: "latest") {
      const session = authorize();
      const row = session.liveAgents.get(agent);
      if (!row) throw new ApiError(404, "Unknown live Chat agent.");
      if (expected && !sameGrant(row, expected)) throw new ApiError(409, "The live Chat scope changed.");
      if (before !== null && (!Number.isSafeInteger(before) || before <= 0)) {
        throw new ApiError(422, "Invalid live Chat cursor.");
      }
      const query = new URLSearchParams({ order: "desc", limit: "32" });
      if (before !== null) query.set("before_id", String(before));
      query.set("generation", String(row.generation));
      if (prior !== undefined) query.set("before_prior_id", prior);
      const payload = await request(resource(row, "timeline", query), signal);
      const signedIn = authorize();
      const current = signedIn.liveAgents.get(agent);
      if (signedIn !== session || !current || !sameGrant(current, row)) {
        throw new ApiError(409, "The live Chat scope changed.");
      }
      const page = readLiveTimeline(payload, before);
      if (page.entries.some(({ generation }) => generation !== row.generation)) {
        throw new ApiError(409, "The live Chat scope changed.");
      }
      return page;
    },
    async earlierTimeline(row: LiveChatAgent, before: string, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams({
        order: "desc", generation: String(row.generation), before_prior_id: before,
      });
      const payload = await request(resource(row, "timeline", query), signal);
      requireScope(session, row);
      return readEarlierChatTimeline(payload, before);
    },
    async questions(row: LiveChatAgent, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams({ generation: String(row.generation) });
      const payload = await request(resource(row, "questions", query), signal);
      requireScope(session, row);
      return readLiveQuestions(payload);
    },
    async answerQuestions(row: LiveChatAgent, answers: AnswerQuestions, key: string) {
      const session = authorize();
      requireGrant(row, "submit");
      const operationKey = `node-send-v2:${key}`;
      const query = new URLSearchParams({ generation: String(row.generation) });
      const reply = await request(resource(row, "questions/answers", query), undefined, {
          operation_key: operationKey, answers,
      });
      requireScope(session, row);
      if (record(reply) && reply.code === "questions_changed") {
        return { kind: "changed", open: readLiveQuestions(reply) } as const;
      }
      if (!record(reply) || reply.agent !== row.agent || reply.generation !== row.generation ||
          reply.operation_key !== operationKey || typeof reply.inbox_id !== "number" ||
          !Number.isSafeInteger(reply.inbox_id) || reply.inbox_id < 1) {
        throw new ApiError(502, "Invalid question response receipt.");
      }
      return { kind: "settled" } as const;
    },
    async workspaceDocument(row: LiveChatAgent, kind: LiveWorkspaceDocumentKind, signal: AbortSignal) {
      const session = authorize();
      requireScope(session, row);
      const query = new URLSearchParams({ generation: String(row.generation) });
      const payload = await request(resource(row, `workspace/${kind}`, query), signal);
      requireScope(session, row);
      return readLiveWorkspaceDocument(payload);
    },
    async watch(row: LiveChatAgent, signal: AbortSignal, emit: (frame: LiveChatFrame) => void) {
      const session = authorize();
      requireScope(session, row);
      const url = resource(row, "stream", new URLSearchParams({ generation: String(row.generation) }));
      await stream(url, signal, (frame) => {
        if (signal.aborted) return;
        requireScope(session, row);
        emit(frame);
      });
    },
    prepareSubmit(row: LiveChatAgent) {
      const session = authorize();
      requireGrant(row, "submit");
      return async (operationKey: string, content: string, quote?: OwnerQuoteInput, attachments: readonly string[] = []) => {
        if (authorize() !== session) throw new ApiError(403, "The live Chat session changed.");
        const current = requireGrant(row, "submit");
        if (attachments.length > 0) requireGrant(row, "attachments");
        const receipt = await request(resource(current, "inbox", new URLSearchParams({ generation: String(current.generation) })), undefined, {
          operation_key: operationKey, content, ...(quote ? { quote } : {}), ...(attachments.length > 0 ? { attachment_ids: attachments } : {}),
        });
        return checkLiveSubmission(receipt, current, operationKey);
      };
    },
    async changeChatView(row: LiveChatAgent, change: LiveChatViewChange, key: string) {
      const session = authorize();
      const current = requireGrant(row, change.action);
      const query = new URLSearchParams({ generation: String(current.generation) });
      const reply = await request(resource(current, "view", query), undefined, {
        ...change, operation_key: key,
      });
      requireScope(session, row);
      checkChatViewReceipt(reply, row, key);
    },
    async stop(row: LiveChatAgent, turn: LiveTurn) {
      const current = requireGrant(row, "stop");
      const inbox = turn.inbox_id_decimal;
      if (turn.status !== "running" || turn.cancel_requested !== false || turn.generation !== current.generation ||
          !Number.isSafeInteger(turn.inbox_id) || turn.inbox_id <= 0 || inbox !== String(turn.inbox_id)) {
        throw new ApiError(409, "The live turn cannot be stopped.");
      }
      const query = new URLSearchParams({ generation: String(current.generation) });
      const reply = await request(resource(current, `turns/${inbox}/cancel`, query), undefined, {
        generation: current.generation,
      });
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
