import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveHostUsage, LiveSubscriptionBalances, StatsDashboard } from "@/lib/contracts/types";
import { transport } from "@/test-support/fake-api";
import { handlers, makeAgent, resetSidebarTestState, SCENARIO_NOW, state, wrap } from "./sidebar-test-mock";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { AgentSidebar } from "./index";
afterEach(() => { cleanup(); vi.useRealTimers(); });
beforeEach(resetSidebarTestState);

function openStatus() {
  fireEvent.click(screen.getByLabelText("Status"));
}

const ZERO_ALERTS = { state: "ok" as const, firing: 0, critical: 0, error: 0, warning: 0 };

function makeStats(overrides: Partial<StatsDashboard> = {}): StatsDashboard {
  return {
    working_count: 5,
    window_hours: 24,
    tokens: { input: 12_345, output: 6_789, cache_read: 0, cache_hit_pct: 80 },
    cost_usd: 25.4,
    subscription_cost_usd: 0,
    usage_unpriced_calls: 0,
    usage_incomplete_reports: 0,
    openai_cost_usd: 12.34,
    anthropic_cost_usd: 5.67,
    google_cost_usd: 1.15,
    alerts: ZERO_ALERTS,
    plugin_stats: [],
    attention: { switches: 3, looks: 5, glances: 1, looks_without_message: 2, focused_seconds: 600, mean_look_seconds: 120, quiet_seconds: 0, messages: 4 },
    ...overrides,
  };
}

describe("StatusCards attention block", () => {
  it("shows the window's switches, glances, mean look and quiet-hours time beside the usage grid", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      attention: {
        switches: 14,
        looks: 20,
        glances: 6,
        looks_without_message: 11,
        focused_seconds: 2400,
        mean_look_seconds: 120,
        quiet_seconds: 1500,
        messages: 9,
      },
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const block = await screen.findByTestId("status-attention");
    await waitFor(() =>
      expect([...block.querySelectorAll(".grid > div")].map((card) => card.textContent)).toEqual([
        "Switches14",
        "Glances6",
        "Mean look2m",
        "Quiet-hours looking25m",
      ]),
    );
    expect(block.querySelectorAll("[title]")).toHaveLength(0);
  });

  it("distinguishes no prior look and missing quiet-hours from measured zero", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      attention: {
        switches: 0,
        looks: 0,
        glances: 0,
        looks_without_message: 0,
        focused_seconds: 0,
        mean_look_seconds: null,
        quiet_seconds: null,
        messages: 0,
      },
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const meanLook = (await screen.findByText("Mean look")).closest("div");
    await waitFor(() => expect(meanLook?.textContent).toBe("Mean look—"));
    const quiet = screen.getByText("Quiet-hours looking").closest("div");
    expect(quiet?.textContent).toBe("Quiet-hours looking—");
    expect(screen.queryByText("Time zone unset")).toBeNull();
  });
});

