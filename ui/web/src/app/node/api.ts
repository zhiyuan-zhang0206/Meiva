import { newOperationKey } from "@/lib/transport/operation-key";
import type { HttpTransport } from "@/lib/transport/transport";

export interface NodeAgent {
  readonly agent: string;
  readonly generation: number;
  readonly harness: string;
  readonly node: string;
}

type TurnStatus = "received" | "running" | "completed" | "failed" | "reconciliation_required";

export interface NodeTurn {
  readonly inbox_id: number;
  readonly status: TurnStatus;
  readonly input: string;
  readonly reply: string | null;
  readonly reply_unavailable?: boolean;
  readonly generation?: number;
  readonly inbox_id_decimal?: string;
  readonly cancel_requested?: boolean;
}

interface TurnPage {
  readonly entries: NodeTurn[];
  readonly next_after_id: number | null;
}

interface Roster {
  readonly agents: NodeAgent[];
  readonly archived_agents: string[];
}

export interface NodeHistoryEntry {
  readonly publication_id: string;
  readonly created_at: string;
  readonly content: string | null;
  readonly reply_unavailable: boolean;
  readonly seen: boolean;
}

interface HistoryPage {
  readonly entries: NodeHistoryEntry[];
  readonly next_after_id: string | null;
}

export interface PendingMessage {
  readonly agent: string;
  readonly operation_key: string;
  readonly content: string;
}

export interface CancelTurn {
  readonly agent: string;
  readonly inbox_id_decimal: string;
  readonly generation: number;
}

interface Cancellation extends CancelTurn {
  readonly status: TurnStatus;
  readonly cancel_requested: boolean;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isNodeAgent(value: unknown): value is NodeAgent {
  return isObject(value) &&
    typeof value.agent === "string" &&
    typeof value.generation === "number" &&
    typeof value.harness === "string" &&
    typeof value.node === "string";
}

function isTurnStatus(value: unknown): value is TurnStatus {
  return value === "received" || value === "running" || value === "completed" ||
    value === "failed" || value === "reconciliation_required";
}

function isNodeTurn(value: unknown): value is NodeTurn {
  return isObject(value) &&
    typeof value.inbox_id === "number" &&
    isTurnStatus(value.status) &&
    typeof value.input === "string" &&
    (value.reply === null || typeof value.reply === "string") &&
    (value.reply_unavailable === undefined || typeof value.reply_unavailable === "boolean") &&
    (value.generation === undefined || typeof value.generation === "number") &&
    (value.inbox_id_decimal === undefined || isPositiveDecimalId(value.inbox_id_decimal)) &&
    (value.cancel_requested === undefined || typeof value.cancel_requested === "boolean");
}

function parseRoster(value: unknown): Roster {
  if (!isObject(value) || !Array.isArray(value.agents) || !value.agents.every(isNodeAgent)) {
    throw new Error("Invalid node agent roster");
  }
  const archived: unknown = value.archived_agents ?? [];
  if (!Array.isArray(archived) || !archived.every((agent: unknown) => typeof agent === "string")) {
    throw new Error("Invalid node archive roster");
  }
  return { agents: value.agents, archived_agents: archived };
}

function parseTimeline(value: unknown): TurnPage {
  if (
    !isObject(value) ||
    !Array.isArray(value.entries) ||
    !value.entries.every(isNodeTurn) ||
    (value.next_after_id !== null && typeof value.next_after_id !== "number")
  ) {
    throw new Error("Invalid node timeline page");
  }
  return { entries: value.entries, next_after_id: value.next_after_id };
}

function isPositiveDecimalId(value: unknown): value is string {
  return typeof value === "string" && /^[1-9][0-9]{0,18}$/.test(value) &&
    (value.length < 19 || value <= "9223372036854775807");
}

function isHistoryEntry(value: unknown): value is NodeHistoryEntry {
  return isObject(value) && isPositiveDecimalId(value.publication_id) &&
    typeof value.created_at === "string" && Number.isFinite(Date.parse(value.created_at)) &&
    (typeof value.content === "string" || value.content === null) &&
    typeof value.reply_unavailable === "boolean" && typeof value.seen === "boolean";
}

function parseHistory(value: unknown): HistoryPage {
  if (
    !isObject(value) || !Array.isArray(value.entries) || !value.entries.every(isHistoryEntry) ||
    (value.next_after_id !== null && !isPositiveDecimalId(value.next_after_id))
  ) {
    throw new Error("Invalid node history page");
  }
  return { entries: value.entries, next_after_id: value.next_after_id };
}

export function createNodeClient(token: string, transport: Pick<HttpTransport, "fetch">) {
  async function request(path: string, signal?: AbortSignal, body?: unknown): Promise<unknown> {
    const response = await transport.fetch(`/api/node/${path}`, {
      method: body === undefined ? "GET" : "POST",
      cache: "no-store",
      credentials: "same-origin",
      mode: "same-origin",
      redirect: "error",
      headers: {
        Authorization: `Bearer ${token}`,
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
    if (!response.ok) {
      const error: unknown = response.status === 409 ? await response.json().catch(() => null) : null;
      throw new NodeRequestError(response.status, isObject(error) && error.code === "legacy_operation_fenced");
    }
    return response.json();
  }

  return {
    roster: async (signal: AbortSignal) => parseRoster(await request("agents", signal)),
    timeline: async (agent: string, afterId: number, signal: AbortSignal) => {
      const query = new URLSearchParams({ after_id: String(afterId) });
      return parseTimeline(await request(`agents/${encodeURIComponent(agent)}/timeline?${query}`, signal));
    },
    history: async (agent: string, afterId: string, signal: AbortSignal) => {
      const query = new URLSearchParams({ after_id: afterId });
      return parseHistory(await request(`agents/${encodeURIComponent(agent)}/history?${query}`, signal));
    },
    cancel: async (target: CancelTurn): Promise<Cancellation> => {
      const { agent, inbox_id_decimal, generation } = target;
      const path = `agents/${encodeURIComponent(agent)}/turns/${encodeURIComponent(inbox_id_decimal)}/cancel`;
      const reply = await request(path, undefined, { generation });
      if (
        !isObject(reply) || reply.agent !== agent || reply.inbox_id_decimal !== inbox_id_decimal ||
        reply.generation !== generation || !isTurnStatus(reply.status) || reply.status === "received" ||
        typeof reply.cancel_requested !== "boolean"
      ) {
        throw new Error("Invalid node cancellation receipt");
      }
      return { ...target, status: reply.status, cancel_requested: reply.cancel_requested };
    },
    send: async (message: PendingMessage) => {
      const { agent, operation_key, content } = message;
      const receipt = await request(`agents/${encodeURIComponent(agent)}/inbox`, undefined, {
        operation_key,
        content,
      });
      if (
        !isObject(receipt) ||
        receipt.agent !== message.agent ||
        receipt.operation_key !== message.operation_key ||
        typeof receipt.inbox_id !== "number" ||
        !Number.isSafeInteger(receipt.inbox_id) ||
        receipt.inbox_id <= 0 ||
        typeof receipt.inserted !== "boolean"
      ) {
        throw new Error("Invalid node delivery receipt");
      }
    },
  };
}

export type NodeClient = ReturnType<typeof createNodeClient>;

export function prepareMessage(agent: string, content: string): PendingMessage {
  return { agent, content, operation_key: `node-send-v2:${newOperationKey()}` };
}

export class NodeRequestError extends Error {
  constructor(readonly status: number, readonly legacyOperationFenced = false) {
    super(`Node request failed (${status})`);
  }
}
