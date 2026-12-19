import { ApiError } from "../api-error";
import type { LiveChatEventWire } from "@/lib/contracts/types";

import { validateLiveChatEvent } from "./wire-validators-generated.cjs";

export type LiveChatFrame = { readonly kind: "reset" } | LiveChatEventWire;

function frameOf(raw: string): LiveChatFrame | null {
  if (raw.startsWith(":")) return null;
  const parts = raw.split("\n");
  const [event, data] = parts;
  if (parts.length !== 2 || !event.startsWith("event: ") || !data.startsWith("data: ")) {
    throw new Error("Invalid live Chat event.");
  }
  const eventName = event.slice(7);
  if (eventName === "reset") return { kind: "reset" };
  const value: unknown = JSON.parse(data.slice(6));
  if (!validateLiveChatEvent(value) || value.kind !== eventName) {
    throw new Error("Invalid live Chat draft.");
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
  idleTimeoutMs = 45_000,
  onUpdating?: () => void,
): Promise<void> {
  if (!response.ok) throw new ApiError(response.status, "The live Chat stream is unavailable.");
  if (response.headers.get("content-type")?.split(";")[0] !== "text/event-stream" || !response.body) {
    throw new ApiError(503, "The live Chat stream is unavailable.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let tail = "";
  try {
    for (;;) {
      const next = await readWithIdleTimeout(reader, idleTimeoutMs);
      if (next.done) return;
      tail += decoder.decode(next.value, { stream: true });
      let end = tail.indexOf("\n\n");
      while (end !== -1) {
        const raw = tail.slice(0, end);
        tail = tail.slice(end + 2);
        if (raw.length > 32_768) throw new Error("Oversized live Chat event.");
        if (raw === ": updating") onUpdating?.();
        const frame = frameOf(raw);
        if (frame) emit(frame);
        end = tail.indexOf("\n\n");
      }
      if (tail.length > 32_768) throw new Error("Oversized live Chat event.");
    }
  } finally {
    void reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
