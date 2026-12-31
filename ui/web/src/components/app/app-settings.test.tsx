import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useStore } from "@/lib/state/store";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";

import {
  AppSettingsShortcut,
  AppUpdateBanner,
  OPEN_APP_SETTINGS_FAILED,
  type AppUpdatePrompt,
} from "./app-settings";
import type { HostShellPayload } from "./bridge";

interface HostWindow {
  __MEIVA_APP__?: HostShellPayload;
}

beforeEach(() => {
  delete (window as unknown as HostWindow).__MEIVA_APP__;
  useStore.setState({ mobileSidebarOpen: false, toast: null });
});

afterEach(() => {
  cleanup();
  delete (window as unknown as HostWindow).__MEIVA_APP__;
  useStore.setState({ mobileSidebarOpen: false, toast: null });
});

describe("AppSettingsShortcut", () => {
  it("ignores Cmd/Ctrl+, in a plain web browser", () => {
    render(<AppSettingsShortcut />);
    const metaEvent = new KeyboardEvent("keydown", { key: ",", metaKey: true, cancelable: true });
    const ctrlEvent = new KeyboardEvent("keydown", { key: ",", ctrlKey: true, cancelable: true });
    window.dispatchEvent(metaEvent);
    window.dispatchEvent(ctrlEvent);
    expect(metaEvent.defaultPrevented).toBe(false);
    expect(ctrlEvent.defaultPrevented).toBe(false);
  });

  it("opens native app settings directly on Cmd/Ctrl+, and reports failure via toast", async () => {
    const invoke = vi.fn().mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("boom"));
    (window as unknown as HostWindow).__MEIVA_APP__ = { invoke };
    useStore.setState({ mobileSidebarOpen: true });

    render(
      <LiveChatViewProvider value={{ agents: [], loading: false, unavailableHosts: ["macbook-air"] }}>
        <AppSettingsShortcut />
      </LiveChatViewProvider>,
    );
    fireEvent.keyDown(window, { key: ",", metaKey: true });
    expect(invoke).toHaveBeenCalledWith("app_open_settings", { unavailableHosts: ["macbook-air"] });
    expect(useStore.getState().mobileSidebarOpen).toBe(false);

    fireEvent.keyDown(window, { key: ",", ctrlKey: true });
    await waitFor(() => expect(useStore.getState().toast).toBe(OPEN_APP_SETTINGS_FAILED));
  });
});

describe("AppUpdateBanner", () => {

  it("renders the available update in normal document flow and wires install and dismiss", () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    const install = vi.fn();
    const dismiss = vi.fn();
    const update: AppUpdatePrompt = {
      status: "available",
      versionName: "1.0.0",
      versionCode: 4003,
      text: "Meiva 1.0.0 (build 4003) is available",
      actionLabel: "Update",
      downloadPage: "https://example.com/download",
      install,
      dismiss,
    };
    (window as unknown as HostWindow).__MEIVA_APP__ = { invoke };
    render(<AppUpdateBanner />);
    expect(screen.queryByRole("region", { name: "App update" })).toBeNull();

    act(() => {
      (window as unknown as HostWindow).__MEIVA_APP__ = { invoke, update };
      window.dispatchEvent(new Event("meiva-app-update"));
    });

    expect(screen.getByText("Meiva 1.0.0 (build 4003) is available")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(install).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Later" }));
    expect(dismiss).toHaveBeenCalledTimes(1);
  });
});
