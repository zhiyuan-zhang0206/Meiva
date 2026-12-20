import { ApiError } from "../api-error";
import type { LiveChatEventWire } from "@/lib/contracts/types";

import { validateLiveChatEvent } from "./wire-validators-generated.cjs";

export type LiveChatFrame = LiveChatEventWire;

export const LIVE_CHAT_IDLE_MS = 25_000;
const MAX_FRAME_BYTES = 128 * 1024;
const MAX_TEXT_BYTES = 64 * 1024;

function frameOf(raw: string): LiveChatFrame | null {
  if (raw === ": keepalive" || raw === ": updating") return null;
  const parts = raw.split("\n");
  const [event, data] = parts;
  if (parts.length !== 2 || !event.startsWith("event: ") || !data.startsWith("data: ")) {
    throw new Error("Invalid live Chat event.");
  }
  const eventName = event.slice(7);
  const value: unknown = JSON.parse(data.slice(6));
  if (!validateLiveChatEvent(value) || value.kind !== eventName) {
    throw new Error("Invalid live Chat draft.");
  }
  if (value.kind === "draft" && value.draft !== null) {
    const encoder = new TextEncoder();
    const bytes = [...value.draft.blocks, ...value.draft.work]
      .reduce((total, item) => total + encoder.encode(item.text).length, 0);
    if (bytes > MAX_TEXT_BYTES) throw new Error("Oversized live Chat draft.");
  }
  return value;
}

async function readWithIdleTimeout(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  idleTimeoutMs: number,
): Promise<ReadableStreamReadResult<Uint8Array>> {
  if (!Number.isFinite(idleTimeoutMs)) return reader.read();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const readPromise = reader.read();
  try {
    return await Promise.race([
      readPromise,
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => {
          reject(new Error("Live Chat stream idle timeout."));
          void reader.cancel().catch(() => undefined);
        }, idleTimeoutMs);
      }),
    ]);
  } catch (error: unknown) {
    void readPromise.catch(() => undefined);
    throw error;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

export async function readLiveChatStream(
  response: Response,
  emit: (frame: LiveChatFrame) => void,
  idleTimeoutMs = LIVE_CHAT_IDLE_MS,
  onUpdating?: () => void,
  onActivity?: () => void,
): Promise<void> {
  if (!response.ok) throw new ApiError(response.status, "The live Chat stream is unavailable.");
  if (response.headers.get("content-type")?.split(";")[0] !== "text/event-stream" || !response.body) {
    throw new ApiError(503, "The live Chat stream is unavailable.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const encoder = new TextEncoder();
  let tail = "";
  try {
    for (;;) {
      const next = await readWithIdleTimeout(reader, idleTimeoutMs);
      if (next.done) {
        if (tail + decoder.decode() !== "") throw new Error("Incomplete live Chat frame.");
        return;
      }
      tail += decoder.decode(next.value, { stream: true });
      let end = tail.indexOf("\n\n");
      while (end !== -1) {
        const raw = tail.slice(0, end);
        tail = tail.slice(end + 2);
        if (encoder.encode(raw).length + 2 > MAX_FRAME_BYTES) throw new Error("Oversized live Chat event.");
        if (raw === ": updating") onUpdating?.();
        const frame = frameOf(raw);
        onActivity?.();
        if (frame) emit(frame);
        end = tail.indexOf("\n\n");
      }
      if (encoder.encode(tail).length >= MAX_FRAME_BYTES) throw new Error("Oversized live Chat event.");
    }
  } finally {
    void reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
