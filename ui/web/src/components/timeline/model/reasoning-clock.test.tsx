// The shared live clock: every live timeline clock rides one interval, the
// interval exists only while a clock is live, the busy gate stops clocks when
// idle, and ServerClockOffset shifts the browser wall clock into server time.

import { act, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import {
  isLiveCode,
  isLiveExecution,
  isLiveReasoning,
  itemDurationMs,
  itemStartedAtMs,
  LiveClockGate,
  liveClockSubscriberCount,
  resetClockWarningsForTest,
  ServerClockOffset,
  useNow,
} from "./reasoning-clock";

function Clock({ id, active }: { id: string; active: boolean }) {
  const now = useNow(active);
  return <span data-testid={id}>{now}</span>;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  resetClockWarningsForTest();
});

describe("useNow shared ticker and server clock offset", () => {
  it("drives every live clock from one interval and the same timestamp", () => {
    render(
      <>
        <Clock id="a" active />
        <Clock id="b" active />
        <Clock id="c" active={false} />
      </>,
    );
    expect(liveClockSubscriberCount()).toBe(2);
    expect(vi.getTimerCount()).toBe(1);

    act(() => { vi.advanceTimersByTime(300); });
    expect(screen.getByTestId("a").textContent).toBe("1000300");
    expect(screen.getByTestId("b").textContent).toBe("1000300");
    expect(screen.getByTestId("c").textContent).toBe("1000000");
  });

  it("shifts local wall time by ServerClockOffset, including negative offsets", () => {
    const { rerender } = render(
      <ServerClockOffset.Provider value={-50_000}>
        <Clock id="a" active />
      </ServerClockOffset.Provider>,
    );
    expect(screen.getByTestId("a").textContent).toBe("950000");
    act(() => { vi.advanceTimersByTime(200); });
    expect(screen.getByTestId("a").textContent).toBe("950200");

    rerender(
      <ServerClockOffset.Provider value={12_000}>
        <Clock id="a" active />
      </ServerClockOffset.Provider>,
    );
    expect(screen.getByTestId("a").textContent).toBe("1012200");
  });

  it("removes the interval once the last live clock stops", () => {
    const { rerender, unmount } = render(<Clock id="a" active />);
    expect(vi.getTimerCount()).toBe(1);
    rerender(<Clock id="a" active={false} />);
    expect(liveClockSubscriberCount()).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
    rerender(<Clock id="a" active />);
    expect(vi.getTimerCount()).toBe(1);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not tick a live clock while the agent is not busy", () => {
    const { rerender } = render(
      <LiveClockGate value={false}>
        <Clock id="a" active />
      </LiveClockGate>,
    );
    expect(vi.getTimerCount()).toBe(0);
    act(() => { vi.advanceTimersByTime(500); });
    expect(screen.getByTestId("a").textContent).toBe("1000000");

    rerender(
      <LiveClockGate value>
        <Clock id="a" active />
      </LiveClockGate>,
    );
    act(() => { vi.advanceTimersByTime(200); });
    expect(screen.getByTestId("a").textContent).toBe("1000700");
  });
});

describe("server timestamp item predicates", () => {
  const start = "2026-12-04T05:00:00.000Z";
  const end = "2026-12-04T05:00:04.250Z";

  const base: BackendTimelineItem = {
    item_id: "4.1",
    kind: "agent_code",
    source: null,
    payload: "x = 1",
    created_at: null,
    started_at: start,
    ended_at: null,
    partial: true,
    inbound_id: null,
    show_timestamp: true,
  };

  it("marks items live iff partial=true, not interrupted, and started_at is set (done governs live state)", () => {
    expect(isLiveCode(base)).toBe(true);
    expect(isLiveCode({ ...base, partial: false, ended_at: end })).toBe(false);
    expect(isLiveCode({ ...base, partial: false, ended_at: null })).toBe(false);
    expect(isLiveCode({ ...base, interrupted: true })).toBe(false);
    expect(isLiveCode({ ...base, started_at: null })).toBe(false);

    expect(isLiveReasoning({ ...base, kind: "agent_reasoning" })).toBe(true);
    expect(isLiveReasoning({ ...base, kind: "agent_reasoning", partial: false })).toBe(false);

    expect(isLiveExecution({ ...base, kind: "code_output" })).toBe(true);
    expect(isLiveExecution({ ...base, kind: "code_output", partial: false })).toBe(false);
  });

  it("derives itemDurationMs strictly from ended_at - started_at and warns once if a done work item lacks ended_at", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(itemStartedAtMs(base)).toBe(Date.parse(start));
    expect(itemDurationMs(base)).toBeNull();
    expect(warn).not.toHaveBeenCalled();

    const historicalUntimed: BackendTimelineItem = {
      ...base,
      item_id: "hist-1",
      partial: false,
      started_at: null,
      ended_at: null,
    };
    expect(itemDurationMs(historicalUntimed)).toBeNull();
    expect(warn).not.toHaveBeenCalled();

    const doneMissingEnd: BackendTimelineItem = {
      ...base,
      item_id: "broken-done",
      partial: false,
      ended_at: null,
    };
    expect(itemDurationMs(doneMissingEnd)).toBeNull();
    expect(itemDurationMs(doneMissingEnd)).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);

    const completed: BackendTimelineItem = { ...base, partial: false, ended_at: end };
    expect(itemDurationMs(completed)).toBe(4_250);

    const inverted: BackendTimelineItem = { ...base, partial: false, started_at: end, ended_at: start };
    expect(itemDurationMs(inverted)).toBeNull();
  });

  it("never falls back to created_at when started_at is absent", () => {
    const noServerStart: BackendTimelineItem = {
      item_id: "3.0",
      kind: "agent_code",
      source: "Bash",
      payload: "print(1)",
      created_at: start,
      partial: true,
      inbound_id: null,
      show_timestamp: true,
      activity_pending: true,
    };
    expect(itemStartedAtMs(noServerStart)).toBeNull();
    expect(isLiveCode(noServerStart)).toBe(false);
  });
});
