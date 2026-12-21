import { renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";

import { useLiveStream } from "./use-live-stream";

const row: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-00000045a121",
  node: "node-a",
  harness: "claude_code",
  alias: "1",
  capabilities: { submit: true, stop: true },
};

it("opens stream with after_rev, advances lastRevRef on item_upsert, and triggers onResync", async () => {
  const seenUrls: string[] = [];
  const emitted: LiveChatFrame[] = [];
  const onResync = vi.fn();
  const scope = { roster: { agents: [row], unavailableHosts: [] } };
  let call = 0;

  const client = createLiveChatClient(
    () => scope,
    () => Promise.reject(new Error("unexpected request")),
    async (path, _signal, emit, onActivity) => {
      call += 1;
      seenUrls.push(path);
      onActivity?.();
      if (call === 1) {
        emit({
          type: "item_upsert",
          rev: "7",
          item: {
            seq: "1",
            rev: "7",
            item_id: "item-1",
            kind: "assistant_message",
            status: "completed",
            user_facing: true,
            show_timestamp: true,
            payload: "done",
            body_state: "available",
            meta: {},
          },
        });
        emit({ type: "resync", head_seq: "9", head_rev: "99", reason: "cursor_behind" });
      }
      await Promise.resolve();
    },
  );

  renderHook(() => useLiveStream(row, client, "3", (frame) => emitted.push(frame), onResync));
  await waitFor(() => expect(onResync).toHaveBeenCalledOnce());
  expect(seenUrls[0]).toContain("after_rev=3");
  expect(emitted).toHaveLength(1);
  expect(emitted[0]).toMatchObject({ type: "item_upsert", rev: "7", item: { rev: "7", item_id: "item-1" } });
});

it("does not open a stream before afterRev is loaded", () => {
  const streamSpy = vi.fn();
  const scope = { roster: { agents: [row], unavailableHosts: [] } };
  const client = createLiveChatClient(
    () => scope,
    () => Promise.reject(new Error("unexpected request")),
    streamSpy,
  );
  renderHook(() => useLiveStream(row, client, undefined, () => undefined, () => undefined));
  expect(streamSpy).not.toHaveBeenCalled();
});
