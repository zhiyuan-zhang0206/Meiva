import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentCost, AgentInspectStatistics, AgentUuid } from "@/lib/contracts/types";
import { BACK_VISIT_REVALIDATE_MAX } from "@/lib/layout/switch-budget";
import {
  LiveChatViewProvider,
  WallClockProvider,
  type LiveContinuationView,
} from "@/lib/transport/transport-context";
import {
  cleanupInspectorTest,
  createInspectorQueryClient,
  fixture,
  getAgentInspectLive,
  getAgentInspectStatistics,
  getAgentRoster,
  liveFixture,
  QueryClientProvider,
  render,
  rosterFixture,
  setupInspectorTest,
  streamHandlers,
} from "./inspector-test-mock";




import { CurrentInspector, InspectorPanel } from "./inspector-panel";

beforeEach(setupInspectorTest);
afterEach(cleanupInspectorTest);

describe("InspectorPanel metrics and durations", () => {
  it("marks snapshot-less calls as N unpriced under the cost", async () => {
    getAgentInspectStatistics.mockResolvedValue(
      fixture({
        cost: {
          cost_usd: 0.0073,
          cost_usd_api: 0.0073,
          cost_usd_subscription: 0,
          unpriced_calls: 7,
          unpriced_calls_api: 7,
          unpriced_calls_subscription: 0,
          incomplete_usage_reports: 0,
          llm_calls: 8,
          tokens_in: 2_000_000,
          tokens_out: 0,
          tokens_cached: 2_000_000,
          tokens_reasoning: 0,
          cache_hit_pct: 100,
        },
      }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("Background Shells")).toBeTruthy());
    expect(screen.getByText("$0.0073")).toBeTruthy();
    expect(screen.getByText("7 unpriced")).toBeTruthy();
  });

  it("formats shell uptime past 24h as Xd Yh (task #824)", async () => {
    getAgentInspectLive.mockResolvedValue(
      liveFixture({
        shells: [{ id: 9, name: "long-shell", created_at: null, uptime_seconds: 24 * 86_400 + 3 * 3_600 }],
      }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("long-shell")).toBeTruthy());
    expect(screen.getByText("24d 3h")).toBeTruthy();
  });

});

describe("Cost blocks by billing mode (user ruling 2026-11-08)", () => {
  // meiva:note
  // One block per billing mode, each naming the mode in its label and the amount
  // carrying no parenthetical: `Cost (subscription)` is the list value a
  // subscription covered, `Cost (API)` the metered money owed. The assertions read
  // the metric cell's own children (label, amount, and only when the mode has
  // unpriced calls a sub-line), so a suffix riding the amount or a stray third row
  // fails here.
  // meiva:link ui/web/src/docs/frontend-components/inspector/activity.md
  const metricCell = (label: string): HTMLElement => {
    const cell = screen.getByText(label).parentElement;
    if (cell === null) throw new Error(`the ${label} metric rendered no cell`);
    return cell;
  };

  const cellRows = (label: string): (string | null)[] =>
    [...metricCell(label).children].map((child) => child.textContent);

  const activitySection = (): HTMLElement => {
    const section = screen.getByText("Activity").closest("section");
    if (section === null) throw new Error("the Activity section did not render");
    return section;
  };

  const apiCost = (unpricedCalls: number) =>
    fixture({
      cost: {
        ...fixture().cost,
        cost_usd_api: fixture().cost.cost_usd,
        unpriced_calls_api: unpricedCalls,
      },
    });

  const subscriptionCost = (unpricedCalls: number) =>
    fixture({
      cost: {
        ...fixture().cost,
        cost_usd_api: 0,
        cost_usd_subscription: fixture().cost.cost_usd,
        unpriced_calls_api: 0,
        unpriced_calls_subscription: unpricedCalls,
      },
    });

  it("names the mode in the label and keeps the amount alone on its own run", async () => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness: "claude_code" }));
    getAgentInspectStatistics.mockResolvedValue(subscriptionCost(0));
    render(<InspectorPanel agentId={1} />);
    await screen.findByText("Cost (subscription)");

    expect(cellRows("Cost (subscription)")).toEqual(["Cost (subscription)", "$0.4213"]);
    expect(activitySection().textContent).not.toMatch(/\(Subscription\)/);
    expect(screen.queryByText("Cost (API)")).toBeNull();
  });

  it("keeps a metered agent's unpriced calls on the API block's own sub-line", async () => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness: "meiva" }));
    getAgentInspectStatistics.mockResolvedValue(apiCost(3));
    render(<InspectorPanel agentId={1} />);
    await screen.findByText("Meiva");

    expect(cellRows("Cost (API)")).toEqual(["Cost (API)", "$0.4213", "3 unpriced"]);
    expect(screen.queryByText("Cost (subscription)")).toBeNull();
  });
});

