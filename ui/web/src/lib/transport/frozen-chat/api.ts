import type { AgentUuid, FrozenChatAgent, FrozenChatRoster, FrozenChatTimelineOptions, FrozenChatTimelinePage, RuntimeTimelinePage } from "../../contracts/types";
import type { HttpTransport } from "../transport";

import { createApi, type Api, type FrozenInspectorReader } from "../gateway/api-factory";
import { frozenAgentRow, frozenId, readFrozenRoster, readFrozenTimeline } from "./wire";
import { createHttp } from "../gateway/http";
import { frozenContextUnavailable, readFrozenContext, readFrozenInspector, type FrozenContextKind } from "./context";
import { ApiError } from "../gateway/plans";
import { readNodeBalances, readNodeUsage, readNodeStatus } from "./status";

import { createLiveChatClient, INBOX_REJECTED_BEFORE_ADMISSION, LIVE_ROSTER, type LiveChatClient } from "./live";
import { readLiveChatStream, type LiveChatFrame } from "./live-stream";
import type { LiveChatAgent } from "./live-wire";

type RuntimeTimelineSelector = Parameters<Api["getRuntimeTimeline"]>[1];

export type FrozenChatTimelineAdapter = (page: FrozenChatTimelinePage, options: FrozenChatTimelineOptions) => RuntimeTimelinePage;

const CHAT = "/api/node/chat/agents";
const STATUS = "/api/node/status";
const AUTH = "/api/node/auth";
const BROWSER_ORIGIN = "X-Meiva-Browser-Origin";
const LIVE_ROSTER_TIMEOUT_MS = 12_000;
export const FROZEN_CHAT_CHANGED_MESSAGE = "Frozen Chat changed. Reload the Chat history.";

interface FrozenSession {
  readonly origin: string;
  readonly roster: FrozenChatRoster | null;
  readonly heads: Map<number, string>;
  liveAgents: ReadonlyMap<AgentUuid, LiveChatAgent>;
}

function missingAction(): ApiError {
  return new ApiError(405, "This action is unavailable in the archived conversation.");
}

function rosterReadSignal(signal?: AbortSignal): AbortSignal {
  const timeout = AbortSignal.timeout(LIVE_ROSTER_TIMEOUT_MS);
  return signal === undefined ? timeout : AbortSignal.any([signal, timeout]);
}

