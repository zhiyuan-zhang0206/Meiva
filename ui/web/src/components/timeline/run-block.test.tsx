import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";

import { TurnBlock } from "./run-block";
import { ServerClockOffset } from "./model/reasoning-clock";
import type { TurnSummary } from "./model/runs";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const START_MS = Date.parse("2026-12-04T05:00:00.000Z");
const END_MS = Date.parse("2026-12-04T05:00:06.000Z");

const baseSummary: TurnSummary = {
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

  it("says Working for the first second, then counts", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 400);
    render(
      <TurnBlock
        id="active-host"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        turnActive
        summary={{ ...baseSummary, endedAtMs: null }}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
    act(() => { vi.advanceTimersByTime(600); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 1s");
  });

  it("keeps the earliest start of a row while it is live, and starts over once it settled", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 5_000);
    const block = (turnActive: boolean, turnStartMs: number | null, firstStepMs: number | null) => (
      <TurnBlock
        id="row" memberIds={[]} hasDetails={firstStepMs !== null} expanded={false} onToggle={vi.fn()} liveWindow={turnActive}
        turnActive={turnActive} activeTurnStartedAtMs={turnStartMs}
        summary={{ ...baseSummary, startedAtMs: firstStepMs, endedAtMs: null }}
      />
    );
    const label = () => document.querySelector("[data-turn-header]")?.textContent;
    const { rerender } = render(block(true, START_MS, null));
    expect(label()).toBe("Working for 5s");
    rerender(block(true, null, null));
    expect(label()).toBe("Working for 5s");
    rerender(block(true, START_MS + 3_000, null));
    expect(label()).toBe("Working for 5s");
    rerender(block(true, START_MS + 3_000, START_MS + 4_000));
    act(() => { vi.advanceTimersByTime(1_000); });
    expect(label()).toBe("Working for 6s");
    rerender(block(true, null, START_MS - 2_000));
    expect(label()).toBe("Working for 8s");
    rerender(block(false, null, START_MS - 2_000));
    rerender(block(true, START_MS + 4_000, null));
    expect(label()).toBe("Working for 2s");
  });

  it.each([400, 6_000])("formats settled block duration %ims", (durationMs) => {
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
