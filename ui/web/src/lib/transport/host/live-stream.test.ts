import { expect, it, vi } from "vitest";

import { readLiveChatStream, type LiveChatFrame } from "./live-stream";

it("decodes real UTF-8 chunks and only delivers complete SSE frames", async () => {
  const frame = { kind: "draft", draft: { turn: "turn-1", blocks: [{ id: "0", text: "reply: é" }], work: [] } } as const;
  const data = new TextEncoder().encode(
    `event: snapshot_invalidated\ndata: {"kind":"snapshot_invalidated","version":0}\n\n: keepalive\n\nevent: draft\ndata: ${JSON.stringify(frame)}\n\n`,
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
  expect(result).toEqual([{ kind: "snapshot_invalidated", version: 0 }, frame]);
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
    controller?.enqueue(encoder.encode("event: snapshot_invalidated\ndata: {\"kind\":\"snapshot_invalidated\",\"version\":1}\n\n"));
    controller?.close();
    await reading;
    expect(frames).toEqual([{ kind: "snapshot_invalidated", version: 1 }]);
  } finally {
    vi.useRealTimers();
  }
});

it("reads the updating control comment without delivering it as a Chat event", async () => {
  const emit = vi.fn();
  const updating = vi.fn();
  await readLiveChatStream(new Response(": updating\n\nevent: draft\ndata: {\"kind\":\"draft\",\"draft\":null}\n\n", {
    headers: { "Content-Type": "text/event-stream" },
  }), emit, undefined, updating);
  expect(updating).toHaveBeenCalledOnce();
  expect(emit).toHaveBeenCalledExactlyOnceWith({ kind: "draft", draft: null });
});

it("enforces the owner draft bounds and event kind through the generated validator", async () => {
  const tooLong = { kind: "draft", draft: { turn: "turn", blocks: [{ id: "0", text: "x".repeat(65_537) }], work: [] } };
  const wrongKind = { kind: "snapshot_invalidated", version: 0 };
  for (const frame of [tooLong, wrongKind]) {
    await expect(readLiveChatStream(new Response(
      `event: draft\ndata: ${JSON.stringify(frame)}\n\n`,
      { headers: { "Content-Type": "text/event-stream" } },
    ), () => undefined)).rejects.toThrow("Invalid live Chat draft.");
  }
});

it("rejects replay framing and incomplete UTF-8 or frames", async () => {
  for (const invalid of [
    'id: 3\nevent: draft\ndata: {"kind":"draft","draft":null}\n\n',
    'event: draft\ndata: {"kind":"draft","draft":null}',
    Uint8Array.of(0xc3),
  ]) {
    await expect(readLiveChatStream(new Response(invalid, {
      headers: { "Content-Type": "text/event-stream" },
    }), () => undefined)).rejects.toThrow();
  }
});
