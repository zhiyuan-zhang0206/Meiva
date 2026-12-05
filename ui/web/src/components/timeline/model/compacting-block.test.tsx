import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen } from "@testing-library/react";
import { render as wallClockRender } from "@/lib/transport/tests/wall-clock-render";
import { ApiTestProvider } from "@/test-support/fake-api";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { LiveCompact } from "@/lib/timeline/live-compact";
import { CompactingBlock } from "./compacting-block";
import { liveClockSubscriberCount, ServerClockOffset } from "./reasoning-clock";

function renderWithQuery(ui: ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryData(["user-settings"], { "display.show_timestamp_weekday": true });
  return wallClockRender(ui, {
    wrapper: ({ children }) => (
      <ApiTestProvider><QueryClientProvider client={qc}>{children}</QueryClientProvider></ApiTestProvider>
    ),
  });
}

function liveCompact(overrides: Partial<LiveCompact> = {}): LiveCompact {
  return {
    compactId: "c1",
    startedAt: "2026-09-14T03:00:00+00:00",
    mode: "request",
    status: null,
    finishedAt: null,
    ...overrides,
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-09-14T03:00:12Z"));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("CompactingBlock", () => {
  it("renders nothing without a live compact", () => {
    renderWithQuery(<CompactingBlock />);
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });

  it("ticks the running clock from started_at", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact()} />);
    expect(screen.getByTestId("compacting-block").dataset.status).toBe("running");
    expect(screen.getByText("Compacting")).toBeTruthy();
    expect(screen.getByTestId("compacting-elapsed").textContent).toBe("12s");
    act(() => {
      vi.advanceTimersByTime(3_000);
    });
    expect(screen.getByTestId("compacting-elapsed").textContent).toBe("15s");
  });

  it("settles on success with the frozen duration", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact({ status: "success", finishedAt: "2026-09-14T03:00:24+00:00" })} />);
    expect(screen.getByTestId("compacting-block").dataset.status).toBe("success");
    expect(screen.getByText("Compacted")).toBeTruthy();
    expect(screen.getByTestId("compacting-elapsed").textContent).toBe("24s");
  });

  it("keeps a failure readable with destructive styling, then self-hides after the grace", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact({ status: "failure", finishedAt: "2026-09-14T03:00:05+00:00" })} />);
    const block = screen.getByTestId("compacting-block");
    expect(block.dataset.status).toBe("failure");
    expect(block.className).toContain("text-destructive");
    expect(block.className).toContain("border-destructive/35");
    expect(screen.getByText("Compaction failed")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(40_000);
    });
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });

  it("self-hides a success when no summary follows (grace expiry)", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact({ status: "success", finishedAt: "2026-09-14T03:00:05+00:00" })} />);
    expect(screen.getByTestId("compacting-block")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(3_000);
    });
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });

  it("stops the live clock once settled; the grace expiry still hides it", () => {
    const { rerender } = renderWithQuery(<CompactingBlock compact={liveCompact()} />);
    expect(liveClockSubscriberCount()).toBe(1);
    rerender(<CompactingBlock compact={liveCompact({ status: "success", finishedAt: "2026-09-14T03:00:10+00:00" })} />);
    expect(liveClockSubscriberCount()).toBe(0);
    act(() => {
      vi.advanceTimersByTime(7_000);
    });
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });

  it("stops the live clock when a running block self-hides after losing its terminal", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact({ startedAt: "2026-09-14T02:30:30+00:00" })} />);
    expect(screen.getByTestId("compacting-block")).toBeTruthy();
    expect(liveClockSubscriberCount()).toBe(1);
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.queryByTestId("compacting-block")).toBeNull();
    expect(liveClockSubscriberCount()).toBe(0);
  });

  it("labels a superseded run", () => {
    renderWithQuery(<CompactingBlock compact={liveCompact({ status: "replaced", finishedAt: "2026-09-14T03:00:04+00:00" })} />);
    expect(screen.getByTestId("compacting-block").dataset.status).toBe("replaced");
    expect(screen.getByText("Compaction superseded")).toBeTruthy();
  });

  it("hands over when the settled entry disappears (summary landed)", () => {
    const { rerender } = renderWithQuery(<CompactingBlock compact={liveCompact({ status: "success", finishedAt: "2026-09-14T03:00:24+00:00" })} />);
    expect(screen.getByTestId("compacting-block")).toBeTruthy();
    rerender(<CompactingBlock />);
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });

  it("evaluates grace deadline against server time using ServerClockOffset when browser clock is skewed", () => {
    vi.setSystemTime(new Date("2026-09-14T04:00:12Z"));
    renderWithQuery(
      <ServerClockOffset.Provider value={-3_600_000}>
        <CompactingBlock compact={liveCompact({ status: "success", finishedAt: "2026-09-14T03:00:10+00:00" })} />
      </ServerClockOffset.Provider>,
    );
    expect(screen.getByTestId("compacting-block")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(5_500);
    });
    expect(screen.getByTestId("compacting-block")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(screen.queryByTestId("compacting-block")).toBeNull();
  });
});
