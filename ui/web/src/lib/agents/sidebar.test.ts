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
import { STATS_WINDOW_DEFAULT, useSidebarCollapsed, useStatsWindow } from "./sidebar";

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

  it("rejects an out-of-whitelist window → default", () => {
    const { wrapper } = createSettingsRig({ "display.stats_window_hours": 999 });
    const { result } = renderHook(() => useStatsWindow(), { wrapper });
    expect(result.current.windowHours).toBe(STATS_WINDOW_DEFAULT);
  });
});