describe("StatusCards tri-state (loading / data / error)", () => {
  it("fetching without data shows a spinner in every value cell and no skeleton bar", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsFetching = true;
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByRole("status", { name: "Status is updating" })).toBeTruthy();
    // meiva:note
    // The seven windowed usage cards each show a
    // spinner; none of them keeps a placeholder bar shaped like a value.
    expect(document.querySelectorAll(".animate-pulse")).toHaveLength(0);
    expect(document.querySelectorAll(".animate-spin").length).toBeGreaterThanOrEqual(8);
    expect(screen.queryByText("—")).toBeNull();
  });

  it("stats has data → seven windowed usage cards show real numbers without alerts or diagnostics", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      alerts: { state: "ok" as const, firing: 3, critical: 1, error: 1, warning: 1 },
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("19.1k")).toBeTruthy();
    expect(await screen.findByText("80.00%")).toBeTruthy();
    expect(await screen.findByText("$25.40")).toBeTruthy();
    expect(await screen.findByText("$12.34")).toBeTruthy();
    expect(await screen.findByText("$5.67")).toBeTruthy();
    expect(await screen.findByText("$1.15")).toBeTruthy();
    const googleCard = screen.getByText("Google API").closest("div");
    expect(googleCard?.getAttribute("title")).toBeNull();
    const usageGrid = googleCard?.parentElement;
    expect(usageGrid?.className).toContain("grid-cols-2");
    expect(usageGrid?.children).toHaveLength(7);
    expect(usageGrid?.querySelectorAll("[title]")).toHaveLength(0);
    expect(document.querySelector(".grid-cols-3")).toBeNull();
    expect(screen.queryByTestId("status-live-alerts")).toBeNull();
    expect(screen.queryByTestId("status-diagnostics-card")).toBeNull();
    expect(screen.queryByText("Alerts")).toBeNull();
    expect(screen.queryByText("Diagnostics")).toBeNull();
    expect(screen.queryByText("Warnings / errors")).toBeNull();
    expect(screen.queryByRole("button", { name: /dismiss/i })).toBeNull();
  });

  it("unmetered cache shows N/A while tokens and cost remain visible", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      working_count: 1,
      tokens: { input: 6000, output: 0, cache_read: 0, cache_hit_pct: null },
      cost_usd: 3,
      openai_cost_usd: 1.5,
      anthropic_cost_usd: 0.5,
      google_cost_usd: 0.25,
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("N/A")).toBeTruthy();
    expect(await screen.findByText("6.0k")).toBeTruthy();
    expect(await screen.findByText("$3.00")).toBeTruthy();
    expect(screen.queryByText("0.00%")).toBeNull();
  });

  it("error without data shows retry and clicking it refetches", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsError = new Error("stats endpoint 500");
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect((await screen.findAllByText("!")).length).toBe(11);
    expect(document.querySelectorAll(".text-destructive").length).toBeGreaterThan(0);
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(retry.getAttribute("title")).toBe("stats endpoint 500");
    const reads = transport.getStatsDashboard.mock.calls.length;
    fireEvent.click(retry);
    expect(transport.getStatsDashboard.mock.calls.length).toBe(reads + 1);
  });

  it("a failing background read keeps the last numbers and labels them with the warning", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      tokens: { input: 100, output: 50, cache_read: 0, cache_hit_pct: 80 },
      cost_usd: 1,
      openai_cost_usd: 0.5,
      anthropic_cost_usd: 0.25,
      google_cost_usd: 0.1,
    });
    state.statsError = new Error("stats endpoint 500");
    vi.useFakeTimers();
    try {
      wrap(<AgentSidebar {...handlers} />);
      openStatus();
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByText("150")).toBeTruthy();
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.advanceTimersByTimeAsync(1_000);
      expect(screen.getByRole("img", { name: "stats endpoint 500" })).toBeTruthy();
      expect(screen.getByText("150")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("tokens compact: < 1000 raw, < 1M as k, >= 1M as M", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      working_count: 0,
      tokens: { input: 1_500_000, output: 0, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 0,
      openai_cost_usd: 0,
      anthropic_cost_usd: 0,
      google_cost_usd: 0,
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("1.5M")).toBeTruthy();
  });

  it("null provider cost slices (unavailable model catalog) show placeholder instead of $0.00", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      working_count: 2,
      tokens: { input: 100, output: 50, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 1.5,
      openai_cost_usd: null,
      anthropic_cost_usd: null,
      google_cost_usd: null,
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("$1.50")).toBeTruthy();
    expect(await screen.findAllByText("—")).toHaveLength(3);
    expect(screen.queryByText(/NaN/)).toBeNull();
  });
});

