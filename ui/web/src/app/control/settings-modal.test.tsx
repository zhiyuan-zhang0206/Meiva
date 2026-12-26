import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { HostShellPayload } from "@/components/app/bridge";
import { useStore } from "@/lib/state/store";

import { SettingsModalHost } from "./settings-modal";

interface HostWindow {
  __MEIVA_APP__?: HostShellPayload;
}

beforeEach(() => {
  useStore.setState({ settingsModalOpen: false });
  delete (window as unknown as HostWindow).__MEIVA_APP__;
});

afterEach(() => {
  cleanup();
  useStore.setState({ settingsModalOpen: false });
  delete (window as unknown as HostWindow).__MEIVA_APP__;
});

describe("SettingsModalHost", () => {
  it("renders nothing and ignores Cmd/Ctrl+, in a plain web browser", () => {
    useStore.setState({ settingsModalOpen: true });
    render(<SettingsModalHost />);
    expect(screen.queryByTestId("settings-modal")).toBeNull();

    useStore.setState({ settingsModalOpen: false });
    fireEvent.keyDown(window, { key: ",", metaKey: true });
    fireEvent.keyDown(window, { key: ",", ctrlKey: true });
    expect(useStore.getState().settingsModalOpen).toBe(false);
    expect(screen.queryByTestId("settings-modal")).toBeNull();
  });

  it("opens App settings via Cmd/Ctrl+, inside the native app shell without Schedules", () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    (window as unknown as HostWindow).__MEIVA_APP__ = { invoke };

    render(<SettingsModalHost />);
    expect(screen.queryByTestId("settings-modal")).toBeNull();

    fireEvent.keyDown(window, { key: ",", metaKey: true });
    const modal = screen.getByTestId("settings-modal");
    expect(modal).toBeTruthy();
    expect(screen.getByRole("heading", { name: "App" })).toBeTruthy();
    expect(screen.queryByText(/Schedules/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Open app settings" }));
    expect(invoke).toHaveBeenCalledWith("app_open_settings");

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(useStore.getState().settingsModalOpen).toBe(false);
    expect(screen.queryByTestId("settings-modal")).toBeNull();
  });
});
