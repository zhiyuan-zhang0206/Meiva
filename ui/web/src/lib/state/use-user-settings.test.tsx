// useUserSettings hook tests — query loading, server-confirmed PUT updates, error handling.

// meiva:note
// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";

import { useStore } from "./store";
import { useDebouncedSetting, useUserSettings } from "./use-user-settings";
import {
  gatewayRig,
  realNetwork, startGateway,
  type GatewayReply,
  type TestGateway,
} from "../transport/tests/api/api-provider";
import { ApiProvider } from "../transport/transport-context";

let activeGateway: TestGateway | null = null;

afterEach(async () => {
  cleanup();
  if (activeGateway !== null) {
    await activeGateway.close();
    activeGateway = null;
  }
});

async function setupSettingsGateway(
  handler: {
    onGet?: () => GatewayReply | Promise<GatewayReply>;
    onPut?: (key: string, value: unknown) => GatewayReply | Promise<GatewayReply>;
  } = {},
) {
  const gateway = await startGateway(realNetwork.createServer, async (request) => {
    if (request.method === "GET" && request.path === "/api/settings") {
      if (handler.onGet) return handler.onGet();
      return { kind: "json", body: { settings: [] } };
    }
    if (request.method === "PUT" && request.path.startsWith("/api/settings/")) {
      const key = decodeURIComponent(request.path.slice("/api/settings/".length));
      const parsed = JSON.parse(request.body) as { value: unknown };
      if (handler.onPut) return handler.onPut(key, parsed.value);
      return {
        kind: "json",
        body: {
          key,
          value: parsed.value,
          updated_at: "2026-01-01T00:00:00Z",
        },
      };
    }
    return { kind: "json", status: 404, body: { detail: "not found" } };
  });
  activeGateway = gateway;
  const rig = gatewayRig(gateway);
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <ApiProvider api={rig.api}>
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    </ApiProvider>
  );
  return { gateway, rig, qc, wrapper };
}

function putRequests(gateway: TestGateway): { key: string; value: unknown }[] {
  return gateway.requests
    .filter((req) => req.method === "PUT" && req.path.startsWith("/api/settings/"))
    .map((req) => ({
      key: decodeURIComponent(req.path.slice("/api/settings/".length)),
      value: (JSON.parse(req.body) as { value: unknown }).value,
    }));
}

