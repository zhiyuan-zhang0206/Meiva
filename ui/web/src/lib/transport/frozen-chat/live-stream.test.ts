import { expect, it } from "vitest";

import { readLiveChatStream, type LiveChatFrame } from "./live-stream";

it("decodes real UTF-8 chunks and only delivers complete SSE frames", async () => {
  const frame = { kind: "runtime_draft", inbox_id: "12", block: 0, index: 0, text: "reply: é" } as const;
  const data = new TextEncoder().encode(
    `event: reset\ndata: {}\n\n: keepalive\n\nevent: runtime_draft\ndata: ${JSON.stringify(frame)}\n\nevent: timeline_head`,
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
  expect(result).toEqual([{ kind: "reset" }, frame]);
});
