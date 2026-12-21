import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveHostUsage, LiveSubscriptionBalances } from "@/lib/contracts/types";
import { transport } from "@/lib/transport/tests/fake-api";
import { handlers, resetSidebarTestState, SCENARIO_NOW, wrap } from "./sidebar-test-mock";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { AgentSidebar } from "./index";
afterEach(() => { cleanup(); vi.useRealTimers(); });
beforeEach(resetSidebarTestState);

function openStatus() {
  fireEvent.click(screen.getByLabelText("Status"));
}

describe("StatusCards tri-state (loading / data / error)", () => {
  it("fetching without data shows a spinner in every value cell and no skeleton bar", async () => {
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

});

describe("StatusCards window selector", () => {
  it("renders the seven Usage cards", async () => {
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
        scope: "live_host_usage", unavailable_hosts: [], node: "mini", window_hours: hours,
        as_of: "2026-12-13T08:25:14Z", recording_since: "2026-12-13T07:10:12Z",
        activity: { agents: hours === 24 ? 2 : 5, started: 6, completed: hours === 24 ? 4 : 2,
          failed: 1, reconciliation_required: 1 },
        running: 1, tokens: null, cost_usd: null, subscription_cost_usd: null,
      });
    });
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage } }}>
        <AgentSidebar {...handlers} />
      </ApiProvider>,
    );
    openStatus();
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByText("Current Agent Host usage is unavailable.")).toBeTruthy();
    expect(screen.queryByText("$0.00")).toBeNull();
    fireEvent.click(retry);
    expect(await screen.findByText("Observed on mini. Provider tokens and costs are unavailable.")).toBeTruthy();
    expect(screen.queryByText(/since/i)).toBeNull();
    const agentsUsedCard = screen.getByText("Agents Used").closest("div");
    expect(agentsUsedCard?.textContent).toBe("Agents Used2");
    expect(agentsUsedCard?.parentElement?.className).toContain("grid-cols-2");
    expect(agentsUsedCard?.parentElement).toBe(screen.getByText("Tokens").closest("div")?.parentElement);
    expect(screen.queryByText("Active Agents")).toBeNull();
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
    await waitFor(() => expect(screen.getByText("Agents Used").closest("div")?.textContent).toBe("Agents Used5"));
    fireEvent.keyDown(select, { key: "Escape" });
    await waitFor(() => expect(screen.queryByText("Usage")).toBeNull());
    openStatus();
    expect(await screen.findByText("Current Agent Host usage is unavailable.")).toBeTruthy();
    expect(screen.queryByText("Agents Used")).toBeNull();
    expect(usage.mock.calls.map(([hours]) => hours)).toEqual([24, 24, 6, 6]);
  });

  it("shows subscription percentages, stale readings and provider resets independently of Usage", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_hosts: ["office-air"],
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
        scope: "live_host_usage", unavailable_hosts: [], node: "mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage, balances } }}>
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
    expect(screen.getByText("Unavailable hosts: office-air")).toBeTruthy();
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
      observed_at: now.toISOString(), unavailable_hosts: [],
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
        scope: "live_host_usage", unavailable_hosts: [], node: "main-mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage, balances } }}>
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

  it("distinguishes generated accounts by source Host and labels configured aliases", async () => {
    const now = new Date(SCENARIO_NOW);
    const expiresAt = new Date(now.getTime() + 30 * 60_000).toISOString();
    const accounts = [
      { node: "mini", account: "id-0123456789abcdef0123456789abcdef", remaining: 68 },
      { node: "air", account: "host-0123456789abcdef0123456789abcdef", remaining: 56 },
      { node: "studio", account: "work-plan", remaining: 77 },
    ];
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_hosts: [],
      entries: accounts.map(({ node, account, remaining }) => ({
        node, account, provider: "codex", observed_at: now.toISOString(), expires_at: expiresAt,
        windows: [{ group: "default", name: "primary", duration_minutes: 300,
          remaining_percent: remaining, resets_at: expiresAt }],
      })),
    });
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, balances } }}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    openStatus();
    const panel = within(await screen.findByRole("region", { name: "Balances" }));
    expect(await panel.findAllByText("Codex")).toHaveLength(2);
    expect(panel.getByText("Codex · work-plan")).toBeTruthy();
    for (const { node, remaining } of accounts) {
      expect(panel.getByText(node)).toBeTruthy();
      expect(panel.getByText(`5h · ${remaining}% remaining`)).toBeTruthy();
    }
    expect(panel.queryByText(/(?:id-|host-)0123456789abcdef/)).toBeNull();
  });

  it("hides unavailable-node notice when all displayed subscriptions have fresh readings", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(),
      unavailable_hosts: ["office-air"],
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
        scope: "live_host_usage", unavailable_hosts: [], node: "main-mini", window_hours: hours, as_of: stamp(0),
        recording_since: stamp(-120), activity: null, running: 0,
        tokens: null, cost_usd: null, subscription_cost_usd: null,
      }));
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage, balances } }}>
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
        scope: "live_host_usage", unavailable_hosts: [],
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
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage } }}>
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
    expect(screen.queryByText(/Cluster usage since/)).toBeNull();
    expect(screen.queryByText(/since/i)).toBeNull();
    expect(screen.queryByText(/Provider tokens and costs are unavailable/)).toBeNull();
  });

  it("renders live attention metrics when LiveHostUsage.attention is populated", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> =>
      Promise.resolve({
        scope: "live_host_usage", unavailable_hosts: [],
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
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, usage } }}>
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