describe("useUserSettings", () => {
  it("returns defaults when server returns empty", async () => {
    const { wrapper } = await setupSettingsGateway();

    const { result } = renderHook(() => useUserSettings(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.settings["display.show_timestamp_weekday"]).toBe(true);
    expect(result.current.settings["display.clock_format"]).toBe("24h");
  });

  it("merges server values over defaults", async () => {
    const { wrapper } = await setupSettingsGateway({
      onGet: () => ({
        kind: "json",
        body: {
          settings: [
            {
              key: "display.show_timestamp_weekday",
              value: false,
              updated_at: "2026-01-01T00:00:00Z",
            },
          ],
        },
      }),
    });

    const { result } = renderHook(() => useUserSettings(), { wrapper });

    await waitFor(() => {
      expect(result.current.isLoading).toBe(false);
    });

    expect(result.current.settings["display.show_timestamp_weekday"]).toBe(false);
  });

  it("leaves cached value unchanged and surfaces toast on server error", async () => {
    useStore.setState({ toast: null });
    const { wrapper } = await setupSettingsGateway({
      onPut: () => ({
        kind: "json",
        status: 500,
        body: { detail: "Server error" },
      }),
    });

    const { result } = renderHook(() => useUserSettings(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.settings["display.show_timestamp_weekday"]).toBe(true);

    act(() => {
      result.current.setSetting("display.show_timestamp_weekday", false);
    });

    await waitFor(() => {
      expect(useStore.getState().toast).toContain("Failed to save setting");
    });
    expect(result.current.settings["display.show_timestamp_weekday"]).toBe(true);
    expect(result.current.isPending).toBe(false);
  });

  it("does not mutate cache while PUT is in flight and updates only after server confirmation", async () => {
    let releasePut: (reply: GatewayReply) => void = () => undefined;
    let putArrived: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => {
      putArrived = resolve;
    });
    let serverValue = false;
    const { wrapper } = await setupSettingsGateway({
      onGet: () => ({
        kind: "json",
        body: {
          settings: serverValue
            ? [{ key: "display.show_hidden_agents", value: true, updated_at: "2026-01-01T00:00:01Z" }]
            : [],
        },
      }),
      onPut: () => {
        putArrived();
        return new Promise<GatewayReply>((resolve) => {
          releasePut = resolve;
        });
      },
    });

    const { result } = renderHook(() => useUserSettings(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.settings["display.show_hidden_agents"]).toBe(false);
    expect(result.current.isPending).toBe(false);

    await act(async () => {
      result.current.setSetting("display.show_hidden_agents", true);
      await arrived;
    });

    // While PUT is in flight: no optimistic write, and isPending reflects the in-flight mutation.
    expect(result.current.settings["display.show_hidden_agents"]).toBe(false);
    await waitFor(() => expect(result.current.isPending).toBe(true));

    serverValue = true;
    act(() => {
      releasePut({
        kind: "json",
        body: {
          key: "display.show_hidden_agents",
          value: true,
          updated_at: "2026-01-01T00:00:01Z",
        },
      });
    });

    await waitFor(() => {
      expect(result.current.settings["display.show_hidden_agents"]).toBe(true);
      expect(result.current.isPending).toBe(false);
    });
  });

  it("keeps defaults unchanged when PUT fails before the initial GET resolves", async () => {
    useStore.setState({ toast: null });
    let releasePut: (reply: GatewayReply) => void = () => undefined;
    let putArrived: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => {
      putArrived = resolve;
    });
    const { qc, wrapper } = await setupSettingsGateway({
      onGet: () => ({ kind: "hang" }),
      onPut: () => {
        putArrived();
        return new Promise<GatewayReply>((resolve) => {
          releasePut = resolve;
        });
      },
    });

    const { result } = renderHook(() => useUserSettings(), { wrapper });

    expect(result.current.settings["display.show_hidden_agents"]).toBe(false);

    await act(async () => {
      result.current.setSetting("display.show_hidden_agents", true);
      await arrived;
    });

    expect(result.current.settings["display.show_hidden_agents"]).toBe(false);
    expect(qc.getQueryData(["user-settings"])).toBeUndefined();

    act(() => {
      releasePut({ kind: "json", status: 500, body: { detail: "Server error" } });
    });

    await waitFor(() => {
      expect(useStore.getState().toast).toContain("Failed to save setting");
    });
    expect(result.current.settings["display.show_hidden_agents"]).toBe(false);
    expect(qc.getQueryData(["user-settings"])).toBeUndefined();
  });

  it("caches settings and does not refetch on every call", async () => {
    const { gateway, wrapper } = await setupSettingsGateway();

    // First render
    const { result, rerender } = renderHook(() => useUserSettings(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    const getCount = () =>
      gateway.requests.filter((r) => r.method === "GET" && r.path === "/api/settings").length;
    expect(getCount()).toBe(1);

    // Rerender — should not refetch (staleTime = 60s)
    rerender();
    expect(getCount()).toBe(1);
  });

  it("setSetting sends PUT and applies the confirmed server value", async () => {
    let saved = true;
    const { gateway, wrapper } = await setupSettingsGateway({
      onGet: () => ({
        kind: "json",
        body: {
          settings: [
            {
              key: "display.show_timestamp_weekday",
              value: saved,
              updated_at: "2026-01-01T00:00:00Z",
            },
          ],
        },
      }),
      onPut: (key, value) => {
        saved = value as boolean;
        return {
          kind: "json",
          body: { key, value, updated_at: "2026-01-01T00:00:01Z" },
        };
      },
    });

    const { result } = renderHook(() => useUserSettings(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    act(() => {
      result.current.setSetting("display.show_timestamp_weekday", false);
    });

    await waitFor(() => {
      expect(putRequests(gateway)).toEqual([
        { key: "display.show_timestamp_weekday", value: false },
      ]);
      expect(result.current.settings["display.show_timestamp_weekday"]).toBe(false);
    });
  });
});

// useDebouncedSetting — the write path for dragged DB settings (timeline
// width, force-layout sliders): local value live immediately, DB PUT
// coalesced, and a pending write flushed on unmount.
describe("useDebouncedSetting", () => {
  it("updates the local value immediately but debounces the PUT", async () => {
    const { gateway, wrapper } = await setupSettingsGateway();
    const { result } = renderHook(
      () => useDebouncedSetting("display.timeline_width_px", 800, 50),
      { wrapper },
    );
    await waitFor(() => expect(result.current[0]).toBe(800));

    act(() => result.current[1](864));
    // Local value is live immediately (for a smooth drag)…
    expect(result.current[0]).toBe(864);
    // …but the network write has not fired yet.
    expect(putRequests(gateway)).toEqual([]);

    // After the debounce window, exactly one PUT lands with the final value.
    await waitFor(() =>
      expect(putRequests(gateway)).toEqual([
        { key: "display.timeline_width_px", value: 864 },
      ]),
    );
  });

  it("coalesces a rapid burst of changes into one trailing PUT", async () => {
    const { gateway, wrapper } = await setupSettingsGateway();
    const { result } = renderHook(
      () => useDebouncedSetting("display.timeline_width_px", 800, 50),
      { wrapper },
    );
    await waitFor(() => expect(result.current[0]).toBe(800));

    act(() => result.current[1](832));
    act(() => result.current[1](864));
    act(() => result.current[1](896));

    await waitFor(() =>
      expect(putRequests(gateway)).toEqual([
        { key: "display.timeline_width_px", value: 896 },
      ]),
    );
  });

  it("flushes a pending write on unmount", async () => {
    const { gateway, wrapper } = await setupSettingsGateway();
    const { result, unmount } = renderHook(
      // Long delay so the timer never fires on its own — only the unmount flush can.
      () => useDebouncedSetting("display.timeline_width_px", 800, 10_000),
      { wrapper },
    );
    await waitFor(() => expect(result.current[0]).toBe(800));

    act(() => result.current[1](960));
    expect(putRequests(gateway)).toEqual([]);

    unmount();
    await waitFor(() =>
      expect(putRequests(gateway)).toEqual([
        { key: "display.timeline_width_px", value: 960 },
      ]),
    );
  });
});