describe("Inspector read ownership", () => {
  it("reconnect storms do not restart statistics, and the scheduled refresh repairs them", async () => {
    vi.useFakeTimers();
    render(<InspectorPanel agentId={1} />);
    await act(() => vi.advanceTimersByTimeAsync(20));
    expect(screen.getByText("$0.4213")).toBeTruthy();
    const changed = fixture();
    changed.cost.cost_usd = 9;
    changed.cost.cost_usd_api = 9;
    getAgentInspectStatistics.mockResolvedValue(changed);
    act(() => {
      for (let index = 0; index < 20; index++) streamHandlers.connection?.({ type: "open" });
    });
    await act(() => vi.advanceTimersByTimeAsync(20));
    expect(getAgentInspectStatistics).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(getAgentInspectStatistics).toHaveBeenCalledTimes(2);
    expect(screen.getByText("$9.0000")).toBeTruthy();
  });

  it("retains each visited agent's inspector entries for the window (back-switch cache, task #3894)", async () => {
    getAgentInspectLive.mockImplementation((id) =>
      Promise.resolve(liveFixture(id === 1 ? { agent_id: id } : { agent_id: id, shells: [] })),
    );
    getAgentInspectStatistics.mockImplementation((id) => Promise.resolve(fixture({ agent_id: id })));
    const client = createInspectorQueryClient();
    const view = renderWithBrowser(<QueryClientProvider client={client}><InspectorPanel agentId={1} /></QueryClientProvider>);
    await screen.findByText("dev-server");
    view.rerender(<QueryClientProvider client={client}><InspectorPanel agentId={2} /></QueryClientProvider>);
    await waitFor(() => expect(getAgentInspectLive).toHaveBeenCalledWith(2, expect.any(AbortSignal)));

    const inspectorEntries = () => client.getQueryCache().getAll().filter((query) => String(query.queryKey[0]).startsWith("agent-inspect"));
    await waitFor(() => expect(inspectorEntries()).toHaveLength(4));
    expect(new Set(inspectorEntries().map((query) => query.queryKey[1]))).toEqual(new Set([1, 2]));

    view.rerender(<QueryClientProvider client={client}><InspectorPanel agentId={1} /></QueryClientProvider>);
    expect(screen.getByText("dev-server")).toBeTruthy();

    view.unmount();
    expect(inspectorEntries()).toHaveLength(4);
  });

  it("a back-switch revalidates at most the two live reads and never shows a cold pending tell", async () => {
    getAgentInspectLive.mockImplementation((id) =>
      Promise.resolve(liveFixture(id === 1 ? { agent_id: id } : { agent_id: id, shells: [] })),
    );
    getAgentInspectStatistics.mockImplementation((id) => Promise.resolve(fixture({ agent_id: id })));
    const client = createInspectorQueryClient();
    const view = renderWithBrowser(<QueryClientProvider client={client}><InspectorPanel agentId={1} /></QueryClientProvider>);
    await screen.findByText("dev-server");
    view.rerender(<QueryClientProvider client={client}><InspectorPanel agentId={2} /></QueryClientProvider>);
    await waitFor(() => expect(getAgentInspectLive).toHaveBeenCalledWith(2, expect.any(AbortSignal)));

    const liveCalls = (id: number) =>
      getAgentInspectLive.mock.calls.filter(([calledId]) => calledId === id).length;
    const statsCalls = (id: number) =>
      getAgentInspectStatistics.mock.calls.filter(([calledId]) => calledId === id).length;
    const liveBefore = liveCalls(1);
    const statsBefore = statsCalls(1);

    view.rerender(<QueryClientProvider client={client}><InspectorPanel agentId={1} /></QueryClientProvider>);
    expect(screen.getByText("dev-server")).toBeTruthy();
    expect(screen.queryByLabelText("Configuration loading")).toBeNull();

    await waitFor(() => expect(liveCalls(1)).toBe(liveBefore + 1));
    const revalidated = liveCalls(1) - liveBefore + (statsCalls(1) - statsBefore);
    expect(revalidated).toBeLessThanOrEqual(BACK_VISIT_REVALIDATE_MAX);
  });
});

