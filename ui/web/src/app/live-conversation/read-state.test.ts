import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import type { DocumentViewingSource } from "@/lib/layout/use-document-viewing";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";

import { useLiveReadState } from "./read-state";

const row: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  node: "mini",
  harness: "claude_code",
  alias: "42",
  capabilities: { submit: false, stop: false, advance_chat_seen: true, clear_chat_unread: true },
  chat_view: { hidden: false, unread: true, seen_seq: "9", manual_unread_revision: "4", has_open_question: false },
};

interface ViewingCase {
  readonly name: string;
  readonly visible: boolean;
  readonly focused: boolean;
  readonly viewing: boolean;
}

interface ViewingFixture {
  readonly viewing: readonly ViewingCase[];
}

const viewingFixture = JSON.parse(
  readFileSync(
    resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/notifications.json"),
    "utf8",
  ),
) as ViewingFixture;

function viewingSource(visible: boolean, focused: boolean) {
  const listeners = new Set<() => void>();
  const source: DocumentViewingSource = {
    visibilityState: () => (visible ? "visible" : "hidden"),
    hasFocus: () => focused,
    subscribe(onChange) {
      listeners.add(onChange);
      return () => listeners.delete(onChange);
    },
  };
  return {
    source,
    set(nextVisible: boolean, nextFocused: boolean) {
      visible = nextVisible;
      focused = nextFocused;
      for (const listener of [...listeners]) listener();
    },
  };
}

it("writes visible replies at the tail and clears only the marker observed on entry", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const viewing = viewingSource(true, true);
  const { result, rerender } = renderHook(
    ({ agent, latest }) => useLiveReadState(agent, latest, write, viewing.source),
    { initialProps: { agent: row, latest: "11" } },
  );
  expect(write).not.toHaveBeenCalled();

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));
  expect(write).toHaveBeenNthCalledWith(1, row.agent, {
    action: "clear_chat_unread", observed_revision: "4",
  });
  expect(write).toHaveBeenNthCalledWith(2, row.agent, {
    action: "advance_chat_seen", up_to_seq: "11",
  });

  act(() => result.current(false));
  rerender({
    agent: { ...row, chat_view: { hidden: false, unread: true, seen_seq: "11", manual_unread_revision: "5", has_open_question: false } },
    latest: "12",
  });
  expect(write).toHaveBeenCalledTimes(2);

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(3));
  expect(write).toHaveBeenLastCalledWith(row.agent, { action: "advance_chat_seen", up_to_seq: "12" });
});

it("preserves a marker set in the open conversation before its tail is visible", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const viewing = viewingSource(true, true);
  const { result, rerender } = renderHook(
    (agent: LiveChatAgent) => useLiveReadState(agent, "11", write, viewing.source),
    { initialProps: row },
  );
  rerender({
    ...row,
    chat_view: { hidden: false, unread: true, seen_seq: "9", manual_unread_revision: "5", has_open_question: false },
  });
  expect(write).not.toHaveBeenCalled();

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect(write).toHaveBeenLastCalledWith(row.agent, { action: "advance_chat_seen", up_to_seq: "11" });
});

it("clears unread on external agents via unified chat_view and when switching conversations", async () => {
  const externalA: LiveChatAgent = {
    agent: "0190a000-0000-7000-8000-000000009001",
    node: "mac-mini",
    harness: "external_mcp",
    kind: "external",
    status: "idling",
    alias: "9001",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: null, has_open_question: false },
    capabilities: {
      submit: true,
      stop: false,
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
    },
  };
  const externalB: LiveChatAgent = {
    ...externalA,
    agent: "0190a000-0000-7000-8000-000000009017",
    alias: "17",
    chat_view: { hidden: false, unread: true, seen_seq: "2", manual_unread_revision: null, has_open_question: false },
  };
  const write = vi.fn().mockResolvedValue(undefined);
  const viewing = viewingSource(true, true);
  const { result, rerender } = renderHook(
    ({ agent, latest }: { agent: LiveChatAgent; latest: string | null }) =>
      useLiveReadState(agent, latest, write, viewing.source),
    { initialProps: { agent: externalA, latest: "15" } },
  );
  expect(write).not.toHaveBeenCalled();

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledExactlyOnceWith(externalA.agent, {
    action: "advance_chat_seen", up_to_seq: "15",
  }));

  act(() => result.current(false));
  rerender({ agent: externalB, latest: "3" });
  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));
  expect(write).toHaveBeenLastCalledWith(externalB.agent, {
    action: "advance_chat_seen", up_to_seq: "3",
  });
});

it("advances seen state only for the shared viewing rule", async () => {
  for (const testCase of viewingFixture.viewing) {
    const write = vi.fn().mockResolvedValue(undefined);
    const viewing = viewingSource(testCase.visible, testCase.focused);
    const { result, unmount } = renderHook(
      ({ agent, latest }) => useLiveReadState(agent, latest, write, viewing.source),
      { initialProps: { agent: row, latest: "11" } },
    );
    act(() => result.current(true));
    await act(async () => {
      await Promise.resolve();
    });
    expect(write.mock.calls.length > 0, testCase.name).toBe(testCase.viewing);
    unmount();
  }
});

it("starts advancing when a visible window gains focus and stops when it loses it", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const viewing = viewingSource(true, false);
  const { result } = renderHook(
    ({ agent, latest }) => useLiveReadState(agent, latest, write, viewing.source),
    { initialProps: { agent: row, latest: "11" } },
  );
  act(() => result.current(true));
  await act(async () => {
    await Promise.resolve();
  });
  expect(write).not.toHaveBeenCalled();

  act(() => viewing.set(true, true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));

  act(() => viewing.set(true, false));
  act(() => result.current(false));
  act(() => result.current(true));
  await act(async () => {
    await Promise.resolve();
  });
  expect(write).toHaveBeenCalledTimes(2);

  act(() => viewing.set(false, true));
  act(() => result.current(false));
  act(() => result.current(true));
  await act(async () => {
    await Promise.resolve();
  });
  expect(write).toHaveBeenCalledTimes(2);
});

it("skips duplicate clear_chat_unread when selection already dispatched that revision", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const viewing = viewingSource(true, true);
  const isAttempted = vi.fn((agent: string, revision: string) => agent === row.agent && revision === "4");
  const { result } = renderHook(
    ({ agent, latest }) => useLiveReadState(agent, latest, write, viewing.source, isAttempted),
    { initialProps: { agent: row, latest: "11" } },
  );
  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect(write).toHaveBeenCalledWith(row.agent, { action: "advance_chat_seen", up_to_seq: "11" });
});

it("does not retry failed clear_chat_unread or advance_chat_seen when row updates on rollback", async () => {
  const write = vi.fn().mockRejectedValue(new Error("boom"));
  const viewing = viewingSource(true, true);
  const { result, rerender } = renderHook(
    ({ agent, latest }) => useLiveReadState(agent, latest, write, viewing.source),
    { initialProps: { agent: row, latest: "11" } },
  );
  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));

  // Simulate rollback creating a new row object reference with the same chat_view values.
  rerender({ agent: { ...row, chat_view: { ...row.chat_view! } }, latest: "11" });
  await act(async () => {
    await Promise.resolve();
  });
  expect(write).toHaveBeenCalledTimes(2);
});
