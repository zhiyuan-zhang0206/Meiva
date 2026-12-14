import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";

import { PendingLiveActivityWindow, TurnBlock } from "./run-block";
import { ServerClockOffset } from "./model/reasoning-clock";
import type { TurnSummary } from "./model/runs";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const START_MS = Date.parse("2026-12-04T05:00:00.000Z");
const END_MS = Date.parse("2026-12-04T05:00:06.000Z");

const baseSummary: TurnSummary = {
  total: 120,
  thinking: 120,
  code: 0,
  output: 0,
  turns: 120,
  systemPrompts: 0,
  compactSummaries: 0,
  memories: 0,
  agentMessages: 0,
  systemNotes: 0,
  startedAtMs: START_MS,
  endedAtMs: END_MS,
  sdkCalls: [],
};

describe("TurnBlock expanded body", () => {
  it("renders every row in the timeline's flow, with no inner scrollport and no cap", () => {
    const memberIds = Array.from({ length: 120 }, (_, i) => `${i + 1}.0`);
    const { container } = render(
      <TurnBlock id="1.0" memberIds={memberIds} summary={baseSummary} expanded onToggle={vi.fn()}>
        {memberIds.map((id) => (
          <div key={id} data-testid="turn-row">{`Row ${id}`}</div>
        ))}
      </TurnBlock>,
    );

    expect(screen.getAllByTestId("turn-row")).toHaveLength(120);
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(screen.queryByTestId("activity-scroll-viewport")).toBeNull();
    expect(container.querySelector('[data-turn-scroll="true"]')).toBeNull();
    expect(container.querySelector('[data-timeline-spacer="turn-before"]')).toBeNull();
    expect(container.querySelector('[data-timeline-spacer="turn-after"]')).toBeNull();
    expect(container.querySelector('[class*="max-h-[var(--timeline-turn"]')).toBeNull();
  });

  it("mounts the live window's rows in the same flow while the turn runs", () => {
    const memberIds = ["1.0", "1.1"];
    render(
      <TurnBlock id="1.0" memberIds={memberIds} summary={baseSummary} expanded turnActive liveWindow onToggle={vi.fn()}>
        <div data-testid="turn-row">thinking</div>
        <div data-testid="turn-row">output</div>
      </TurnBlock>,
    );
    expect(screen.getAllByTestId("turn-row")).toHaveLength(2);
    expect(screen.queryByTestId("activity-scroll-viewport")).toBeNull();
  });

  it("renders no body while collapsed", () => {
    render(
      <TurnBlock id="1.0" memberIds={["1.0"]} summary={baseSummary} expanded={false} onToggle={vi.fn()}>
        <div data-testid="turn-row">hidden</div>
      </TurnBlock>,
    );
    expect(screen.queryByTestId("turn-row")).toBeNull();
  });
});

describe("TurnBlock server-timestamp duration (definition A)", () => {
  it("shows plain Worked when server timestamps are absent", () => {
    render(
      <TurnBlock
        id="partial"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        summary={{ ...baseSummary, startedAtMs: null, endedAtMs: null }}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked");
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("shows plain Working without fabricating a mount-time clock when both block start and active_turn_started_at are null", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 10_000);
    render(
      <TurnBlock
        id="live"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        turnActive
        activeTurnStartedAtMs={null}
        summary={{ ...baseSummary, startedAtMs: null, endedAtMs: null }}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
    act(() => { vi.advanceTimersByTime(5_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
  });

  it("counts from activeTurnStartedAtMs when the block has no item started_at yet, adjusted by ServerClockOffset", () => {
    vi.useFakeTimers();
    // Local browser clock is 10s behind server time; server is at START_MS + 4s.
    vi.setSystemTime(START_MS - 6_000);
    render(
      <ServerClockOffset.Provider value={10_000}>
        <TurnBlock
          id="live-turn"
          memberIds={["1"]}
          expanded={false}
          onToggle={vi.fn()}
          turnActive
          activeTurnStartedAtMs={START_MS}
          summary={{ ...baseSummary, startedAtMs: null, endedAtMs: null }}
        />
      </ServerClockOffset.Provider>,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 4s");
    act(() => { vi.advanceTimersByTime(3_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 7s");
  });

  it("counts PendingLiveActivityWindow purely from server active_turn_started_at without local mount fallback", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 5_000);
    const { rerender } = render(<PendingLiveActivityWindow startedAtMs={START_MS} />);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 5s");
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 7s");

    rerender(<PendingLiveActivityWindow startedAtMs={null} />);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working");
  });

  it("floors a sub-second live Owner block to one second", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 400);
    render(
      <TurnBlock
        id="active-owner"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        ownerTurn
        turnActive
        summary={{ ...baseSummary, endedAtMs: null }}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 1s");
  });

  it.each([0, 400, 6_000])("formats settled block duration %ims", (durationMs) => {
    render(
      <TurnBlock
        id="complete"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        summary={{ ...baseSummary, startedAtMs: START_MS, endedAtMs: START_MS + durationMs }}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe(
      durationMs < 1000 ? "Worked for 1s" : "Worked for 6s",
    );
    expect(screen.queryByRole("img")).toBeNull();
  });
});
