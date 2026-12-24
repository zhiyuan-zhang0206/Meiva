import { ApiError } from "../api-error";
import type { TimelineStreamFrameWire } from "@/lib/contracts/types";

import { validateTimelineStreamFrame } from "./wire-validators-generated.cjs";

export type LiveChatFrame = TimelineStreamFrameWire;

export const LIVE_CHAT_IDLE_MS = 25_000;
const MAX_FRAME_BYTES = 256 * 1024;
const MAX_ITEM_DELTA_BYTES = 128 * 1024;
const UTF8_ENCODER = new TextEncoder();

function frameOf(raw: string): LiveChatFrame | null {
  if (raw === ": keepalive") return null;
  let eventName: string | undefined;
  let data: string | undefined;
  for (const line of raw.split("\n")) {
    if (line.startsWith("id: ")) continue;
    if (line.startsWith("event: ")) eventName = line.slice(7);
    else if (line.startsWith("data: ")) data = line.slice(6);
    else throw new Error("Invalid Timeline v4 SSE line.");
  }
  if (eventName === undefined || data === undefined) {
    throw new Error("Invalid Timeline v4 SSE frame.");
  }
  const value: unknown = JSON.parse(data);
  if (!validateTimelineStreamFrame(value) || value.type !== eventName) {
    throw new Error("Invalid Timeline v4 stream frame.");
  }
  if (value.type === "item_delta" && UTF8_ENCODER.encode(value.delta).length > MAX_ITEM_DELTA_BYTES) {
    throw new Error("Invalid Timeline v4 stream frame: delta too large.");
  }
  return value;
}

export async function readWithIdleTimeout(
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
