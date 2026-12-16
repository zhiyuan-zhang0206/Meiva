import type { AgentUuid } from "../../contracts/types";
import type { HttpTransport } from "../transport";

import { createApi, type Api } from "../gateway/api-factory";
import { createHttp } from "../gateway/http";
import { ApiError } from "../gateway/plans";
import { readNodeBalances, readNodeUsage, readNodeStatus } from "./status";
import { createNodeSchedulesClient } from "./schedules";
import { createLiveChatClient, INBOX_REJECTED_BEFORE_ADMISSION, LIVE_ROSTER, type LiveChatClient } from "./live";
import { readLiveChatStream, type LiveChatFrame } from "./live-stream";
import type { LiveChatAgent } from "./live-wire";

const STATUS = "/api/node/status";
const AUTH = "/api/node/auth";
const BROWSER_ORIGIN = "X-Meiva-Browser-Origin";
const LIVE_ROSTER_TIMEOUT_MS = 12_000;

interface NodeSession {
  readonly origin: string;
  liveAgents: ReadonlyMap<AgentUuid, LiveChatAgent>;
}

function signInRequired(): ApiError {
  return new ApiError(401, "Sign in to view these conversations.");
}

function missingAction(): ApiError {
  return new ApiError(405, "This action is unavailable in Node Chat.");
}

function rosterReadSignal(signal?: AbortSignal): AbortSignal {
  const timeout = AbortSignal.timeout(LIVE_ROSTER_TIMEOUT_MS);
  return signal === undefined ? timeout : AbortSignal.any([signal, timeout]);
}

async function readSigned(
  transport: HttpTransport,
  path: string,
  origin: string,
  signal?: AbortSignal,
  body?: unknown,
  login?: string,
  keepalive?: boolean,
): Promise<unknown> {
  const response = await transport.fetch(path, {
    method: body === undefined ? "GET" : "POST", signal, headers: {
      [BROWSER_ORIGIN]: origin, ...(login === undefined ? {} : { Authorization: `Bearer ${login}` }),
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    ...(keepalive ? { keepalive: true } : {}),
    cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
  });
  const issue: unknown = response.ok ? null : await response.json().catch(() => null);
  if (response.status === 409) {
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
    const schedules = path.startsWith("/api/node/schedules");
    const message = code === "file_is_directory" ? "Directories cannot be opened as a file." :
      code === "file_outside_scope" ? "This file is outside the permitted access scope." :
      code === "file_source_unavailable" ? "The source of this file link is unavailable." :
      code === "file_changed" ? "The file changed while it was being read. Try again." :
      code === "request_verification_failed" ? "The node could not verify the Chat request." :
      response.status === 401 ? "Sign in to view these conversations." :
      response.status === 403 ? (files ? "This file is outside the permitted access scope." : "This Chat request is not permitted.") :
      response.status === 404 ? (files ? "File not found." : schedules ? "Schedule not found." : "The requested Chat resource is unavailable.") :
      response.status === 409 ? (schedules ? "This schedule cannot be modified in its current state." : "The agent's placement changed. Refresh the conversation and try again.") :
      response.status === 503 ? (schedules ? "The schedule's host is temporarily unreachable." : "The agent's host is temporarily unreachable.") :
      response.status === 400 || response.status === 422 ? (schedules ? "The schedule request contains invalid data." : "The Chat request contains invalid data.") :
      "The node could not complete the Chat request.";
    const retryable = path === LIVE_ROSTER && details && "retryable" in details ? details.retryable : undefined;
    const errorCode = proven ? INBOX_REJECTED_BEFORE_ADMISSION : code;
    throw new ApiError(response.status, message, {
      code: errorCode,
      ...(typeof retryable === "boolean" ? { retryable } : {}),
    });
  }
  return response.json();
}

export function createFrozenChatApi(transport: HttpTransport, sessionInvalid: () => void, browserOrigin: () => string): Api & { readonly liveChat: LiveChatClient; readonly nodeStatus: NonNullable<Api["nodeStatus"]>; readonly nodeSchedules: NonNullable<Api["nodeSchedules"]> } {
  let session: NodeSession | null = null;
  let sessionRevision = 0;
  const closedApi = createApi(createHttp({
    ...transport,
    fetch: () => Promise.reject(missingAction()),
    openUpload: () => { throw missingAction(); },
  }, "", { reportSlow: () => undefined }));

  function authorized(): NodeSession {
    if (session === null) throw signInRequired();
    return session;
  }

  async function requestLive(path: string, signal?: AbortSignal, body?: unknown, keepalive?: boolean) {
    const current = authorized();
    const requestSignal = path === LIVE_ROSTER ? rosterReadSignal(signal) : signal;
    const payload = await readSigned(transport, path, current.origin, requestSignal, body, undefined, keepalive).catch((error: unknown) => {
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
  const nodeSchedules = createNodeSchedulesClient(requestLive);

  async function resumeSession(origin: string, revision: number): Promise<NodeSession | null> {
    const reply = await readSigned(transport, `${AUTH}/check`, origin);
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    if (typeof reply !== "object" || reply === null || !("authenticated" in reply) ||
        typeof reply.authenticated !== "boolean") throw new ApiError(502, "The node returned an invalid session response.");
    if (!reply.authenticated) {
      session = null;
      return null;
    }
    if (session?.origin === origin) return session;
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    session = { origin, liveAgents: new Map() };
    return session;
  }

  return {
    ...closedApi,
    liveChat,
    nodeSchedules,
    async listSchedules() {
      return [...(await nodeSchedules.list()).schedules];
    },
    nodeStatus: {
      async read(signal) {
        return readNodeStatus(await requestLive(`${STATUS}/live`, signal));
      },
      async usage(hours, signal) {
        const query = new URLSearchParams({ hours: String(hours) });
        return readNodeUsage(await requestLive(`${STATUS}/usage?${query}`, signal), hours);
      },
      async balances(signal) {
        return readNodeBalances(await requestLive(`${STATUS}/balances`, signal));
      },
    },
    async recordAttentionFocus(body, options) {
      await requestLive("/api/node/attention/focus", undefined, body, options?.keepalive);
    },
    async login(_username, password) {
      if (password.length === 0) throw new ApiError(401, "Invalid credentials.");
      const origin = browserOrigin();
      const revision = ++sessionRevision;
      await readSigned(transport, `${AUTH}/login`, origin, undefined, {}, password);
      if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
      session = null;
      let loggedIn: NodeSession | null;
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
      authorized();
      return Promise.resolve({ agents: [], ancestors: [] });
    },
    listAgents() {
      authorized();
      return Promise.resolve({ agents: [], next_cursor: null });
    },
    getAgent() {
      authorized();
      throw new ApiError(404, "Unknown agent.");
    },
    getRuntimeTimeline() {
      return Promise.reject(session === null ? signInRequired() : new ApiError(404, "The requested Chat resource is unavailable."));
    },
  };
}
