import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";
import { useConversationAgent } from "./use-conversation-agent";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function timelineReadiness() {
  const emptyView = new RuntimeTimelinePool({ getRuntimeTimeline: vi.fn() }, () => 0).getView(null);
  const readyIds = new Set([1]);
  const listeners = new Map<number | null, () => void>();
  return {
    pool: {
      isPrewarming: (id: number | null) => id !== null && id !== 1 && !readyIds.has(id),
      getView: (id: number | null) => ({ ...emptyView, ready: id !== null && readyIds.has(id) }),
      subscribeView: (id: number | null, notify: () => void) => {
        listeners.set(id, notify);
        return () => { listeners.delete(id); };
      },
    },
    finish: (id: number) => {
      readyIds.add(id);
      listeners.get(id)?.();
    },
  };
}

it("presents a slow selection at 300 ms even while prewarming continues", () => {
  vi.useFakeTimers();
  const { pool } = timelineReadiness();
  const { result, rerender } = renderHook((id) => useConversationAgent(id, pool), { initialProps: 1 });
  rerender(2);
  act(() => { vi.advanceTimersByTime(299); });
  expect(result.current).toBe(1);
  act(() => { vi.advanceTimersByTime(1); });
  expect(result.current).toBe(2);
});

it("ignores the superseded deadline and shows only the latest selection", () => {
  vi.useFakeTimers();
  const { pool, finish } = timelineReadiness();
  const { result, rerender } = renderHook((id) => useConversationAgent(id, pool), { initialProps: 1 });
  rerender(2);
  act(() => { vi.advanceTimersByTime(100); });
  rerender(3);
  act(() => { vi.advanceTimersByTime(200); });
  expect(result.current).toBe(1);
  act(() => { finish(3); });
  expect(result.current).toBe(3);
  act(() => { finish(2); });
  expect(result.current).toBe(3);
});
