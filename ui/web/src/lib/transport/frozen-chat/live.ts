import type { AgentUuid, FrozenChatRoster, LiveChatViewChange, LiveWorkspaceDocumentKind } from "@/lib/contracts/types";

import { ApiError } from "../gateway/plans";
import type { LiveChatFrame } from "./live-stream";
import {
  checkLiveSubmission,
  readLiveCancellation,
  readEarlierChatTimeline,
  readLiveRoster,
  readLiveTimeline,
  readLiveWorkspaceDocument,
  type LiveChatAgent,
  type LiveTurn,
} from "./live-wire";

import { checkChatViewReceipt } from "./view-wire";

export type { LiveChatFrame } from "./live-stream";

export const LIVE_ROSTER = "/api/node/chat/live/agents";

export const INBOX_REJECTED_BEFORE_ADMISSION = "rejected-before-admission";

interface LiveSession {
  readonly roster: FrozenChatRoster | null;
  liveAgents: ReadonlyMap<AgentUuid, LiveChatAgent>;
}

type Request = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

function consistentWithArchive(row: LiveChatAgent, roster: FrozenChatRoster | null): boolean {
  return roster === null || roster.agents.every(({ agent, alias }) =>
    (agent === row.agent) === (alias === row.alias));
}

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

  return {
    async roster(signal: AbortSignal) {
      const session = authorize();
      try {
        const rows = readLiveRoster(await request(LIVE_ROSTER, signal)).filter((row) => consistentWithArchive(row, session.roster));
        session.liveAgents = new Map(rows.map((row) => [row.agent, row]));
        return rows;
      } catch (error: unknown) {
        if (signal.aborted) throw error;
        session.liveAgents = new Map();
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
      return async (operationKey: string, content: string) => {
        if (authorize() !== session) throw new ApiError(403, "The live Chat session changed.");
        const current = requireGrant(row, "submit");
        const receipt = await request(resource(current, "inbox", new URLSearchParams({ generation: String(current.generation) })), undefined, {
          operation_key: operationKey, content,
        });
        checkLiveSubmission(receipt, current, operationKey);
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

export type LiveChatClient = ReturnType<typeof createLiveChatClient>;
