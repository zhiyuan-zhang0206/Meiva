import { expect, it, vi } from "vitest";

import { readLiveChatStream, type LiveChatFrame } from "./live-stream";

it("decodes real UTF-8 chunks and only delivers complete SSE frames", async () => {
  const frame = { kind: "runtime_draft", inbox_id: "12", block: 0, index: 0, text: "reply: é" } as const;
  const data = new TextEncoder().encode(
    `event: reset\ndata: {}\n\n: keepalive\n\nevent: steps_updated\ndata: {"kind":"steps_updated"}\n\nevent: runtime_draft\ndata: ${JSON.stringify(frame)}\n\nevent: timeline_head\ndata: {"kind":"timeline_head"}`,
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
  expect(result).toEqual([{ kind: "reset" }, { kind: "steps_updated" }, frame]);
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
  try {
    const reading = readLiveChatStream(
      new Response(stream, { headers: { "Content-Type": "text/event-stream" } }),
      (frame) => frames.push(frame),
      1_000,
    );
    await vi.advanceTimersByTimeAsync(700);
    controller?.enqueue(encoder.encode(": keepalive\n\n"));
    await vi.advanceTimersByTimeAsync(700);
    controller?.enqueue(encoder.encode("event: timeline_head\ndata: {\"kind\":\"timeline_head\"}\n\n"));
    controller?.close();
    await reading;
    expect(frames).toEqual([{ kind: "timeline_head" }]);
  } finally {
    vi.useRealTimers();
  }
});

it("reads the updating control comment without delivering it as a Chat event", async () => {
  const emit = vi.fn();
  const updating = vi.fn();
  await readLiveChatStream(new Response(": updating\n\nevent: reset\ndata: {}\n\n", {
    headers: { "Content-Type": "text/event-stream" },
  }), emit, undefined, updating);
  expect(updating).toHaveBeenCalledOnce();
  expect(emit).toHaveBeenCalledExactlyOnceWith({ kind: "reset" });
});

it("enforces the owner draft bounds and event kind through the generated validator", async () => {
  const tooLong = { kind: "runtime_draft", inbox_id: "12", block: 0, index: 0, text: "x".repeat(2049) };
  const wrongKind = { kind: "timeline_head", inbox_id: "12", block: 0, index: 0, text: "x" };
  for (const frame of [tooLong, wrongKind]) {
    await expect(readLiveChatStream(new Response(
      `event: runtime_draft\ndata: ${JSON.stringify(frame)}\n\n`,
      { headers: { "Content-Type": "text/event-stream" } },
    ), () => undefined)).rejects.toThrow("Invalid live Chat draft.");
  }
});
