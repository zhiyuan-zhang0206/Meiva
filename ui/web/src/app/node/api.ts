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
}

interface TurnPage {
  readonly entries: NodeTurn[];
  readonly next_after_id: number | null;
}

interface Roster {
  readonly agents: NodeAgent[];
}

export interface PendingMessage {
  readonly agent: string;
  readonly operation_key: string;
  readonly content: string;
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
    (value.reply_unavailable === undefined || typeof value.reply_unavailable === "boolean");
}

function parseRoster(value: unknown): Roster {
  if (!isObject(value) || !Array.isArray(value.agents) || !value.agents.every(isNodeAgent)) {
    throw new Error("Invalid node agent roster");
  }
  return { agents: value.agents };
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

export function createNodeClient(token: string, transport: Pick<HttpTransport, "fetch">) {
  async function request(path: string, signal?: AbortSignal, body?: unknown): Promise<unknown> {
    const response = await transport.fetch(`/api/node/${path}`, {
      method: body === undefined ? "GET" : "POST",
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
      headers: {
        Authorization: `Bearer ${token}`,
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
    if (!response.ok) throw new NodeRequestError(response.status);
    return response.json();
  }

  return {
    roster: async (signal: AbortSignal) => parseRoster(await request("agents", signal)),
    timeline: async (agent: string, afterId: number, signal: AbortSignal) => {
      const query = new URLSearchParams({ after_id: String(afterId) });
      return parseTimeline(await request(`agents/${encodeURIComponent(agent)}/timeline?${query}`, signal));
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
  return { agent, content, operation_key: newOperationKey() };
}

export class NodeRequestError extends Error {
  constructor(readonly status: number) {
    super(`Node request failed (${status})`);
  }
}
