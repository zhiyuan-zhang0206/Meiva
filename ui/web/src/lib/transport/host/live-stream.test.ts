import { expect, it, vi } from "vitest";

import { readLiveChatStream, type LiveChatFrame } from "./live-stream";

const sampleItem = {
  seq: "1",
  rev: "2",
  item_id: "item-1",
  kind: "assistant_message",
  status: "streaming",
  user_facing: true,
  show_timestamp: true,
  payload: "reply: é",
  body_state: "available",
  meta: {},
} as const;

it("decodes real UTF-8 chunks, parses optional SSE id, and delivers complete v4 frames", async () => {
  const upsert = { type: "item_upsert", rev: "2", item: sampleItem, delta_seq: 0 } as const;
  const delta = { type: "item_delta", item_id: "item-1", base_rev: "2", delta_seq: 1, delta: "!" } as const;
  const resync = { type: "resync", head_seq: "3", head_rev: "5", reason: "cursor_behind" } as const;
  const data = new TextEncoder().encode(
    `id: 2\nevent: item_upsert\ndata: ${JSON.stringify(upsert)}\n\n: keepalive\n\nevent: item_delta\ndata: ${JSON.stringify(delta)}\n\nevent: resync\ndata: ${JSON.stringify(resync)}\n\n`,
  );
  const stream = new ReadableStream({
    start(controller) {
      for (const byte of data) controller.enqueue(Uint8Array.of(byte));
      controller.close();
    },
  });
  const result: LiveChatFrame[] = [];
  await readLiveChatStream(new Response(stream, {
    headers: { "Content-Type": "text/event-stream; charset=utf-8" },
  }), (value) => result.push(value));
  expect(result).toEqual([upsert, delta, resync]);
});

it("aborts and throws when no bytes arrive before idleTimeoutMs", async () => {
  vi.useFakeTimers();
  let cancelled = false;
  const stream = new ReadableStream<Uint8Array>({
    cancel() {
      cancelled = true;
    },
  });
  try {
    const reading = readLiveChatStream(
      new Response(stream, { headers: { "Content-Type": "text/event-stream" } }),
      () => undefined,
      1_000,
    );
    const outcome = reading.then(
      () => null,
      (error: unknown) => error,
    );
    await vi.advanceTimersByTimeAsync(1_000);
    const error = await outcome;
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toMatch(/idle timeout/i);
    expect(cancelled).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});

it("resets the idle watchdog on keepalive comments", async () => {
  vi.useFakeTimers();
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array> | undefined;
  const stream = new ReadableStream<Uint8Array>({
    start(ctrl) {
      controller = ctrl;
    },
  });
  const frames: LiveChatFrame[] = [];
  const resync = { type: "resync", head_seq: "4", head_rev: "9", reason: "slow_consumer" } as const;
  try {
    const reading = readLiveChatStream(
      new Response(stream, { headers: { "Content-Type": "text/event-stream" } }),
      (frame) => frames.push(frame),
      1_000,
    );
    await vi.advanceTimersByTimeAsync(700);
    controller?.enqueue(encoder.encode(": keepalive\n\n"));
    await vi.advanceTimersByTimeAsync(700);
    controller?.enqueue(encoder.encode(`event: resync\ndata: ${JSON.stringify(resync)}\n\n`));
    controller?.close();
    await reading;
    expect(frames).toEqual([resync]);
  } finally {
    vi.useRealTimers();
  }
});

it("enforces v4 frame bounds and event type matching through the generated validator", async () => {
  const tooLongDelta = {
    type: "item_delta",
    item_id: "item-1",
    base_rev: "2",
    delta_seq: 1,
    delta: "x".repeat(131_073),
  };
  const mismatched = { type: "resync", head_seq: "1", head_rev: "1", reason: "slow_consumer" };
  for (const [ev, frame] of [
    ["item_delta", tooLongDelta],
    ["item_upsert", mismatched],
    ["draft", { kind: "draft", draft: null }],
  ] as const) {
    await expect(readLiveChatStream(new Response(
      `event: ${ev}\ndata: ${JSON.stringify(frame)}\n\n`,
      { headers: { "Content-Type": "text/event-stream" } },
    ), () => undefined)).rejects.toThrow();
  }
});

it("rejects incomplete UTF-8 or truncated frames", async () => {
  for (const invalid of [
    'event: resync\ndata: {"type":"resync","head_rev":"1","reason":"overflow"}',
    Uint8Array.of(0xc3),
  ]) {
    await expect(readLiveChatStream(new Response(invalid, {
      headers: { "Content-Type": "text/event-stream" },
    }), () => undefined)).rejects.toThrow();
  }
});