describe("plugin status cards", () => {
  function statsWith(pluginStats: StatsDashboard["plugin_stats"]): StatsDashboard {
    return makeStats({
      working_count: 7,
      tokens: { input: 100, output: 50, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 0,
      openai_cost_usd: 0,
      anthropic_cost_usd: 0,
      google_cost_usd: 0,
      plugin_stats: pluginStats,
    });
  }
  it("renders every structured deadline with relative text and full-time tooltip", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [{ plugin: "meiva_usage", id: "quota", label: "Quota" }];
    state.stats = statsWith([{
      plugin: "meiva_usage", id: "quota", value: "40% left", detail: "5h 80% left · 7d 40% left",
      status: "ok", updated_at: new Date(SCENARIO_NOW).toISOString(), updated_by: "main-mini",
      resets: [
        { label: "5h", resets_at: "2026-05-20T08:02:00+08:00" },
        { label: "7d", resets_at: new Date(SCENARIO_NOW + 86400_000 * 2).toISOString() },
        { label: "expired", resets_at: new Date(SCENARIO_NOW).toISOString() },
        { label: "soon", resets_at: new Date(SCENARIO_NOW + 30_000).toISOString() },
        { label: "1d+", resets_at: new Date(SCENARIO_NOW + (47 * 60 + 59) * 60_000).toISOString() },
      ],
    }]);
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    let clock = SCENARIO_NOW;
    wrap(<WallClockProvider wallNow={() => clock}><AgentSidebar {...handlers} /></WallClockProvider>);
    openStatus();
    expect(await screen.findByText("5h · resets in 2m")).toBeTruthy();
    expect(await screen.findByText("7d · resets in 2d")).toBeTruthy();
    expect(await screen.findByText("expired · awaiting refresh")).toBeTruthy();
    expect(await screen.findByText("soon · resets soon")).toBeTruthy();
    expect(await screen.findByText("1d+ · resets in 1d 23h")).toBeTruthy();
    expect(screen.getByText("5h · resets in 2m").getAttribute("title")).toMatch(/2026-05-20/);
    try {
      clock += 120_000;
      act(() => { vi.advanceTimersByTime(1000); });
      expect(screen.getByText("5h · awaiting refresh")).toBeTruthy();
    } finally { vi.useRealTimers(); }
  });
  it.each([true, false])("keeps retained-error age and deadlines coherent (stale=%s)", async (stale) => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [{ plugin: "meiva_usage", id: "snapshot", label: "Snapshot" }];
    state.stats = statsWith([{
      plugin: "meiva_usage", id: "snapshot", value: "40% left", detail: stale ? "network down" : "healthy",
      status: stale ? "error" : "ok", updated_at: new Date(SCENARIO_NOW - (stale ? 3600_000 : 0)).toISOString(),
      updated_by: "main-mini", resets: [
        { label: "5h", resets_at: new Date(SCENARIO_NOW + 120_000).toISOString() },
        { label: "7d", resets_at: new Date(SCENARIO_NOW - 120_000).toISOString() },
      ],
    }]);
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const value = await screen.findByText("40% left");
    expect(value.parentElement?.className.includes("opacity-60")).toBe(stale);
    expect(value.className.includes("text-destructive")).toBe(stale);
    expect(await screen.findByTitle(stale ? "Updated 1h ago" : "Updated just now")).toBeTruthy();
    expect(await screen.findByText("5h · resets in 2m")).toBeTruthy();
    expect(await screen.findByText("7d · awaiting refresh")).toBeTruthy();
  });
  it("a declared card renders the plugin's value and detail in the unwindowed section above Usage", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [{ plugin: "codex_usage", id: "codex-a", label: "Codex A" }];
    state.stats = statsWith([
      {
        plugin: "codex_usage",
        id: "codex-a",
        value: "Weekly reset 10-04 17:14 UTC+08:00",
        detail: "52% remaining · 0 resets available",
        status: "ok",
        updated_at: new Date().toISOString(),
        updated_by: "main-mini",
      },
    ]);
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const codex = await screen.findByText("Codex A");
    const usageHeading = await screen.findByText("Usage");
    expect(codex.compareDocumentPosition(usageHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(await screen.findByText("Weekly reset 10-04 17:14 UTC+08:00")).toBeTruthy();
    expect(await screen.findByText("52% remaining · 0 resets available")).toBeTruthy();
  });
  it("a declared card with no value row is the empty state; orphan values stay hidden", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [
      { plugin: "codex_usage", id: "codex-b", label: "Codex B" },
      { plugin: "codex_usage", id: "codex-a", label: "Codex A" },
    ];
    state.stats = statsWith([
      {
        plugin: "codex_usage",
        id: "codex-a",
        value: "71%",
        detail: null,
        status: "ok",
        updated_at: new Date().toISOString(),
        updated_by: null,
      },
      {
        plugin: "codex_usage",
        id: "retired",
        value: "orphan-value",
        detail: null,
        status: "ok",
        updated_at: new Date().toISOString(),
        updated_by: null,
      },
    ]);
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("Codex B")).toBeTruthy();
    expect(await screen.findByText("71%")).toBeTruthy();
    expect(screen.queryByText("orphan-value")).toBeNull();
    expect(await screen.findByTitle("No data yet")).toBeTruthy();
  });
  it("error status colors the value and keeps the plugin's message", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [{ plugin: "codex_usage", id: "codex-b", label: "Codex B" }];
    state.stats = statsWith([
      {
        plugin: "codex_usage",
        id: "codex-b",
        value: "!",
        detail: "token revoked",
        status: "error",
        updated_at: new Date().toISOString(),
        updated_by: null,
      },
    ]);
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect((await screen.findByText("!")).className).toContain("text-destructive");
    expect(await screen.findByText("token revoked")).toBeTruthy();
  });
  it("a stale value is dimmed and its tooltip carries the age", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.pluginStatDeclarations = [
      { plugin: "deepseek_balance", id: "balance", label: "Balance" },
    ];
    state.stats = statsWith([
      {
        plugin: "deepseek_balance",
        id: "balance",
        value: "custom-42",
        detail: null,
        status: "ok",
        updated_at: new Date(SCENARIO_NOW - 2 * 60 * 60 * 1000).toISOString(),
        updated_by: null,
      },
    ]);
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect((await screen.findByText("custom-42")).closest("div")?.className).toContain("opacity-60");
    expect(await screen.findByTitle("Updated 2h ago")).toBeTruthy();
  });
});

