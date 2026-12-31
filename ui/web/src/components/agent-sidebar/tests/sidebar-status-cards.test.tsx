import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OPEN_APP_SETTINGS_FAILED } from "@/components/app/app-settings";
import type { HostShellPayload } from "@/components/app/bridge";
import type { LiveHostUsage, LiveSubscriptionBalances } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { transport } from "@/lib/transport/tests/fake-api";
import { handlers, resetSidebarTestState, SCENARIO_NOW, wrap } from "./sidebar-test-mock";
import { ApiProvider, LiveChatViewProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { AgentSidebar } from "../index";
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  delete (window as unknown as { __MEIVA_APP__?: HostShellPayload }).__MEIVA_APP__;
  useStore.setState({ mobileSidebarOpen: false, toast: null });
});
beforeEach(() => {
  resetSidebarTestState();
  delete (window as unknown as { __MEIVA_APP__?: HostShellPayload }).__MEIVA_APP__;
  useStore.setState({ mobileSidebarOpen: false, toast: null });
});

function openStatus() {
  fireEvent.click(screen.getByLabelText("Status"));
}


describe("current Host Usage popover", () => {
  it("reads the selected Host window via the original control and labels unavailable metrics", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> => {
      if ([1, 4].includes(usage.mock.calls.length)) return Promise.reject(new Error("usage snapshot unavailable"));
      return Promise.resolve({
        scope: "live_host_usage", unavailable_hosts: [], node: "mini", window_hours: hours,
        as_of: "2026-12-13T08:25:14Z", recording_since: "2026-12-13T07:10:12Z",
        activity: { agents: hours === 24 ? 2 : 5, started: 6, completed: hours === 24 ? 4 : 2,
          failed: 1 },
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
    const activeCard = screen.getByText("Active Agents").closest("div")!;
    expect(activeCard.textContent).toBe("Active Agents2");
    expect(screen.queryByText("$0.00")).toBeNull();
    expect(screen.getByText("OpenAI API").closest("div")?.textContent).toBe("OpenAI API—");
    expect(screen.getByText("Subscription balances are unavailable.")).toBeTruthy();
    expect(screen.getByText("Attention history is unavailable.")).toBeTruthy();
    const select = screen.getByLabelText<HTMLSelectElement>("Status time window");
    expect(select.value).toBe("24");
    fireEvent.change(select, { target: { value: "6" } });
    await waitFor(() => expect(screen.getByText("Active Agents").closest("div")?.textContent).toBe("Active Agents5"));
    fireEvent.keyDown(select, { key: "Escape" });
    await waitFor(() => expect(screen.queryByText("Usage")).toBeNull());
    openStatus();
    expect(await screen.findByText("Current Agent Host usage is unavailable.")).toBeTruthy();
    expect(screen.getByText("Active Agents").closest("div")?.textContent).toBe("Active Agents—");
    expect(usage.mock.calls.map(([hours]) => hours)).toEqual([24, 24, 6, 6]);
  });

  it("shows subscription percentages, stale readings and provider resets independently of Usage", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_hosts: ["macbook-air"],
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
        scope: "live_host_usage", unavailable_hosts: ["macbook-air"], node: "mini", window_hours: hours, as_of: stamp(0),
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
    expect(screen.getByTestId("sidebar-footer").textContent).not.toMatch(/unavailable hosts|macbook-air/i);
    openStatus();
    const panel = await screen.findByRole("region", { name: "Balances" });
    expect(await screen.findByText(/0% remaining/)).toBeTruthy();
    expect(screen.getByText(/Resets in/).getAttribute("title")).toBeTruthy();
    expect(screen.getByText("Claude Code")).toBeTruthy();
    expect(screen.getByText("Antigravity · Claude and GPT models")).toBeTruthy();
    expect(screen.getByText(/45% remaining/)).toBeTruthy();
    expect(screen.getByText("Stale reading")).toBeTruthy();
    expect(screen.getAllByText("No reading available")).toHaveLength(2);
    expect(within(panel).queryByText(/(?:^|· )(?:mini|air)(?: ·|$)/)).toBeNull();
    expect(screen.getByText(/Reset time unavailable/)).toBeTruthy();
    expect(screen.queryByText(/unavailable hosts|macbook-air/i)).toBeNull();
    const select = screen.getByLabelText<HTMLSelectElement>("Status time window");
    fireEvent.change(select, { target: { value: "6" } });
    await waitFor(() => expect(usage).toHaveBeenCalledWith(6, expect.any(AbortSignal)));
    expect(panel.textContent).toContain("0% remaining");
    expect(balances).toHaveBeenCalledTimes(1);
  });

  it("renders cluster tokens and costs in LiveHostUsage when populated", async () => {
    const usage = vi.fn((hours: LiveHostUsage["window_hours"]): Promise<LiveHostUsage> =>
      Promise.resolve({
        scope: "live_host_usage", unavailable_hosts: [],
        node: "laptop-air",
        window_hours: hours,
        as_of: "2026-12-15T18:25:14Z",
        recording_since: "2026-12-15T00:00:00Z",
        activity: { agents: 3, started: 10, completed: 8, failed: 1 },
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
    expect(screen.queryByText(/Provider tokens and costs are unavailable/)).toBeNull();
  });
});

describe("subscription pacing meters", () => {
  const now = new Date(SCENARIO_NOW);
  const inMinutes = (minutes: number) => new Date(now.getTime() + minutes * 60_000).toISOString();
  const HOUR = 60;
  const DAY = 24 * HOUR;

  function renderBalances(windows: LiveSubscriptionBalances["entries"][number]["windows"]) {
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue({
      observed_at: now.toISOString(), unavailable_hosts: [],
      entries: [{ node: "main-mini", account: "id-0123456789abcdef0123456789abcdef", provider: "codex",
        observed_at: inMinutes(-1), expires_at: inMinutes(29), windows }],
    });
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { ...transport.nodeStatus, balances } }}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    openStatus();
  }

  function meter(label: string): HTMLElement {
    return screen.getByRole("meter", { name: `${label} quota used` });
  }

  function tickLeft(label: string): number | null {
    const tick = within(meter(label)).queryByTestId("quota-time-tick");
    return tick === null ? null : Number.parseFloat(tick.style.left);
  }

  it("fills the used share, writes used and remaining, and marks elapsed window time", async () => {
    renderBalances([
      { group: "default", name: "primary", duration_minutes: 5 * HOUR, remaining_percent: 85,
        resets_at: inMinutes(3 * HOUR) },
      { group: "default", name: "secondary", duration_minutes: 7 * DAY, remaining_percent: 60,
        resets_at: inMinutes(5 * DAY) },
    ]);
    await screen.findByRole("meter", { name: "7d quota used" });
    const weekly = meter("7d");
    expect(weekly.getAttribute("aria-valuenow")).toBe("40");
    expect(within(weekly).getByTestId("quota-used-fill").style.width).toBe("40%");
    expect(screen.getByText("40% used").parentElement?.textContent).toBe("40% used · 60% remaining");
    expect(screen.getByText("15% used").parentElement?.textContent).toBe("15% used · 85% remaining");
    expect(within(meter("5h")).getByTestId("quota-used-fill").style.width).toBe("15%");
    expect(tickLeft("5h")).toBeCloseTo(40);
    expect(tickLeft("7d")).toBeCloseTo((2 / 7) * 100);
    expect(weekly.getAttribute("aria-valuetext")).toBe("40% used, 28.6% of the window elapsed");
    expect(screen.getByText("Resets in 5d")).toBeTruthy();
  });
});

describe("anti-429 balance panel guards", () => {
  it("never auto-triggers manual refresh across repeated panel opens and guards manual clicks", async () => {
    const now = new Date(SCENARIO_NOW);
    const stamp = (offset: number) => new Date(now.getTime() + offset * 60_000).toISOString();
    const firstEntry: LiveSubscriptionBalances["entries"][number] = {
      node: "host-a",
      account: "managed",
      provider: "codex",
      observed_at: stamp(-5),
      expires_at: stamp(25),
      windows: [
        {
          group: "default",
          name: "primary",
          duration_minutes: 300,
          remaining_percent: 80,
          resets_at: stamp(60),
        },
      ],
    };
    const initial: LiveSubscriptionBalances = {
      observed_at: now.toISOString(),
      unavailable_hosts: [],
      entries: [firstEntry],
    };
    const updated: LiveSubscriptionBalances = {
      ...initial,
      entries: [
        {
          ...firstEntry,
          observed_at: now.toISOString(),
          expires_at: stamp(30),
          windows: [
            {
              group: "default",
              name: "primary",
              duration_minutes: 300,
              remaining_percent: 55,
              resets_at: stamp(60),
            },
          ],
        },
      ],
    };
    const balances = vi.fn<() => Promise<LiveSubscriptionBalances>>().mockResolvedValue(initial);
    let resolveRefresh!: (value: LiveSubscriptionBalances) => void;
    const refreshBalances = vi.fn<() => Promise<LiveSubscriptionBalances>>(
      () => new Promise((resolve) => { resolveRefresh = resolve; }),
    );
    const api = {
      ...transport,
      nodeStatus: { ...transport.nodeStatus, balances, refreshBalances },
    };

    for (let i = 0; i < 3; i += 1) {
      wrap(
        <ApiProvider api={api}>
          <WallClockProvider wallNow={() => now.getTime()}>
            <AgentSidebar {...handlers} />
          </WallClockProvider>
        </ApiProvider>,
      );
      openStatus();
      await screen.findByText(/80% remaining/);
      cleanup();
    }
    expect(refreshBalances).not.toHaveBeenCalled();

    wrap(
      <ApiProvider api={api}>
        <WallClockProvider wallNow={() => now.getTime()}>
          <AgentSidebar {...handlers} />
        </WallClockProvider>
      </ApiProvider>,
    );
    openStatus();
    await screen.findByText(/80% remaining/);
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "Refresh balances" });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(button.disabled).toBe(true));
    expect(refreshBalances).toHaveBeenCalledTimes(1);

    resolveRefresh(updated);
    expect(await screen.findByText(/55% remaining/)).toBeTruthy();
    await waitFor(() => expect(button.disabled).toBe(false));
  });
});

