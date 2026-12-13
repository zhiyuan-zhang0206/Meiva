import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";

import { useLiveReadState } from "./read-state";

const row: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  node: "mini",
  generation: 0,
  harness: "claude_code",
  alias: "42",
  capabilities: { submit: false, stop: false, advance_chat_seen: true, clear_chat_unread: true },
  chat_view: { hidden: false, unread: true, seen_id: "9", manual_unread_revision: "4" },
};

it("writes visible replies at the tail and clears only the marker observed on entry", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const { result, rerender } = renderHook(
    ({ agent, latest }) => useLiveReadState(agent, latest, write),
    { initialProps: { agent: row, latest: "11" } },
  );
  expect(write).not.toHaveBeenCalled();

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));
  expect(write).toHaveBeenNthCalledWith(1, row.agent, {
    action: "clear_chat_unread", observed_revision: "4",
  });
  expect(write).toHaveBeenNthCalledWith(2, row.agent, {
    action: "advance_chat_seen", up_to_id: "11",
  });

  act(() => result.current(false));
  rerender({
    agent: { ...row, chat_view: { hidden: false, unread: true, seen_id: "11", manual_unread_revision: "5" } },
    latest: "12",
  });
  expect(write).toHaveBeenCalledTimes(2);

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(3));
  expect(write).toHaveBeenLastCalledWith(row.agent, { action: "advance_chat_seen", up_to_id: "12" });
});

it("preserves a marker set in the open conversation before its tail is visible", async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const { result, rerender } = renderHook(
    (agent: LiveChatAgent) => useLiveReadState(agent, "11", write),
    { initialProps: row },
  );
  rerender({
    ...row,
    chat_view: { hidden: false, unread: true, seen_id: "9", manual_unread_revision: "5" },
  });
  expect(write).not.toHaveBeenCalled();

  act(() => result.current(true));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect(write).toHaveBeenLastCalledWith(row.agent, { action: "advance_chat_seen", up_to_id: "11" });
});
