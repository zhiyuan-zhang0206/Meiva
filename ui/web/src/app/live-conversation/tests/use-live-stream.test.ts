import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { noAgentList } from "@/lib/transport/host/tests/agent-list";
import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { FakePage } from "@/lib/transport/tests/fake-page";

import { useLiveStream } from "../use-live-stream";

const row: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-00000045a121",
  node: "node-a",
  harness: "claude_code",
  alias: "1",
  capabilities: { stop: true },
};

// Every stream stays open until the page closes it.
function openStreams() {
  const streams: { url: string; signal: AbortSignal; emit: (frame: LiveChatFrame) => void }[] = [];
  const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const client = createLiveChatClient(
    () => scope,
    () => Promise.reject(new Error("unexpected request")),
    (url, signal, emit) => new Promise((_resolve, reject) => {
      streams.push({ url, signal, emit });
      signal.addEventListener("abort", () => reject(new Error("aborted")));
    }),
    noAgentList,
  );
  return { client, streams, open: () => streams.filter(({ signal }) => !signal.aborted) };
}

const upsert = (rev: string): Extract<LiveChatFrame, { type: "item_upsert" }> => ({
  type: "item_upsert",
  rev,
  item: {
    seq: "1", rev, item_id: "item-1", kind: "assistant_message", status: "completed",
    show_timestamp: true, payload: "done", body_state: "available", meta: {},
  },
});

it("closes the stream while the page is hidden and resumes from the last received revision", () => {
  const page = new FakePage();
  const { client, streams, open } = openStreams();
  const onFrame = vi.fn();
  renderHook(() => useLiveStream(row, client, page, "3", onFrame, () => undefined));
  expect(open()).toHaveLength(1);
  act(() => { streams[0].emit(upsert("7")); });

  act(() => page.show(false));
  expect(open()).toHaveLength(0);

  act(() => page.show(true));
  act(() => page.show(true));
  expect(streams).toHaveLength(2);
  expect(open()).toHaveLength(1);
  expect(streams[1].url).toContain("after_rev=7");
  act(() => { streams[1].emit(upsert("9")); });
  expect(onFrame).toHaveBeenCalledTimes(2);
});

it("resumes a cut replay from the previous complete batch", () => {
  const page = new FakePage();
  const { client, streams } = openStreams();
  renderHook(() => useLiveStream(row, client, page, "3", () => undefined, () => undefined));

  act(() => streams[0].emit({ ...upsert("7"), replay: true }));
  act(() => page.show(false));
  act(() => page.show(true));
  expect(streams[1].url).toContain("after_rev=3");

  act(() => {
    streams[1].emit({ ...upsert("7"), replay: true });
    streams[1].emit({ type: "run_state", run_status: "idle", replay_head_rev: "7", preview_turn_ids: [] });
  });
  act(() => page.show(false));
  act(() => page.show(true));
  expect(streams[2].url).toContain("after_rev=7");
});


it("holds one stream at most while tabs are switched back and forth quickly", async () => {
  const page = new FakePage();
  const { client, streams, open } = openStreams();
  const { unmount } = renderHook(() => useLiveStream(row, client, page, "3", () => undefined, () => undefined));
  for (let turn = 1; turn <= 20; turn += 1) {
    act(() => page.show(false));
    expect(open()).toHaveLength(0);
    act(() => page.show(true));
    expect(open()).toHaveLength(1);
  }
  // Both events in one render, before React has reacted to the first.
  act(() => {
    page.show(false);
    page.show(true);
  });
  await act(() => Promise.resolve());
  expect(open()).toHaveLength(1);
  expect(streams.length).toBeLessThanOrEqual(22);
  unmount();
  expect(open()).toHaveLength(0);
});

it("does not reconnect a failed stream while the page is hidden", async () => {
  const page = new FakePage();
  vi.useFakeTimers();
  try {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const connect = vi.fn(() => Promise.reject(new Error("offline")));
    const client = createLiveChatClient(() => scope, () => Promise.reject(new Error("unexpected request")), connect, noAgentList);
    renderHook(() => useLiveStream(row, client, page, "3", () => undefined, () => undefined));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(connect).toHaveBeenCalledOnce();
    act(() => page.show(false));
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(connect).toHaveBeenCalledOnce();
    act(() => page.show(true));
    expect(connect).toHaveBeenCalledTimes(2);
  } finally {
    vi.useRealTimers();
  }
});

it("reconnects from the last received revision after the Host closes the stream", async () => {
  vi.useFakeTimers();
  try {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const connect = vi.fn((url: string, _signal: AbortSignal, emit: (frame: LiveChatFrame) => void) => {
      if (url.includes("after_rev=3")) emit(upsert("7"));
      return Promise.resolve();
    });
    const client = createLiveChatClient(() => scope, () => Promise.reject(new Error("unexpected request")), connect, noAgentList);
    renderHook(() => useLiveStream(row, client, new FakePage(), "3", () => undefined, () => undefined));
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(connect).toHaveBeenCalledTimes(2);
    expect(connect.mock.calls[1][0]).toContain("after_rev=7");
  } finally {
    vi.useRealTimers();
  }
});

it("does not open a stream before afterRev is loaded", () => {
  const page = new FakePage();
  const streamSpy = vi.fn();
  const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const client = createLiveChatClient(
    () => scope,
    () => Promise.reject(new Error("unexpected request")),
    streamSpy,
    noAgentList,
  );
  renderHook(() => useLiveStream(row, client, page, undefined, () => undefined, () => undefined));
  expect(streamSpy).not.toHaveBeenCalled();
});


it("ignores a preview revision when reconnecting from an empty timeline", () => {
  const page = new FakePage();
  const { client, streams } = openStreams();
  const onFrame = vi.fn();
  renderHook(() => useLiveStream(row, client, page, "0", onFrame, () => undefined));
  const committed = upsert("9");
  const preview = { ...committed, item: { ...committed.item, item_id: "preview:turn-1:answer" } };
  act(() => streams[0].emit(preview));
  expect(onFrame).toHaveBeenCalledWith(preview);
  act(() => page.show(false));
  act(() => page.show(true));
  expect(streams[1].url).toContain("after_rev=0");
});
