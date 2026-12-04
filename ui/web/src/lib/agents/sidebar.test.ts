// meiva:note
// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { USER_SETTING_DEFAULTS, type StatsDashboard } from "../contracts/types";
import { SETTINGS_QUERY_KEY } from "../state/use-user-settings";
import type { Api } from "../transport/api";
import { cacheOnlyApi } from "../transport/tests/api/api-provider";
import { ApiProvider } from "../transport/transport-context";
import {
  STATS_WINDOW_DEFAULT,
  useSidebarCollapsed,
  useStatsDashboard,
  useStatsWindow,
} from "./sidebar";

const getStatsDashboard = vi.fn<(hours: number, signal?: AbortSignal) => Promise<StatsDashboard>>();

afterEach(() => {
  cleanup();
  getStatsDashboard.mockReset();
  vi.useRealTimers();
});

function createSettingsRig(initial: Record<string, unknown> = {}) {
  const putCalls: { key: string; value: unknown }[] = [];
  const stored: Record<string, unknown> = { ...initial };
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(SETTINGS_QUERY_KEY, {
    ...USER_SETTING_DEFAULTS,
    ...stored,
  });
  const testApi: Api = {
    ...cacheOnlyApi(),
    getSettings: () =>
      Promise.resolve({
        settings: Object.entries(stored).map(([key, value]) => ({
          key,
          value,
          updated_at: "2026-01-01T00:00:00Z",
        })),
      }),
    putSetting: (key: string, value: unknown) => {
      putCalls.push({ key, value });
      stored[key] = value;
      return Promise.resolve({
        key,
        value,
        updated_at: "2026-01-01T00:00:00Z",
      });
    },
    getStatsDashboard,
  };
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(
      ApiProvider,
      { api: testApi },
      createElement(QueryClientProvider, { client }, children),
    );
  return { wrapper, putCalls, client };
}

describe("useSidebarCollapsed", () => {
  it("setCollapsed writes display.sidebar_collapsed", async () => {
    const { wrapper, putCalls } = createSettingsRig();
    const { result } = renderHook(() => useSidebarCollapsed(), { wrapper });
    act(() => result.current.setCollapsed(true));
    await waitFor(() => {
      expect(putCalls.at(-1)).toEqual({
        key: "display.sidebar_collapsed",
        value: true,
      });
    });
  });
});

describe("useStatsWindow (DB-backed, validated)", () => {
  it("keeps the valid five-minute and thirty-day windows", () => {
    const fiveMin = createSettingsRig({ "display.stats_window_hours": 0 });
    expect(renderHook(() => useStatsWindow(), { wrapper: fiveMin.wrapper }).result.current.windowHours).toBe(0);
    const thirtyDay = createSettingsRig({ "display.stats_window_hours": 720 });
    expect(renderHook(() => useStatsWindow(), { wrapper: thirtyDay.wrapper }).result.current.windowHours).toBe(720);
  });

  it("rejects an out-of-whitelist window → default", () => {
    const { wrapper } = createSettingsRig({ "display.stats_window_hours": 999 });
    const { result } = renderHook(() => useStatsWindow(), { wrapper });
    expect(result.current.windowHours).toBe(STATS_WINDOW_DEFAULT);
  });
});

