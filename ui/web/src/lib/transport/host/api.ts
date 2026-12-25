import {
  AGENT_CREATE_OPTIONS,
  AGENTS,
  ATTENTION_FOCUS,
  AUTH_CHECK,
  AUTH_LOGIN,
  AUTH_LOGOUT,
  NOTIFICATIONS,
  SCHEDULES as SCHEDULES_API,
  STATUS_BALANCES,
  STATUS_BALANCES_REFRESH,
  STATUS_USAGE,
} from "@/lib/contracts/constants-generated";
import type {
  AttentionFocusIn,
  CreateAgentOptionsSnapshot,
  CreateAgentResult,
  CreateAgentSubmission,
  LiveHostUsage,
  LiveSubscriptionBalances,
  NotificationSnapshotWire,
} from "../../contracts/types";
import { ApiError } from "../api-error";
import type { DeployState } from "../deploy-state";
import type { HttpTransport } from "../transport";

import { readNodeBalances, readNodeUsage } from "./status";
import { createNodeSchedulesClient, type NodeSchedulesClient } from "./schedules";
import { createLiveChatClient, INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient } from "./live";
import { readLiveChatStream, type LiveChatFrame } from "./live-stream";
import type { AgentList } from "./live-wire";

import {
  validateAuthAck,
  validateAuthCheck,
  validateBrowserError,
  validateCreateAgentOptionsSnapshot,
  validateCreateAgentResult,
  validateCreateAgentSubmission,
  validateNotificationSnapshot,
  validateQuestionsChanged,
} from "./wire-validators-generated.cjs";

const BROWSER_ORIGIN = "X-Meiva-Browser-Origin";
export const READ_TIMEOUT_MS = 30_000;

interface NodeSession {
  readonly origin: string;
  roster: AgentList | null;
}

function signInRequired(): ApiError {
  return new ApiError(401, "Sign in to view these conversations.");
}

function toRejectionError(reason: unknown): Error {
  return reason instanceof Error ? reason : new Error(String(reason));
}

function raceSignal<T>(work: Promise<T>, signal: AbortSignal, onAbort?: () => void): Promise<T> {
  if (signal.aborted) {
    onAbort?.();
    return Promise.reject(toRejectionError(signal.reason));
  }
  return new Promise<T>((resolve, reject) => {
    const abort = () => {
      onAbort?.();
      reject(toRejectionError(signal.reason));
    };
    signal.addEventListener("abort", abort, { once: true });
    work.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", abort);
        reject(toRejectionError(error));
      },
    );
  });
}

