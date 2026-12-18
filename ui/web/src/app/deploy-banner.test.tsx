import { onlineManager } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createLazyChunk } from "@/components/content/lazy-chunk";
import { Composer } from "@/components/conversation/composer";
import { DeployBanner } from "@/components/shell/deploy-banner";
import { MessagesProvider } from "@/i18n/messages-provider";
import { watchNextAssetFailures } from "@/lib/browser/system-browser";
import { fakeBrowser } from "@/lib/browser/testing";
import type { AgentUuid } from "@/lib/contracts/types";
import { createDeployState, DeployStateContext, RELEASE_HEADER } from "@/lib/transport/deploy-state";
import { renderWithProviders } from "@/test-support/render";

const agent = "0190a000-0000-7000-8000-00000000f00d" as AgentUuid;

function mount({
  browser = fakeBrowser({ session: {} }),
  draft = false,
  locale = "en",
}: { browser?: ReturnType<typeof fakeBrowser>; draft?: boolean; locale?: "en" | "zh" } = {}) {
  const state = createDeployState("rel-first");
  const reload = vi.fn();
  const reconnect = vi.fn(() => Promise.resolve());
  const webRelease = vi.fn(() => Promise.resolve("rel-second"));
  const http = state.observe({ fetch: (path) => Promise.resolve(new Response(null, {
    headers: { [RELEASE_HEADER]: path.endsWith("/first") ? "rel-first" : "rel-second" },
  })) });
  const view = renderWithProviders(
    <MessagesProvider deployLocale={locale}>
      <DeployStateContext.Provider value={state}>
        <DeployBanner state={state} locale={locale} reconnect={reconnect} webRelease={webRelease} reload={reload} />
        {draft && <Composer
          mode="idle"
          draftAddress={agent}
          diagnostics={{ error: vi.fn(), warn: vi.fn() }}
          onSend={vi.fn(() => Promise.resolve(true))}
          onStop={vi.fn()}
        />}
      </DeployStateContext.Provider>
    </MessagesProvider>,
    { browser },
  );
  return {
    ...view,
    state,
    reload,
    reconnect,
    webRelease,
    gateway: async (release: "first" | "second") => {
      await act(async () => { await http.fetch(`/api/${release}`, {}); });
    },
  };
}

const advance = async (ms: number) => {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
};

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
  vi.useRealTimers();
});

it("announces a planned update, pauses reads, and clears after reconnecting to the same release", async () => {
  const { state, reconnect, gateway } = mount({ locale: "zh" });
  expect(screen.queryByRole("status")).toBeNull();
  act(() => state.updating());
  expect(screen.getByRole("status").textContent).toBe("Meiva \u6b63\u5728\u66f4\u65b0\u2026");
  expect(onlineManager.isOnline()).toBe(false);
  act(() => state.disconnected());
  expect(screen.getByRole("status").textContent).toMatch(/^Meiva/);

  reconnect.mockImplementationOnce(async () => { await gateway("first"); });
  await advance(1_000);
  expect(reconnect).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("status")).toBeNull();
  expect(onlineManager.isOnline()).toBe(true);
});

it("backs off after an unannounced drop and shows the new release on reconnect", async () => {
  const { state, reconnect, gateway, reload } = mount();
  reconnect.mockRejectedValueOnce(new TypeError("Offline"));
  reconnect.mockImplementationOnce(async () => { await gateway("second"); });
  act(() => state.disconnected());
  expect(screen.getByRole("status").textContent).toBe("Connection lost. Reconnecting…");
  await advance(2_000);
  expect(reconnect).toHaveBeenCalledTimes(1);
  await advance(1_000);
  expect(reconnect).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("status").textContent).toBe("Updated to a new version");
  await advance(400);
  expect(reload).toHaveBeenCalledTimes(1);
});

it("detects a different release on an ordinary API response and waits for its Web process", async () => {
  const { gateway, reload, webRelease } = mount();
  webRelease.mockResolvedValueOnce("rel-first");
  await gateway("second");
  expect(screen.getByRole("status").textContent).toBe("Updated to a new version");
  await advance(400);
  expect(webRelease).toHaveBeenCalledTimes(1);
  expect(reload).not.toHaveBeenCalled();
  await advance(1_000);
  expect(reload).toHaveBeenCalledTimes(1);
});

it("refreshes only on click with a draft and restores the composer text", async () => {
  const browser = fakeBrowser({ session: {} });
  const view = mount({ browser, draft: true });
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Unsent text" } });
  await view.gateway("second");
  await advance(4_000);
  expect(view.reload).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await advance(1);
  expect(view.reload).toHaveBeenCalledOnce();

  view.unmount();
  mount({ browser, draft: true });
  expect(screen.getByRole<HTMLInputElement>("textbox").value).toBe("Unsent text");
});

it("guards automatic reloads once per release across mounts", async () => {
  const browser = fakeBrowser({ session: {} });
  const first = mount({ browser });
  await first.gateway("second");
  await advance(400);
  expect(first.reload).toHaveBeenCalledOnce();
  first.unmount();

  const second = mount({ browser });
  await second.gateway("second");
  await advance(400);
  expect(second.reload).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Refresh" })).toBeTruthy();
});

it("handles a failed Next.js asset without waiting for a changed API header", async () => {
  const { state, reload } = mount();
  const unwatch = watchNextAssetFailures(state.failedAsset);
  const script = document.createElement("script");
  script.type = "application/json";
  document.body.appendChild(script);
  try {
    script.src = "/unrelated.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.queryByRole("status")).toBeNull();

    script.src = "/_next/static/chunks/stale.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.getByRole("status").textContent).toBe("Updated to a new version");
    await advance(400);
    expect(reload).toHaveBeenCalledOnce();
  } finally {
    unwatch();
    script.remove();
  }
});

it("handles a failed dynamic import for a Next.js asset", async () => {
  const { state } = mount();
  const unwatch = watchNextAssetFailures(state.failedAsset);
  try {
    const reason = new TypeError(`Failed to fetch dynamically imported module: ${location.origin}/_next/static/old.js`);
    const chunk = createLazyChunk({ name: "test", importModule: () => Promise.reject(reason), report: vi.fn() });
    await act(async () => {
      await expect(chunk.load()).rejects.toThrow(reason);
    });
    expect(screen.getByRole("status").textContent).toBe("Updated to a new version");
  } finally {
    unwatch();
  }
});