describe("StatusCards window selector", () => {
  it("hides stale windowed values while retaining plugin cards", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsWindowHours = 1;
    state.pluginStatDeclarations = [{ plugin: "deepseek_balance", id: "bal", label: "DeepSeek" }];
    state.stats = makeStats({
      window_hours: 24,
      cost_usd: 10.5,
      openai_cost_usd: 4.2,
      anthropic_cost_usd: 3.1,
      google_cost_usd: 1.4,
      alerts: { state: "ok" as const, firing: 2, critical: 1, error: 1, warning: 0 },
      plugin_stats: [
        {
          plugin: "deepseek_balance",
          id: "bal",
          value: "$42.80",
          detail: null,
          status: "ok",
          updated_at: new Date().toISOString(),
          updated_by: null,
        },
      ],
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("$42.80")).toBeTruthy();
    expect(await screen.findAllByText("…")).toHaveLength(11);
    expect(screen.queryAllByTitle("Updating for 1h…")).toHaveLength(0);
  });

  it("renders all seven window options including 30d with the persisted value selected", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsWindowHours = 720;
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const select = await screen.findByLabelText<HTMLSelectElement>("Status time window");
    expect(select.value).toBe("720");
    const labels = Array.from(select.options).map((o) => o.text);
    expect(labels).toEqual(["5m", "1h", "6h", "24h", "3d", "7d", "30d"]);
  });

  it("labels a retention-clamped selected window with the applied hours", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsWindowHours = 168;
    state.stats = makeStats({
      window_hours: 168,
      applied_window_hours: 84,
      tokens: { input: 100, output: 50, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 1,
      openai_cost_usd: 0.5,
      anthropic_cost_usd: 0.2,
      google_cost_usd: 0.1,
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const select = await screen.findByLabelText<HTMLSelectElement>("Status time window");
    await waitFor(() => expect(select.selectedOptions[0].text).toBe("7d · 84h"));
    expect(Array.from(select.options).find((option) => option.value === "72")?.text).toBe("3d");
  });

  it("changing the select calls setWindowHours with the numeric window value", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    const select = await screen.findByLabelText("Status time window");
    fireEvent.change(select, { target: { value: "720" } });
    await waitFor(() =>
      expect(transport.putSetting).toHaveBeenCalledWith("display.stats_window_hours", 720),
    );
  });

  it.each([
    { cost: 0, subscription: 0, api: "$0.00", sub: "$0.00", case: "both halves zero" },
    { cost: 12.5, subscription: 0, api: "$12.50", sub: "$0.00", case: "subscription half zero" },
    { cost: 0, subscription: 3.75, api: "$0.00", sub: "$3.75", case: "API half zero" },
    { cost: 10.5, subscription: 2.25, api: "$10.50", sub: "$2.25", case: "both halves non-zero" },
  ])("cost cards split API from subscription when $case", async ({ cost, subscription, api, sub }) => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.stats = makeStats({
      working_count: 1,
      tokens: { input: 1000, output: 100, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: cost,
      subscription_cost_usd: subscription,
      openai_cost_usd: null,
      anthropic_cost_usd: null,
      google_cost_usd: null,
    });
    wrap(<AgentSidebar {...handlers} />);
    openStatus();

    const apiCard = (await screen.findByText("Cost (API)")).closest("div");
    const subCard = screen.getByText("Cost (subscription)").closest("div");
    await waitFor(() => expect(apiCard?.textContent).toBe(`Cost (API)${api}`));
    expect(subCard?.textContent).toBe(`Cost (subscription)${sub}`);
    expect(apiCard?.getAttribute("title")).toBeNull();
    expect(subCard?.getAttribute("title")).toBeNull();
  });

  it("renders the seven Usage cards", async () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsWindowHours = 1;
    wrap(<AgentSidebar {...handlers} />);
    openStatus();
    expect(await screen.findByText("Usage")).toBeTruthy();
    expect(screen.queryByText("Live agents")).toBeNull();
    expect(await screen.findByText("Tokens")).toBeTruthy();
    expect(await screen.findByText("Cache hit")).toBeTruthy();
    expect(await screen.findByText("Cost (API)")).toBeTruthy();
    expect(await screen.findByText("Cost (subscription)")).toBeTruthy();
    expect(await screen.findByText("OpenAI API")).toBeTruthy();
    expect(await screen.findByText("Anthropic API")).toBeTruthy();
    expect(await screen.findByText("Google API")).toBeTruthy();
    expect(screen.queryByTestId("status-live-alerts")).toBeNull();
    expect(screen.queryByTestId("status-diagnostics-card")).toBeNull();
    expect(screen.queryByText("Alerts")).toBeNull();
    expect(screen.queryByText("Diagnostics")).toBeNull();
    expect(screen.queryByText("Warnings / errors")).toBeNull();
  });
});