describe("release differences", () => {
  it("names each Host's release only when they differ", async () => {
    const show = (other: string) => wrap(
      <LiveChatViewProvider value={{ agents: [], loading: false, releases: { mini: "rel-aaaaaaaaaa", air: other } }}>
        <AgentSidebar {...handlers} />
      </LiveChatViewProvider>,
    );
    show("rel-0123456789");
    openStatus();
    expect(await screen.findByText("Releases differ: air rel-0123456789, mini rel-aaaaaaaaaa")).toBeTruthy();
    cleanup();
    show("rel-aaaaaaaaaa");
    openStatus();
    await screen.findByText("Usage");
    expect(screen.queryByText(/Releases differ/)).toBeNull();
  });
});

describe("sidebar footer settings button", () => {
  it("hides Settings in a plain web browser and opens native app settings directly inside the app shell", async () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.getByLabelText("Status")).toBeTruthy();
    expect(screen.queryByTestId("sidebar-settings")).toBeNull();
    cleanup();

    const invoke = vi.fn().mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("boom"));
    (window as unknown as { __MEIVA_APP__?: HostShellPayload }).__MEIVA_APP__ = { invoke };
    useStore.setState({ mobileSidebarOpen: true });
    wrap(
      <LiveChatViewProvider value={{ agents: [], loading: false, unavailableHosts: ["macbook-air"] }}>
        <AgentSidebar {...handlers} />
      </LiveChatViewProvider>,
    );
    const settingsButton = screen.getByTestId("sidebar-settings");
    expect(screen.queryByText(/unavailable hosts|macbook-air/i)).toBeNull();
    fireEvent.click(settingsButton);
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
    expect(invoke).toHaveBeenCalledWith("app_open_settings", { unavailableHosts: ["macbook-air"] });

    fireEvent.click(settingsButton);
    await waitFor(() => expect(useStore.getState().toast).toBe(OPEN_APP_SETTINGS_FAILED));
  });
});
