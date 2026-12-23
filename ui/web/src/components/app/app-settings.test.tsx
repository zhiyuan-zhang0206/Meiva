import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AppUpdateBanner,
  type AppUpdatePrompt,
} from "./app-settings";
import type { HostShellPayload } from "./bridge";

interface HostWindow {
  __MEIVA_APP__?: HostShellPayload;
}

afterEach(() => {
  delete (window as unknown as HostWindow).__MEIVA_APP__;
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