async function readSigned(transport: HttpTransport, path: string, origin: string, signal?: AbortSignal, body?: unknown, login?: string): Promise<unknown> {
  const response = await transport.fetch(path, {
    method: body === undefined ? "GET" : "POST", signal, headers: {
      [BROWSER_ORIGIN]: origin, ...(login === undefined ? {} : { Authorization: `Bearer ${login}` }),
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
  });
  const issue: unknown = response.ok ? null : await response.json().catch(() => null);
  if (response.status === 409) {
    if (typeof issue === "object" && issue !== null && "detail" in issue && issue.detail === FROZEN_CHAT_CHANGED_MESSAGE) {
      throw new ApiError(409, FROZEN_CHAT_CHANGED_MESSAGE);
    }
    if (body !== undefined && /\/questions\/answers\?generation=[0-9]+$/.test(path) &&
        typeof issue === "object" && issue !== null && "code" in issue && issue.code === "questions_changed") {
      return issue;
    }
    if (body !== undefined && /\/inbox\?generation=[0-9]+$/.test(path) &&
        typeof issue === "object" && issue !== null && "code" in issue && issue.code === "quote_unavailable") {
      throw new ApiError(409, "The quoted message is unavailable.", issue);
    }
  }
  if (!response.ok) {
    const proven = body !== undefined && response.status === 422 &&
      response.headers.get("X-Meiva-Inbox-Disposition") === INBOX_REJECTED_BEFORE_ADMISSION;
    const details = typeof issue === "object" && issue !== null && !Array.isArray(issue) ? issue : undefined;
    const code = details && "code" in details ? details.code : undefined;
    const files = /\/files\/(?:list|content|raw)\?/.test(path);
    const message = code === "file_is_directory" ? "Directories cannot be opened as a file." :
      code === "file_outside_scope" ? "This file is outside the permitted access scope." :
      code === "file_source_unavailable" ? "The source of this file link is unavailable." :
      code === "file_changed" ? "The file changed while it was being read. Try again." :
      code === "request_verification_failed" ? "The node could not verify the Chat request." :
      response.status === 401 ? "Sign in to view these conversations." :
      response.status === 403 ? (files ? "This file is outside the permitted access scope." : "This Chat request is not permitted.") :
      response.status === 404 ? (files ? "File not found." : "The requested Chat resource is unavailable.") :
      response.status === 409 ? "The agent's placement changed. Refresh the conversation and try again." :
      response.status === 503 ? "The agent's host is temporarily unreachable." :
      response.status === 400 || response.status === 422 ? "The Chat request contains invalid data." :
      "The node could not complete the Chat request.";
    throw new ApiError(response.status, message, proven ? { code: INBOX_REJECTED_BEFORE_ADMISSION } : typeof code === "string" ? { code } : undefined);
  }
  return response.json();
}

async function authenticateArchive(transport: HttpTransport, origin: string) {
  try {
    return readFrozenRoster(await readSigned(transport, CHAT, origin));
  } catch (error: unknown) {
    if (error instanceof ApiError && [403, 404, 405, 503].includes(error.status)) return null;
    throw error;
  }
}

function timelineRequest(selector?: RuntimeTimelineSelector) {
  if (selector && "after_seq" in selector) {
    return { direction: "forward" as const, cursor: selector.after_seq, throughSeq: selector.through_seq };
  }
  if (selector && "before_seq" in selector) {
    return { direction: "older" as const, cursor: selector.before_seq };
  }
  if (selector && "around_seq" in selector) {
    return { direction: "around" as const, cursor: selector.around_seq };
  }
  if (selector && "fence_after_seq" in selector) throw missingAction();
  return { direction: "tail" as const, cursor: "0" };
}

export function createFrozenChatApi(transport: HttpTransport, adapt: FrozenChatTimelineAdapter, sessionInvalid: () => void, archiveEnabled = true, browserOrigin: () => string = () => ""): Api & { readonly liveChat: LiveChatClient; readonly frozenInspector: FrozenInspectorReader; readonly nodeStatus: NonNullable<Api["nodeStatus"]> } {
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

  async function requestLive(path: string, signal?: AbortSignal, body?: unknown) {
    const current = authorized();
    const requestSignal = path === LIVE_ROSTER ? rosterReadSignal(signal) : signal;
    const payload = await readSigned(transport, path, current.origin, requestSignal, body).catch((error: unknown) => {
      if (session === current && error instanceof ApiError && error.status === 401) {
        session = null;
        sessionInvalid();
      }
      throw error;
    });
    if (session !== current || signal?.aborted) throw new DOMException("Chat request expired", "AbortError");
    requestSignal?.throwIfAborted();
    return payload;
  }

  async function watchLive(path: string, signal: AbortSignal, emit: (frame: LiveChatFrame) => void) {
    const current = authorized();
    const response = await transport.fetch(path, {
      method: "GET", signal, headers: { [BROWSER_ORIGIN]: current.origin },
      cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
    });
    if (response.status === 401 && session === current) {
      session = null;
      sessionInvalid();
    }
    await readLiveChatStream(response, emit);
  }

  const liveChat = createLiveChatClient(authorized, requestLive, watchLive);

  function findSignedAgent(current: FrozenSession | null, id: number) {
    if (!Number.isSafeInteger(id) || id <= 0) return undefined;
    return current?.roster?.agents.find(({ alias }) => alias === String(id));
  }

  function signedAgent(current: FrozenSession, id: number) {
    const found = findSignedAgent(current, id);
    if (found === undefined) throw new ApiError(404, "Unknown agent.");
    return found;
  }

  function row(id: number) {
    return frozenAgentRow(signedAgent(authorized(), id));
  }

  async function fetchTimeline(agentId: number, order: "asc" | "desc", cursor: string, signal?: AbortSignal) {
    const current = authorized();
    row(agentId);
    const query = new URLSearchParams({ order, after_id: cursor });
    if (current.roster?.manifest_sha256 !== undefined) query.set("manifest_sha256", current.roster.manifest_sha256);
    const payload = await readSigned(transport, `${CHAT}/${agentId}/timeline?${query}`, current.origin, signal).catch((error: unknown) => {
      if (session === current && error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        session = null;
        sessionInvalid();
      }
      throw error;
    });
    if (session !== current) throw new DOMException("Chat session changed", "AbortError");
    return readFrozenTimeline(payload);
  }

  async function fetchContext<T>(
    agentId: number, kind: FrozenContextKind,
    decode: (payload: unknown, agent: FrozenChatAgent, pin: string, snapshotAt: string) => T, signal?: AbortSignal,
  ): Promise<T> {
    const current = authorized();
    const agent = signedAgent(current, agentId);
    const roster = current.roster;
    const pin = roster?.manifest_sha256;
    if (roster === null || pin === undefined) throw frozenContextUnavailable();
    const query = new URLSearchParams({ manifest_sha256: pin });
    const payload = await readSigned(transport, `${CHAT}/${agentId}/context/${kind}?${query}`, current.origin, signal)
      .catch((error: unknown) => {
        if (session === current && error instanceof ApiError && error.status === 401) {
          session = null;
          sessionInvalid();
        }
        if (error instanceof ApiError && [403, 404, 405, 503].includes(error.status)) {
          throw frozenContextUnavailable(error.status, error.status === 503);
        }
        throw error;
      });
    if (session !== current || signal?.aborted) throw new DOMException("Chat request expired", "AbortError");
    return decode(payload, agent, pin, roster.snapshot_at);
  }

  async function fetchStatus(path: string, current: FrozenSession, signal?: AbortSignal) {
    const payload = await readSigned(transport, path, current.origin, signal).catch((error: unknown) => {
      if (session === current && error instanceof ApiError && error.status === 401) {
        session = null;
        sessionInvalid();
      }
      throw error;
    });
    if (session !== current || signal?.aborted) throw new DOMException("Status request expired", "AbortError");
    return payload;
  }

  async function fetchAround(
    agentId: number, cursor: string, head: string, signal?: AbortSignal,
  ): Promise<FrozenChatTimelinePage> {
    const anchor = BigInt(cursor);
    const empty = { entries: [], next_after_id: null };
    if (anchor > BigInt(head)) return empty;
    const before = anchor - BigInt(1);
    const [older, atOrAfter] = await Promise.all([
      before > BigInt(0) ? fetchTimeline(agentId, "desc", cursor, signal) : Promise.resolve(empty),
      fetchTimeline(agentId, "asc", before.toString(), signal),
    ]);
    if (atOrAfter.entries[0]?.id !== cursor || older.entries.some(({ id }) => BigInt(id) >= anchor)) {
      throw new ApiError(502, "The archived reading position could not be verified.");
    }
    return { entries: [...older.entries, ...atOrAfter.entries], next_after_id: null };
  }

  async function resumeSession(origin: string, revision: number): Promise<FrozenSession | null> {
    const reply = await readSigned(transport, `${AUTH}/check`, origin);
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    if (typeof reply !== "object" || reply === null || !("authenticated" in reply) ||
        typeof reply.authenticated !== "boolean") throw new ApiError(502, "The node returned an invalid session response.");
    if (!reply.authenticated) {
      session = null;
      return null;
    }
    if (session?.origin === origin) return session;
    const roster = archiveEnabled ? await authenticateArchive(transport, origin) : null;
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    session = { origin, roster, heads: new Map(), liveAgents: new Map() };
    return session;
  }

  return {
    ...closedApi,
    liveChat,
    nodeStatus: {
      async read(signal) {
        const current = authorized();
        return readNodeStatus(await fetchStatus(`${STATUS}/live`, current, signal));
      },
      async usage(hours, signal) {
        const current = authorized();
        const query = new URLSearchParams({ hours: String(hours) });
        return readNodeUsage(await fetchStatus(`${STATUS}/usage?${query}`, current, signal), hours);
      },
      async balances(signal) {
        const current = authorized();
        return readNodeBalances(await fetchStatus(`${STATUS}/balances`, current, signal));
      },
    },
    frozenInspector: {
      identity: (agentId) => findSignedAgent(session, agentId),
      manifestSha256: () => session?.roster?.manifest_sha256,
      read: (agentId, signal) => fetchContext(agentId, "inspector", readFrozenInspector, signal),
    },
    async login(_username, password) {
      if (password.length === 0) throw new ApiError(401, "Invalid credentials.");
      const origin = browserOrigin();
      const revision = ++sessionRevision;
      await readSigned(transport, `${AUTH}/login`, origin, undefined, {}, password);
      if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
      session = null;
      let loggedIn: FrozenSession | null;
      try {
        loggedIn = await resumeSession(origin, revision);
      } catch (error: unknown) {
        if (revision === sessionRevision) {
          await readSigned(transport, `${AUTH}/logout`, origin, undefined, {}).catch(() => undefined);
        }
        throw error;
      }
      if (loggedIn === null) throw new ApiError(502, "The browser did not retain the Node session.");
      return { ok: true };
    },
    async logout() {
      sessionRevision += 1;
      session = null;
      await readSigned(transport, `${AUTH}/logout`, browserOrigin(), undefined, {});
      return { ok: true };
    },
    async checkAuth() {
      await resumeSession(browserOrigin(), sessionRevision);
      return { authenticated: session !== null };
    },
    getAgentRoster() {
      return Promise.resolve({ agents: (authorized().roster?.agents ?? []).map(frozenAgentRow), ancestors: [] });
    },
    getAgent(id) { return Promise.resolve(row(id)); },
    listAgents({ query, beforeId, limit, displayToUser } = {}) {
      const search = query?.trim().toLowerCase() ?? "";
      const rows = displayToUser === false ? [] : (authorized().roster?.agents ?? [])
        .filter(({ alias, label, owner, original_machine }) => (beforeId === undefined || Number(alias) < beforeId) &&
          [alias, label, original_machine ?? owner].some((value) => value?.toLowerCase().includes(search)))
        .map(frozenAgentRow).sort((left, right) => right.agent_id - left.agent_id);
      const agents = rows.slice(0, limit ?? rows.length);
      return Promise.resolve({ agents, next_cursor: agents.length < rows.length ? (agents.at(-1)?.agent_id ?? null) : null });
    },
    async getToUser(agentId, signal, files = []) {
      if (files.length > 0) throw missingAction();
      return { ...await fetchContext(agentId, "to-user", readFrozenContext, signal), resources: {}, legacy_html: false };
    },
    getOngoing(agentId, signal) {
      return fetchContext(agentId, "ongoing", readFrozenContext, signal);
    },
    async getRuntimeTimeline(agentId, selector, signal) {
      const current = authorized();
      const roster = current.roster;
      if (roster === null) throw new ApiError(404, "This agent has no archived timeline.");
      const request = timelineRequest(selector);
      const { direction, cursor } = request;
      if (!(frozenId(cursor) || (cursor === "0" && direction !== "around"))) {
        throw new ApiError(422, "Invalid conversation cursor.");
      }
      if (direction !== "tail" && !current.heads.has(agentId)) {
        const tail = await fetchTimeline(agentId, "desc", "0", signal);
        current.heads.set(agentId, tail.entries[0]?.id ?? "0");
      }
      const page = direction === "around"
        ? await fetchAround(agentId, cursor, current.heads.get(agentId) ?? "0", signal)
        : await fetchTimeline(agentId, direction === "forward" ? "asc" : "desc", cursor, signal);
      if (direction === "tail") current.heads.set(agentId, page.entries[0]?.id ?? "0");
      return adapt(page, { agentId, snapshotAt: roster.snapshot_at, direction,
        manifestSha256: roster.manifest_sha256,
        headSeq: current.heads.get(agentId), afterSeq: direction === "forward" ? cursor : undefined,
        throughSeq: request.direction === "forward" ? request.throughSeq : undefined });
    },
  };
}
