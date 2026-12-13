import type { FrozenChatRoster, FrozenChatTimelineOptions, FrozenChatTimelinePage, RuntimeTimelinePage } from "../../contracts/types";
import type { HttpTransport } from "../transport";

import { createApi, type Api } from "../gateway/api-factory";
import { frozenAgentRow, frozenId, readFrozenRoster, readFrozenTimeline } from "./wire";
import { createHttp } from "../gateway/http";
import { ApiError } from "../gateway/plans";

type RuntimeTimelineSelector = Parameters<Api["getRuntimeTimeline"]>[1];

export type FrozenChatTimelineAdapter = (page: FrozenChatTimelinePage, options: FrozenChatTimelineOptions) => RuntimeTimelinePage;

const CHAT = "/api/node/chat/agents";

interface FrozenSession {
  readonly bearer: string;
  readonly roster: FrozenChatRoster;
  readonly heads: Map<number, string>;
}

function missingAction(): ApiError {
  return new ApiError(405, "This action is unavailable in the archived conversation.");
}

async function readSigned(transport: HttpTransport, path: string, bearer: string, signal?: AbortSignal): Promise<unknown> {
  const response = await transport.fetch(path, {
    method: "GET", signal, headers: { Authorization: `Bearer ${bearer}` },
    cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
  });
  if (!response.ok) throw new ApiError(response.status, "The node could not verify the Chat request.");
  return response.json();
}

function timelineRequest(selector?: RuntimeTimelineSelector) {
  if (selector && "after_seq" in selector) {
    return { direction: "forward" as const, cursor: selector.after_seq, throughSeq: selector.through_seq };
  }
  if (selector && "before_seq" in selector) {
    return { direction: "older" as const, cursor: selector.before_seq };
  }
  if (selector && ("around_seq" in selector || "fence_after_seq" in selector)) throw missingAction();
  return { direction: "tail" as const, cursor: "0" };
}

export function createFrozenChatApi(transport: HttpTransport, adapt: FrozenChatTimelineAdapter, sessionInvalid: () => void): Api {
  let session: FrozenSession | null = null;
  let sessionRevision = 0;
  const closedApi = createApi(createHttp({
    ...transport,
    fetch: () => Promise.reject(missingAction()),
    openUpload: () => { throw missingAction(); },
  }, "", { reportSlow: () => undefined }));

  function authorized(): FrozenSession {
    if (session === null) throw new ApiError(401, "Sign in to view these conversations.");
    return session;
  }

  function row(id: number) {
    if (!Number.isSafeInteger(id) || id <= 0) throw new ApiError(404, "Unknown agent.");
    const found = authorized().roster.agents.find(({ alias }) => alias === String(id));
    if (found === undefined) throw new ApiError(404, "Unknown agent.");
    return frozenAgentRow(found);
  }

  async function fetchTimeline(agentId: number, order: "asc" | "desc", cursor: string, signal?: AbortSignal) {
    const current = authorized();
    row(agentId);
    const query = new URLSearchParams({ order, after_id: cursor });
    const payload = await readSigned(transport, `${CHAT}/${agentId}/timeline?${query}`, current.bearer, signal).catch((error: unknown) => {
      if (session === current && error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        session = null;
        sessionInvalid();
      }
      throw error;
    });
    if (session !== current) throw new DOMException("Chat session changed", "AbortError");
    return readFrozenTimeline(payload);
  }

  return {
    ...closedApi,
    async login(_username, password) {
      if (password.length === 0) throw new ApiError(401, "Invalid credentials.");
      const revision = ++sessionRevision;
      const roster = readFrozenRoster(await readSigned(transport, CHAT, password));
      if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
      session = { bearer: password, roster, heads: new Map() };
      return { ok: true };
    },
    logout() {
      sessionRevision += 1;
      session = null;
      return Promise.resolve({ ok: true });
    },
    checkAuth() { return Promise.resolve({ authenticated: session !== null }); },
    getAgentRoster() {
      return Promise.resolve({ agents: authorized().roster.agents.map(frozenAgentRow), ancestors: [] });
    },
    getAgent(id) { return Promise.resolve(row(id)); },
    listAgents({ query, beforeId, limit, displayToUser } = {}) {
      const search = query?.trim().toLowerCase() ?? "";
      const rows = displayToUser === false ? [] : authorized().roster.agents
        .filter(({ alias, label, owner, original_machine }) => (beforeId === undefined || Number(alias) < beforeId) &&
          [alias, label, original_machine ?? owner].some((value) => value?.toLowerCase().includes(search)))
        .map(frozenAgentRow).sort((left, right) => right.agent_id - left.agent_id);
      const agents = rows.slice(0, limit ?? rows.length);
      return Promise.resolve({ agents, next_cursor: agents.length < rows.length ? (agents.at(-1)?.agent_id ?? null) : null });
    },
    async getRuntimeTimeline(agentId, selector, signal) {
      const current = authorized();
      const { direction, cursor, throughSeq } = timelineRequest(selector);
      if (!(cursor === "0" || frozenId(cursor))) throw new ApiError(422, "Invalid conversation cursor.");
      if (direction !== "tail" && !current.heads.has(agentId)) {
        const tail = await fetchTimeline(agentId, "desc", "0", signal);
        current.heads.set(agentId, tail.entries[0]?.id ?? "0");
      }
      const page = await fetchTimeline(agentId, direction === "forward" ? "asc" : "desc", cursor, signal);
      if (direction === "tail") current.heads.set(agentId, page.entries[0]?.id ?? "0");
      return adapt(page, { agentId, snapshotAt: current.roster.snapshot_at, direction,
        headSeq: current.heads.get(agentId), afterSeq: direction === "forward" ? cursor : undefined, throughSeq });
    },
  };
}