describe("useStatsDashboard shared polling", () => {
  it("uses one 30s cadence for staggered observers of the same page cache", async () => {
    vi.useFakeTimers();
    getStatsDashboard.mockResolvedValue({
      working_count: 1,
      window_hours: 24,
      tokens: { input: 0, output: 0, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 0,
      subscription_cost_usd: 0,
      usage_unpriced_calls: 0,
      usage_incomplete_reports: 0,
      openai_cost_usd: 0,
      anthropic_cost_usd: 0,
      google_cost_usd: 0,
      alerts: { state: "ok" as const, firing: 0, critical: 0, error: 0, warning: 0 },
      plugin_stats: [],
      attention: { switches: 0, looks: 0, glances: 0, looks_without_message: 0, focused_seconds: 0, mean_look_seconds: null, quiet_seconds: 0, messages: 0 },
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const testApi: Api = { ...cacheOnlyApi(), getStatsDashboard };
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(
        ApiProvider,
        { api: testApi },
        createElement(QueryClientProvider, { client: queryClient }, children),
      );

    const first = renderHook(() => useStatsDashboard(24), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(1);
    expect(getStatsDashboard).toHaveBeenNthCalledWith(1, 24, expect.any(AbortSignal));

    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    const second = renderHook(() => useStatsDashboard(24), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(2);
    expect(getStatsDashboard).toHaveBeenNthCalledWith(2, 24);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(3);

    first.unmount();
    second.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(getStatsDashboard).toHaveBeenCalledTimes(3);
  });

  it("backs consecutive failed polls off and snaps back on success (task #3895)", async () => {
    vi.useFakeTimers();
    getStatsDashboard.mockRejectedValue(new Error("stats endpoint 503"));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, retryDelay: 0 } },
    });
    const testApi: Api = { ...cacheOnlyApi(), getStatsDashboard };
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(
        ApiProvider,
        { api: testApi },
        createElement(QueryClientProvider, { client: queryClient }, children),
      );

    const hook = renderHook(() => useStatsDashboard(24), { wrapper });
    const tick = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await vi.advanceTimersByTimeAsync(1_500); // let a scheduled retry land
      });

    await tick(0);
    expect(getStatsDashboard).toHaveBeenCalledTimes(2); // mount fetch + its retry

    // Four minutes of persistent failure. A fixed 30s cadence would run ~8
    // coordinator ticks (two attempts each); the 30→60→120→240 backoff must
    // hold the total far below that.
    await tick(240_000);
    const failedPhaseCalls = getStatsDashboard.mock.calls.length;
    expect(failedPhaseCalls).toBeGreaterThanOrEqual(4);
    expect(failedPhaseCalls).toBeLessThanOrEqual(10);

    // Recovery: the first succeeding poll resets the cadence to 30s, so the
    // ticks after it resume at the plain interval.
    getStatsDashboard.mockResolvedValue({
      working_count: 1,
      window_hours: 24,
      tokens: { input: 0, output: 0, cache_read: 0, cache_hit_pct: 0 },
      cost_usd: 0,
      subscription_cost_usd: 0,
      usage_unpriced_calls: 0,
      usage_incomplete_reports: 0,
      openai_cost_usd: 0,
      anthropic_cost_usd: 0,
      google_cost_usd: 0,
      alerts: { state: "ok" as const, firing: 0, critical: 0, error: 0, warning: 0 },
      plugin_stats: [],
      attention: { switches: 0, looks: 0, glances: 0, looks_without_message: 0, focused_seconds: 0, mean_look_seconds: null, quiet_seconds: 0, messages: 0 },
    });
    await tick(240_000);
    const afterSuccess = getStatsDashboard.mock.calls.length;
    expect(afterSuccess).toBeGreaterThanOrEqual(failedPhaseCalls + 1);
    await tick(60_000);
    expect(getStatsDashboard.mock.calls.length).toBeGreaterThanOrEqual(afterSuccess + 1);
    hook.unmount();
  });

  it("retries one failed request and exposes the error", async () => {
    const failure = new Error("stats endpoint 500");
    getStatsDashboard.mockRejectedValue(failure);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
    const testApi: Api = { ...cacheOnlyApi(), getStatsDashboard };
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(
        ApiProvider,
        { api: testApi },
        createElement(QueryClientProvider, { client: queryClient }, children),
      );

    const hook = renderHook(() => useStatsDashboard(24), { wrapper });
    await waitFor(() => expect(hook.result.current.error).toBe(failure));

    expect(getStatsDashboard).toHaveBeenCalledTimes(2);
    expect(hook.result.current.isFetching).toBe(false);
    hook.unmount();
  });
});
