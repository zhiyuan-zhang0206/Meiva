import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";

import { TurnBlock } from "../run-block";
import { ServerClockOffset } from "../model/reasoning-clock";
import type { TurnSummary } from "../model/runs";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const START_MS = Date.parse("2026-12-04T05:00:00.000Z");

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
  sdkCalls: [],
};

describe("TurnBlock duration", () => {
  it("shows plain Worked when server timestamps are absent", () => {
    render(
      <TurnBlock
        id="partial"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        summary={baseSummary}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked");
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("shows plain Working without fabricating a mount-time clock when the start is not known", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 10_000);
    render(
      <TurnBlock
        id="live"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        turnActive
        summary={baseSummary}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
    act(() => { vi.advanceTimersByTime(5_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
  });

  it("counts from the start, adjusted by ServerClockOffset", () => {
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
          startedAtMs={START_MS}
          summary={baseSummary}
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
        startedAtMs={START_MS}
        summary={baseSummary}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
    act(() => { vi.advanceTimersByTime(600); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 1s");
  });

  it("never counts down while a row is live, and starts over once it settled", () => {
    vi.useFakeTimers();
    vi.setSystemTime(START_MS + 5_000);
    const block = (turnActive: boolean, startMs: number | null) => (
      <TurnBlock
        id="row" memberIds={[]} hasDetails={false} expanded={false} onToggle={vi.fn()} liveWindow={turnActive}
        turnActive={turnActive} startedAtMs={startMs} summary={baseSummary}
      />
    );
    const label = () => document.querySelector("[data-turn-header]")?.textContent;
    const { rerender } = render(block(true, START_MS));
    expect(label()).toBe("Working for 5s");
    rerender(block(true, null));
    expect(label()).toBe("Working for 5s");
    rerender(block(true, START_MS + 500));
    expect(label()).toBe("Working for 5s");
    act(() => { vi.advanceTimersByTime(1_500); });
    expect(label()).toBe("Working for 6s");
    rerender(block(true, START_MS - 2_000));
    expect(label()).toBe("Working for 8s");
    rerender(block(false, START_MS - 2_000));
    rerender(block(true, START_MS + 4_000));
    expect(label()).toBe("Working for 2s");
  });

  it.each([[400, "1s"], [6_000, "6s"], [6_490, "6s"], [6_500, "7s"]])("rounds a settled block of %i ms to %s", (durationMs, label) => {
    render(
      <TurnBlock
        id="complete"
        memberIds={["1"]}
        expanded={false}
        onToggle={vi.fn()}
        startedAtMs={START_MS}
        endedAtMs={START_MS + durationMs}
        summary={baseSummary}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toBe(`Worked for ${label}`);
    expect(screen.queryByRole("img")).toBeNull();
  });
});