describe("current Host Usage popover", () => {
  it("reads the selected Host window via the original control and labels unavailable metrics", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> => {
      if ([1, 4].includes(usage.mock.calls.length)) return Promise.reject(new Error("usage snapshot unavailable"));
      return Promise.resolve({
        scope: "live_host_usage", node: "mini", window_hours: hours,
        as_of: "2026-12-13T08:25:14Z", recording_since: "2026-12-13T07:10:12Z",
        activity: { agents: hours === 24 ? 2 : 5, started: 6, completed: hours === 24 ? 4 : 2,
          failed: 1, reconciliation_required: 1 },
        running: 1, tokens: null, cost_usd: null, subscription_cost_usd: null,
      });
    });
    state.agents = [makeAgent({ agent_id: 1 })];
    state.statsWindowHours = 1;
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage } }}>
        <AgentSidebar {...handlers} />
      </ApiProvider>,
    );
    openStatus();
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByText("Current Agent Host usage is unavailable.")).toBeTruthy();
    expect(screen.queryByText("$0.00")).toBeNull();
    fireEvent.click(retry);
    expect(await screen.findByText(/Observed on mini since/)).toBeTruthy();
    const activeAgentsCard = screen.getByText("Active Agents").closest("div");
    expect(activeAgentsCard?.textContent).toBe("Active Agents2");
    expect(activeAgentsCard?.parentElement?.className).toContain("grid-cols-2");
    expect(activeAgentsCard?.parentElement).toBe(screen.getByText("Tokens").closest("div")?.parentElement);
    expect(screen.queryByText("Agents with activity")).toBeNull();
    expect(screen.queryByText("Turns started")).toBeNull();
    expect(screen.queryByText("Turns completed")).toBeNull();
    expect(screen.queryByText("Turns failed")).toBeNull();
    expect(screen.queryByText("Turns needing review")).toBeNull();
    expect(screen.queryByText("Running now")).toBeNull();
    expect(screen.queryByText("$0.00")).toBeNull();
    expect(screen.getByText("OpenAI API").closest("div")?.textContent).toBe("OpenAI API—");
    expect(screen.getByText("Subscription balances are unavailable.")).toBeTruthy();
    expect(screen.getByText("Attention history is unavailable.")).toBeTruthy();
    expect(screen.queryByText("Switches")).toBeNull();
    const select = screen.getByLabelText<HTMLSelectElement>("Status time window");
    expect(select.value).toBe("24");
    expect(Array.from(select.options).map(({ text }) => text)).toEqual(["5m", "1h", "6h", "24h", "3d", "7d", "30d"]);
    fireEvent.change(select, { target: { value: "6" } });
    await waitFor(() => expect(screen.getByText("Active Agents").closest("div")?.textContent).toBe("Active Agents5"));
    fireEvent.keyDown(select, { key: "Escape" });
    await waitFor(() => expect(screen.queryByText("Usage")).toBeNull());
    openStatus();
    expect(await screen.findByText("Current Agent Host usage is unavailable.")).toBeTruthy();
    expect(screen.queryByText("Active Agents")).toBeNull();
    expect(usage.mock.calls.map(([hours]) => hours)).toEqual([24, 24, 6, 6]);
    expect(transport.getStatsDashboard).not.toHaveBeenCalled();
    expect(transport.putSetting).not.toHaveBeenCalled();
  });

  it("shows subscription percentages, stale readings and provider resets independently of Usage", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_nodes: ["office-air"],
      entries: [
        { node: "mini", account: "managed", provider: "codex", observed_at: stamp(-5),
          expires_at: stamp(25), windows: [
            { group: "default", name: "primary", duration_minutes: 300, remaining_percent: 0, resets_at: stamp(15) },
          ] },
        { node: "mini", account: "managed", provider: "claude", observed_at: null,
          expires_at: null, windows: [] },
        { node: "air", account: "managed", provider: "antigravity", observed_at: stamp(-90),
          expires_at: stamp(-60), windows: [
            { group: "gemini", name: "weekly", duration_minutes: 10_080, remaining_percent: 45, resets_at: null },
          ] },
      ],
    });
    const usage = vi.fn<(hours: LiveHostUsage["window_hours"]) => Promise<LiveHostUsage>>()
      .mockImplementation((hours) => Promise.resolve({
        scope: "live_host_usage", node: "mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage, balances } }}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    expect(balances).not.toHaveBeenCalled();
    openStatus();
    const panel = await screen.findByRole("region", { name: "Balances" });
    expect(await screen.findByText(/0% remaining/)).toBeTruthy();
    expect(screen.getByText(/resets in/).getAttribute("title")).toBeTruthy();
    expect(screen.getByText("Claude Code")).toBeTruthy();
    expect(screen.getByText("Antigravity · Claude and GPT models")).toBeTruthy();
    expect(screen.getByText(/45% remaining/)).toBeTruthy();
    expect(screen.getByText(/Stale reading/)).toBeTruthy();
    expect(screen.getByText(/Reset time unavailable/)).toBeTruthy();
    expect(screen.getByText("Readings unavailable from office-air.")).toBeTruthy();
    const select = screen.getByLabelText<HTMLSelectElement>("Status time window");
    fireEvent.change(select, { target: { value: "6" } });
    await waitFor(() => expect(usage).toHaveBeenCalledWith(6, expect.any(AbortSignal)));
    expect(panel.textContent).toContain("0% remaining");
    expect(balances).toHaveBeenCalledTimes(1);
  });

  it("omits reset-unavailable notices on unused 100% subscription windows", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_nodes: [],
      entries: [{
        node: "main-mini", account: "antigravity-388", provider: "antigravity",
        observed_at: stamp(-1), expires_at: stamp(29), windows: [
          { group: "gemini", name: "weekly", duration_minutes: 10_080, remaining_percent: 81.2, resets_at: stamp(300) },
          { group: "claude_gpt", name: "weekly", duration_minutes: 10_080, remaining_percent: 100, resets_at: null },
          { group: "claude_gpt", name: "session", duration_minutes: 300, remaining_percent: 100, resets_at: null },
        ],
      }],
    });
    const usage = vi.fn<(hours: LiveHostUsage["window_hours"]) => Promise<LiveHostUsage>>()
      .mockImplementation((hours) => Promise.resolve({
        scope: "live_host_usage", node: "main-mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage, balances } }}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    openStatus();
    await screen.findByRole("region", { name: "Balances" });
    expect(await screen.findByText(/81\.2% remaining/)).toBeTruthy();
    expect(screen.getByText(/7d · 100% remaining[\s\S]*5h · 100% remaining/)).toBeTruthy();
    expect(screen.queryByText(/Reset time unavailable/)).toBeNull();
    expect(screen.queryByText(/Stale reading/)).toBeNull();
  });

  it("hides unavailable-node notice when all displayed subscriptions have fresh readings", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(),
      unavailable_nodes: ["office-air"],
      entries: [
        {
          node: "main-mini", account: "managed", provider: "codex",
          observed_at: stamp(-2), expires_at: stamp(28), windows: [
            { group: "default", name: "primary", duration_minutes: 300, remaining_percent: 85, resets_at: stamp(120) },
          ],
        },
        {
          node: "main-mini", account: "managed", provider: "claude",
          observed_at: stamp(-1), expires_at: stamp(29), windows: [
            { group: "default", name: "session", duration_minutes: 300, remaining_percent: 72, resets_at: stamp(90) },
          ],
        },
        {
          node: "main-mini", account: "antigravity-388", provider: "antigravity",
          observed_at: stamp(-1), expires_at: stamp(29), windows: [
            { group: "gemini", name: "session", duration_minutes: 300, remaining_percent: 90, resets_at: stamp(180) },
            { group: "claude_gpt", name: "session", duration_minutes: 300, remaining_percent: 100, resets_at: null },
          ],
        },
      ],
    });
    const usage = vi.fn<(hours: LiveHostUsage["window_hours"]) => Promise<LiveHostUsage>>()
      .mockImplementation((hours) => Promise.resolve({
        scope: "live_host_usage", node: "main-mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage, balances } }}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    openStatus();
    await screen.findByRole("region", { name: "Balances" });
    expect(await screen.findByText(/85% remaining/)).toBeTruthy();
    expect(screen.getByText(/72% remaining/)).toBeTruthy();
    expect(screen.getByText(/90% remaining/)).toBeTruthy();
    expect(screen.queryByText(/Stale reading/)).toBeNull();
    expect(screen.queryByText(/No reading available/)).toBeNull();
    expect(screen.queryByText(/Readings unavailable from/)).toBeNull();
  });

  it("renders cluster tokens and costs in LiveHostUsage when populated", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> =>
      Promise.resolve({
        scope: "live_host_usage",
        node: "laptop-air",
        window_hours: hours,
        as_of: "2026-12-15T18:25:14Z",
        recording_since: "2026-12-15T00:00:00Z",
        activity: { agents: 3, started: 10, completed: 8, failed: 1, reconciliation_required: 0 },
        running: 2,
        tokens: { input: 12_000, output: 3_000, cache_read: 6_000, cache_hit_pct: 50 },
        cost_usd: 1.25,
        subscription_cost_usd: 4.5,
        openai_cost_usd: 1.0,
        anthropic_cost_usd: 0.25,
        google_cost_usd: 0.0,
      }),
    );
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage } }}>
        <AgentSidebar {...handlers} />
      </ApiProvider>,
    );
    openStatus();
    expect(await screen.findByText("15.0k")).toBeTruthy();
    expect(screen.getByText("50.00%")).toBeTruthy();
    expect(screen.getByText("$1.25")).toBeTruthy();
    expect(screen.getByText("$4.50")).toBeTruthy();
    expect(screen.getByText("$1.00")).toBeTruthy();
    expect(screen.getByText("$0.25")).toBeTruthy();
    expect(screen.getByText("$0.00")).toBeTruthy();
    expect(screen.getByText(/Cluster usage since/)).toBeTruthy();
    expect(screen.queryByText(/Provider tokens and costs are unavailable/)).toBeNull();
  });

  it("renders live attention metrics in frozenChat when LiveHostUsage.attention is populated", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> =>
      Promise.resolve({
        scope: "live_host_usage",
        node: "main-mini",
        window_hours: hours,
        as_of: "2026-12-15T18:25:14Z",
        recording_since: "2026-12-15T00:00:00Z",
        activity: { agents: 2, started: 4, completed: 4, failed: 0, reconciliation_required: 0 },
        running: 1,
        tokens: null,
        cost_usd: null,
        subscription_cost_usd: null,
        attention: {
          switches: 5,
          looks: 7,
          glances: 2,
          looks_without_message: 3,
          focused_seconds: 840,
          mean_look_seconds: 120,
          quiet_seconds: 300,
          messages: 4,
        },
      }),
    );
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read: vi.fn(), usage } }}>
        <AgentSidebar {...handlers} />
      </ApiProvider>,
    );
    openStatus();
    const block = await screen.findByTestId("status-attention");
    await waitFor(() =>
      expect([...block.querySelectorAll(".grid > div")].map((card) => card.textContent)).toEqual([
        "Switches5",
        "Glances2",
        "Mean look2m",
        "Quiet-hours looking5m",
      ]),
    );
    expect(block.querySelectorAll("[title]")).toHaveLength(0);
    expect(screen.queryByText("Attention history is unavailable.")).toBeNull();
  });
});
