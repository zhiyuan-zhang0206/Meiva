import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentCost, AgentInspectStatistics, AgentUuid } from "@/lib/contracts/types";
import {
  LiveChatViewProvider,
  WallClockProvider,
  type LiveContinuationView,
} from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { renderWithProviders as render } from "@/test-support/render";

import { CurrentInspector } from "./inspector-panel";

beforeEach(() => {
  useStore.getState().setInspectorHours(24);
});
afterEach(() => {
  cleanup();
  useStore.getState().setInspectorHours(24);
});

function fixture(overrides: Partial<AgentInspectStatistics> = {}): AgentInspectStatistics {
  return {
    agent_id: 1,
    window_hours: 24,
    cost: {
      cost_usd: 0.4213,
      cost_usd_api: 0.4213,
      cost_usd_subscription: 0,
      unpriced_calls: 1,
      unpriced_calls_api: 1,
      unpriced_calls_subscription: 0,
      incomplete_usage_reports: 0,
      llm_calls: 142,
      tokens_in: 1_200_000,
      tokens_out: 84_000,
      tokens_cached: 1_100_000,
      tokens_reasoning: 5_000,
      cache_hit_pct: 91.7,
    },
    ...overrides,
  };
}

const CURRENT_AGENT_UUID: AgentUuid = "0190a000-0000-7000-8000-000000000305";

function makeLiveContinuation(
  readActivity: (hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>,
): LiveContinuationView {
  return {
    address: 405,
    agent: CURRENT_AGENT_UUID,
    generation: 0,
    label: "an agent",
    readDocument: vi.fn(),
    readActivity,
    available: true,
    loading: false,
    items: [],
    status: null,
    hasActiveWork: false,
    canSend: true,
    canStop: true,
    hasMoreOlder: false,
    loadingOlder: false,
    readerLoadingOlder: false,
    loadOlder: vi.fn(),
    submit: vi.fn(),
    stop: vi.fn(),
  };
}

describe("CurrentInspector Activity section", () => {
  const activityCost = (overrides: Partial<AgentCost>) => fixture({
    cost: {
      cost_usd: 0,
      cost_usd_api: 0,
      cost_usd_subscription: 0,
      unpriced_calls: 0,
      unpriced_calls_api: 0,
      unpriced_calls_subscription: 0,
      incomplete_usage_reports: 0,
      llm_calls: 0,
      tokens_in: 0,
      tokens_out: 0,
      tokens_cached: 0,
      tokens_reasoning: 0,
      cache_hit_pct: 0,
      ...overrides,
    },
  });

  it("renders windowed activity stats, switches windows, refreshes, and hides $0.0000 cost blocks", async () => {
    const readActivity = vi.fn((hours: number | null) => {
      if (hours === 1) {
        return Promise.resolve(
          activityCost({
            cost_usd: 0,
            cost_usd_api: 0,
            cost_usd_subscription: 0,
            unpriced_calls: 2,
            unpriced_calls_api: 0,
            unpriced_calls_subscription: 2,
            llm_calls: 2,
            tokens_in: 1200,
            tokens_out: 300,
            tokens_cached: 600,
            cache_hit_pct: 50,
          }),
        );
      }
      if (hours === null) {
        return Promise.resolve(
          activityCost({
            cost_usd: 4.25,
            cost_usd_api: 0,
            cost_usd_subscription: 4.25,
            llm_calls: 19,
            tokens_in: 50_000,
            tokens_out: 4_000,
            tokens_cached: 40_000,
            cache_hit_pct: 80,
          }),
        );
      }
      return Promise.resolve(
        activityCost({
          cost_usd: 1.5,
          cost_usd_api: 0,
          cost_usd_subscription: 1.5,
          llm_calls: 7,
          tokens_in: 20_000,
          tokens_out: 2_000,
          tokens_cached: 15_000,
          cache_hit_pct: 75,
        }),
      );
    });

    render(
      <WallClockProvider wallNow={() => 0}>
        <LiveChatViewProvider
          value={{
            loading: false,
            agents: [],
            continuation: makeLiveContinuation(readActivity),
          }}
        >
          <CurrentInspector metadata={{ node: "main-mini", harness: "claude_code" }} />
        </LiveChatViewProvider>
      </WallClockProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("inspector-cost-subscription").textContent).toBe("$1.5000"),
    );
    expect(screen.queryByText("(no data)")).toBeNull();
    expect(screen.queryByTestId("inspector-cost-api")).toBeNull();
    expect(screen.getByText("7")).toBeTruthy();
    expect(screen.getByText("75.00%")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Cost + activity window"), { target: { value: "1" } });
    await waitFor(() => expect(screen.getByText("50.00%")).toBeTruthy());
    expect(screen.queryByTestId("inspector-cost-subscription")).toBeNull();
    expect(screen.queryByTestId("inspector-cost-api")).toBeNull();
    expect(screen.getByText("2")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Cost + activity window"), { target: { value: "all" } });
    await waitFor(() =>
      expect(screen.getByTestId("inspector-cost-subscription").textContent).toBe("$4.2500"),
    );
    expect(screen.getByText("19")).toBeTruthy();
    expect(screen.getByText("80.00%")).toBeTruthy();

    const callsBefore = readActivity.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "Refresh cost and activity" }));
    await waitFor(() => expect(readActivity.mock.calls.length).toBeGreaterThan(callsBefore));
  });

  it("hides the Activity section completely when readActivity is omitted (e.g. external agents)", () => {
    const continuationWithoutActivity: LiveContinuationView = {
      ...makeLiveContinuation(vi.fn()),
      readActivity: undefined,
    };
    render(
      <WallClockProvider wallNow={() => 0}>
        <LiveChatViewProvider
          value={{
            loading: false,
            agents: [],
            continuation: continuationWithoutActivity,
          }}
        >
          <CurrentInspector metadata={{ node: "laptop-air", harness: "external_mcp" }} />
        </LiveChatViewProvider>
      </WallClockProvider>,
    );

    expect(screen.getByText("Configuration")).toBeTruthy();
    expect(screen.getByText("laptop-air")).toBeTruthy();
    expect(screen.getByText("External MCP")).toBeTruthy();
    expect(screen.queryByText("Activity")).toBeNull();
    expect(screen.queryByText("No data")).toBeNull();
    expect(screen.queryByText("Windowed inspector data unavailable")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry windowed data" })).toBeNull();
  });

  it("preserves Windowed inspector data unavailable + Retry when readActivity is supported and fails", async () => {
    const readActivity = vi
      .fn<(hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>>()
      .mockRejectedValueOnce(new Error("transient timeout"))
      .mockResolvedValueOnce(
        activityCost({
          cost_usd: 1.25,
          cost_usd_api: 1.25,
          cost_usd_subscription: 0,
          llm_calls: 4,
        }),
      );

    render(
      <WallClockProvider wallNow={() => 0}>
        <LiveChatViewProvider
          value={{
            loading: false,
            agents: [],
            continuation: makeLiveContinuation(readActivity),
          }}
        >
          <CurrentInspector metadata={{ node: "main-mini", harness: "claude_code" }} />
        </LiveChatViewProvider>
      </WallClockProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText("Windowed inspector data unavailable")).toBeTruthy(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry windowed data" }));
    await waitFor(() =>
      expect(screen.getByTestId("inspector-cost-api").textContent).toBe("$1.2500"),
    );
  });
});
