import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { currentTimelineItems } from "./timeline";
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

it("deduplicates draft work and blocks against prefixed committed work items", () => {
  const committed = currentTimelineItems(undefined, [{
    timeline_key: "inbox:323",
    timeline_seq: "323",
    inbox_id: 323,
    inbox_id_decimal: "323",
    input_source: "user",
    input: "Start task",
    reply: null,
    status: "running",
    started_at: "2026-12-20T16:38:26Z",
    work_items: [
      { item_id: "agent_code:aaa111", kind: "agent_code", payload: "Read file", started_at: "2026-12-20T16:40:00Z" },
      { item_id: "agent_chat:bbb222", kind: "agent_chat", payload: "Progress update", user_facing: true, created_at: "2026-12-20T16:42:00Z" },
    ],
  }], "Unavailable", agent.agent);

  const duplicateDraft = {
    turn: "turn-323",
    work: [{ id: "agent_code:aaa111", kind: "agent_code" as const, text: "Read file", started_at: "2026-12-20T16:40:00Z", ended_at: null }],
    blocks: [{ id: "agent_chat:bbb222", text: "Progress update" }],
  };
  expect(draftTimelineItems(duplicateDraft, committed)).toEqual([]);

  const mixedDraft = {
    turn: "turn-323",
    work: [
      ...duplicateDraft.work,
      { id: "agent_code:ccc333", kind: "agent_code" as const, text: "Run check", started_at: "2026-12-20T16:43:00Z", ended_at: null },
    ],
    blocks: [
      ...duplicateDraft.blocks,
      { id: "agent_chat:ddd444", text: "Streaming reply" },
    ],
  };
  expect(draftTimelineItems(mixedDraft, committed).map(({ item_id, payload, user_facing }) => ({
    item_id, payload, user_facing,
  }))).toEqual([
    { item_id: "agent_code:ccc333", payload: "Run check", user_facing: false },
    { item_id: "host-live-draft:turn-323:agent_chat:ddd444", payload: "Streaming reply", user_facing: true },
  ]);
});
