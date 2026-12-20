import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { draftTimelineItems, useLiveStream } from "./use-live-stream";

const agent: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001", node: "mini", alias: "1", harness: "claude_code",
  capabilities: { submit: true, stop: true },
};
const draft = { turn: "turn-1", blocks: [{ id: "0", text: "one two" }], work: [] };
const invalidation = { kind: "snapshot_invalidated", version: 0 } as const;

it("reads the snapshot on initial invalidation and discards drafts on disconnect and page suspension", async () => {
  const reads: string[] = [];
  const refresh = vi.fn(() => { reads.push("snapshot"); return Promise.resolve(); });
  const cancel: (() => void)[] = [];
  const streams: { emit: (frame: LiveChatFrame) => void; signal: AbortSignal }[] = [];
  const session = { roster: { agents: [agent], unavailableHosts: [] } };
  const client = createLiveChatClient(
    () => session,
    () => Promise.reject(new Error("Unexpected request")),
    (_path, signal, emit) => new Promise<void>((resolve) => {
      reads.push("stream");
      streams.push({ signal, emit });
      cancel.push(resolve);
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  const { result, rerender } = renderHook(({ row }) => useLiveStream(row, client, refresh, vi.fn(), Date.now), {
    initialProps: { row: agent },
  });
  await waitFor(() => expect(streams).toHaveLength(1));
  expect(reads).toEqual(["stream"]);
  act(() => {
    streams[0].emit(invalidation);
    streams[0].emit({ kind: "draft", draft });
  });
  await waitFor(() => expect(result.current).toEqual(draft));
  expect(reads).toEqual(["stream", "snapshot"]);
  expect(draftTimelineItems(result.current, [])[0]).toMatchObject({ payload: "one two", partial: true });

  rerender({ row: { ...agent } });
  expect(streams).toHaveLength(1);
  act(() => cancel[0]());
  await waitFor(() => expect(result.current).toBeNull());
  expect(streams[0].signal.aborted).toBe(true);

  act(() => { window.dispatchEvent(new Event("pageshow")); });
  await waitFor(() => expect(streams).toHaveLength(2));
  expect(reads.slice(-2)).toEqual(["snapshot", "stream"]);
  act(() => streams[1].emit(invalidation));
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  act(() => { window.dispatchEvent(new Event("pagehide")); });
  expect(streams[1].signal.aborted).toBe(true);
  act(() => streams[1].emit({ kind: "draft", draft }));
  expect(result.current).toBeNull();
});