describe("InspectorPanel cost blocks by billing mode (user ruling 2026-11-08)", () => {
  // meiva:note
  // `cost_usd_api` and `cost_usd_subscription` are the same agent's spend split by the billing
  // mode of the loop that ran each call. A block shows only when its amount is above zero, so a
  // mode the agent never ran — and a mode whose calls were all unpriced — has no block; the one
  // that does show prints the amount alone, with no `(Subscription)` suffix riding beside it.
  const cost = (overrides: Partial<AgentCost>) => fixture({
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

  it("renders only the API block when the agent never ran a subscription harness", async () => {
    getAgentInspectStatistics.mockResolvedValue(
      cost({ cost_usd: 1.25, cost_usd_api: 1.25, llm_calls: 3 }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("$1.2500")).toBeTruthy());
    expect(screen.getByText("Cost (API)")).toBeTruthy();
    expect(screen.getByTestId("inspector-cost-api")).toBeTruthy();
    expect(screen.queryByText("Cost (subscription)")).toBeNull();
    expect(screen.queryByTestId("inspector-cost-subscription")).toBeNull();
  });

  it("renders only the subscription block when every call ran on a subscription harness", async () => {
    getAgentInspectStatistics.mockResolvedValue(
      cost({ cost_usd: 2.5, cost_usd_subscription: 2.5, llm_calls: 4 }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("$2.5000")).toBeTruthy());
    expect(screen.getByText("Cost (subscription)")).toBeTruthy();
    expect(screen.getByTestId("inspector-cost-subscription")).toBeTruthy();
    expect(screen.queryByText("Cost (API)")).toBeNull();
    expect(screen.queryByTestId("inspector-cost-api")).toBeNull();
    expect(screen.queryByText(/\(Subscription\)/)).toBeNull();
  });

  it("renders both blocks when the agent's history covers both modes", async () => {
    getAgentInspectStatistics.mockResolvedValue(
      cost({
        cost_usd: 1.75,
        cost_usd_api: 0.25,
        cost_usd_subscription: 1.5,
        llm_calls: 5,
      }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("$0.2500")).toBeTruthy());
    expect(screen.getByText("Cost (API)")).toBeTruthy();
    expect(screen.getByText("Cost (subscription)")).toBeTruthy();
    expect(screen.getByText("$1.5000")).toBeTruthy();
  });

  it("hides a zero-amount block even when that mode logged unpriced calls", async () => {
    // meiva:note
    // The amount is the whole test: a mode that spent nothing has no block, and the panel never
    // answers "$0.0000" to a question about cost (user ruling 2026-11-08, restated by 405). The
    // visible mode keeps its own unpriced note on the sub-line.
    getAgentInspectStatistics.mockResolvedValue(
      cost({
        cost_usd: 0.5,
        cost_usd_api: 0.5,
        unpriced_calls: 2,
        unpriced_calls_api: 1,
        unpriced_calls_subscription: 1,
        llm_calls: 2,
      }),
    );
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.getByText("Cost (API)")).toBeTruthy());
    expect(screen.getByText("$0.5000")).toBeTruthy();
    expect(screen.getByText("1 unpriced")).toBeTruthy();
    expect(screen.queryByText("Cost (subscription)")).toBeNull();
    expect(screen.queryByTestId("inspector-cost-subscription")).toBeNull();
    expect(screen.queryByText("$0.0000")).toBeNull();
  });
});

const CURRENT_AGENT_UUID: AgentUuid = "0190a000-0000-7000-8000-000000000405";

function makeLiveContinuation(
  readActivity: (hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>,
): LiveContinuationView {
  return {
    address: 405,
    agent: CURRENT_AGENT_UUID,
    generation: 0,
    label: "Agent #405",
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
          <CurrentInspector metadata={{ node: "macmini", harness: "claude_code" }} />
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
          <CurrentInspector metadata={{ node: "macbook-air", harness: "external_mcp" }} />
        </LiveChatViewProvider>
      </WallClockProvider>,
    );

    expect(screen.getByText("Configuration")).toBeTruthy();
    expect(screen.getByText("macbook-air")).toBeTruthy();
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
          <CurrentInspector metadata={{ node: "macmini", harness: "claude_code" }} />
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