async function readJsonWithSignal(response: Response, signal: AbortSignal): Promise<unknown> {
  if (!response.body) return raceSignal(response.json(), signal);
  const reader = response.body.getReader();
  const cancel = () => {
    void reader.cancel().catch(() => undefined);
  };
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let text = "";
  let done = false;
  try {
    for (;;) {
      const chunk = await raceSignal(reader.read(), signal, cancel);
      if (chunk.done) {
        done = true;
        break;
      }
      text += decoder.decode(chunk.value, { stream: true });
    }
    text += decoder.decode();
    return JSON.parse(text);
  } finally {
    if (!done) cancel();
    reader.releaseLock();
  }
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
  const deadline = new AbortController();
  const timer = setTimeout(() => {
    deadline.abort(new DOMException("The Chat request timed out.", "TimeoutError"));
  }, READ_TIMEOUT_MS);
  const requestSignal = signal === undefined ? deadline.signal : AbortSignal.any([signal, deadline.signal]);
  try {
    requestSignal.throwIfAborted();
    const response = await raceSignal(
      transport.fetch(path, {
        method: body === undefined ? "GET" : "POST", signal: requestSignal, headers: {
          [BROWSER_ORIGIN]: origin, ...(login === undefined ? {} : { Authorization: `Bearer ${login}` }),
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        ...(keepalive ? { keepalive: true } : {}),
        cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
      }),
      requestSignal,
    );
    const readBody = () => readJsonWithSignal(response, requestSignal);
    const issue: unknown = response.ok
      ? null
      : await readBody().catch((error: unknown) => {
          if (requestSignal.aborted) throw error;
          return null;
        });
    if (response.status === 409) {
      if (body !== undefined && path.endsWith("/questions/answers") &&
          validateQuestionsChanged(issue)) {
        return issue;
      }
      if (body !== undefined && path.endsWith("/inbox") &&
          validateBrowserError(issue) && issue.code === "quote_unavailable") {
        throw new ApiError(409, "The quoted message is unavailable.", issue);
      }
    }
    if (!response.ok) {
      const proven = body !== undefined && response.status === 422 &&
        response.headers.get("X-Meiva-Inbox-Disposition") === INBOX_REJECTED_BEFORE_ADMISSION;
      const details = validateBrowserError(issue) ? issue : undefined;
      const code = details?.code ?? undefined;
      const files = /\/files\/(?:list|content)\?/.test(path);
      const schedules = path.startsWith(SCHEDULES_API);
      const createAgent = path === AGENTS && body !== undefined;
      const message = code === "file_is_directory" ? "Directories cannot be opened as a file." :
        code === "file_unreadable" ? "This file is not readable." :
        code === "file_invalid_request" ? "This file path or request is invalid." :
        code === "file_changed" ? "The file changed while it was being read. Try again." :
        code === "file_host_timeout" ? "The agent's host did not answer in time. Try again." :
        code === "file_host_failed" ? "The agent's host could not read the file." :
        code === "agent_not_found" ? "This agent was not found on any machine." :
        code === "request_verification_failed" ? "The node could not verify the Chat request." :
        createAgent && details?.error ? details.error :
        response.status === 401 ? "Sign in to view these conversations." :
        response.status === 403 ? (files ? "This file is not readable." : "This Chat request is not permitted.") :
        response.status === 404 ? (files ? "File not found." : schedules ? "Schedule not found." : "The requested Chat resource is unavailable.") :
        response.status === 409 ? (schedules ? "This schedule cannot be modified in its current state." : "The agent's placement changed. Refresh the conversation and try again.") :
        response.status === 503 ? (schedules ? "The schedule's host is temporarily unreachable." : "The agent's host is temporarily unreachable.") :
        response.status === 400 || response.status === 422 ? (schedules ? "The schedule request contains invalid data." : "The Chat request contains invalid data.") :
        "The node could not complete the Chat request.";
      const errorCode = proven ? INBOX_REJECTED_BEFORE_ADMISSION : code;
      throw new ApiError(response.status, message, {
        code: errorCode,
        detail: details?.error,
      });
    }
    return await readBody();
  } finally {
    clearTimeout(timer);
  }
}

export interface AgentCreationClient {
  options(signal?: AbortSignal): Promise<CreateAgentOptionsSnapshot>;
  create(submission: CreateAgentSubmission): Promise<CreateAgentResult>;
}

export interface NodeStatusClient {
  usage(hours: LiveHostUsage["window_hours"], signal?: AbortSignal): Promise<LiveHostUsage>;
  balances(signal?: AbortSignal): Promise<LiveSubscriptionBalances>;
  refreshBalances(signal?: AbortSignal): Promise<LiveSubscriptionBalances>;
}

// meiva:note
// Everything the web UI reads or changes goes through the host's same-origin Chat API: the
// session, the live conversations, Status and Schedules. The type holds only what the host serves.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
export interface Api {
  readonly agentCreation: AgentCreationClient;
  readonly liveChat: LiveChatClient;
  readonly nodeSchedules: NodeSchedulesClient;
  readonly nodeStatus: NodeStatusClient;
  readonly notificationSnapshot: (signal: AbortSignal) => Promise<NotificationSnapshotWire>;
  recordAttentionFocus(body: AttentionFocusIn, options?: { keepalive?: boolean }): Promise<void>;
  login(password: string): Promise<void>;
  logout(): Promise<void>;
  checkAuth: (signal?: AbortSignal) => Promise<{ authenticated: boolean }>;
}

export function createHostApi(
  http: HttpTransport, sessionInvalid: () => void, browserOrigin: () => string, deploy?: DeployState,
): Api {
  const transport = deploy?.observe(http) ?? http;
  let session: NodeSession | null = null;
  let sessionRevision = 0;

  function authorized(): NodeSession {
    if (session === null) throw signInRequired();
    return session;
  }

  async function requestLive(path: string, signal?: AbortSignal, body?: unknown, keepalive?: boolean) {
    const current = authorized();
    const payload = await readSigned(transport, path, current.origin, signal, body, undefined, keepalive).catch((error: unknown) => {
      if (session === current && error instanceof ApiError && error.status === 401) {
        session = null;
        sessionInvalid();
      }
      throw error;
    });
    if (session !== current || signal?.aborted) throw new DOMException("Chat request expired", "AbortError");
    return payload;
  }

  async function openStream(path: string, signal: AbortSignal): Promise<Response> {
    const current = authorized();
    const response = await transport.fetch(path, {
      method: "GET", signal, headers: { [BROWSER_ORIGIN]: current.origin },
      cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "error",
    });
    if (response.status === 401 && session === current) {
      session = null;
      sessionInvalid();
    }
    return response;
  }

  async function watchLive(path: string, signal: AbortSignal, emit: (frame: LiveChatFrame) => void, onActivity?: () => void) {
    const response = await openStream(path, signal);
    await readLiveChatStream(response, (frame) => {
      if (!signal.aborted) emit(frame);
    }, undefined, onActivity);
  }

  const liveChat = createLiveChatClient(authorized, requestLive, watchLive, openStream);
  const nodeSchedules = createNodeSchedulesClient(requestLive);

  async function changeSession(path: typeof AUTH_LOGIN | typeof AUTH_LOGOUT, origin: string, token?: string) {
    const reply = await readSigned(transport, path, origin, undefined, {}, token);
    if (!validateAuthAck(reply)) throw new ApiError(502, "The node returned an invalid session response.");
  }

  async function resumeSession(origin: string, revision: number, signal?: AbortSignal): Promise<NodeSession | null> {
    const reply = await readSigned(transport, AUTH_CHECK, origin, signal);
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    if (!validateAuthCheck(reply)) throw new ApiError(502, "The node returned an invalid session response.");
    if (!reply.authenticated) {
      session = null;
      return null;
    }
    if (session?.origin === origin) return session;
    if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
    session = { origin, roster: null };
    return session;
  }

  return {
    agentCreation: {
      async options(signal) {
        const payload = await requestLive(AGENT_CREATE_OPTIONS, signal);
        if (!validateCreateAgentOptionsSnapshot(payload)) {
          throw new ApiError(502, "The node returned invalid agent creation options.");
        }
        return payload;
      },
      async create(submission) {
        if (!validateCreateAgentSubmission(submission)) {
          throw new ApiError(422, "The new agent request contains invalid data.");
        }
        const reply = await requestLive(AGENTS, undefined, submission);
        if (!validateCreateAgentResult(reply)) {
          throw new ApiError(502, "The node returned an invalid created agent response.");
        }
        return reply;
      },
    },
    liveChat,
    async notificationSnapshot(signal) {
      const snapshot = await requestLive(NOTIFICATIONS, signal);
      if (!validateNotificationSnapshot(snapshot)) {
        throw new ApiError(502, "The node returned an invalid notification snapshot.");
      }
      return snapshot;
    },
    nodeSchedules,
    nodeStatus: {
      async usage(hours, signal) {
        const query = new URLSearchParams({ hours: String(hours) });
        return readNodeUsage(await requestLive(`${STATUS_USAGE}?${query}`, signal), hours);
      },
      async balances(signal) {
        return readNodeBalances(await requestLive(STATUS_BALANCES, signal));
      },
      async refreshBalances(signal) {
        return readNodeBalances(await requestLive(STATUS_BALANCES_REFRESH, signal, {}));
      },
    },
    async recordAttentionFocus(body, options) {
      await requestLive(ATTENTION_FOCUS, undefined, body, options?.keepalive);
    },
    async login(password) {
      if (password.length === 0) throw new ApiError(401, "Invalid credentials.");
      const origin = browserOrigin();
      const revision = ++sessionRevision;
      await changeSession(AUTH_LOGIN, origin, password);
      if (revision !== sessionRevision) throw new DOMException("Chat session changed", "AbortError");
      session = null;
      let loggedIn: NodeSession | null;
      try {
        loggedIn = await resumeSession(origin, revision);
      } catch (error: unknown) {
        if (revision === sessionRevision) {
          await changeSession(AUTH_LOGOUT, origin).catch(() => undefined);
        }
        throw error;
      }
      if (loggedIn === null) throw new ApiError(502, "The browser did not retain the Node session.");
    },
    async logout() {
      sessionRevision += 1;
      session = null;
      await changeSession(AUTH_LOGOUT, browserOrigin());
    },
    async checkAuth(signal) {
      await resumeSession(browserOrigin(), sessionRevision, signal);
      return { authenticated: session !== null };
    },
  };
}
