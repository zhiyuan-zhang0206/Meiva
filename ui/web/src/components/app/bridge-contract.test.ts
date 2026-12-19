import { afterEach, describe, expect, it, vi } from "vitest";

import fixture from "../../../../app/src-tauri/tests/fixtures/app_ipc_payloads.json";
import {
  readAppBridge,
  type AppUpdatePrompt,
  type HostShellPayload,
} from "./bridge";

interface HostWindow {
  __MEIVA_APP__?: HostShellPayload;
}

const appConfigFixture: HostShellPayload = fixture.app_config;
const updatePromptFixture: Omit<AppUpdatePrompt, "install" | "dismiss"> = {
  ...fixture.update_prompt,
  status: fixture.update_prompt.status as AppUpdatePrompt["status"],
};

afterEach(() => {
  delete (window as unknown as HostWindow).__MEIVA_APP__;
});

describe("host shell bridge contract", () => {
  it("reads the shared AppConfig payload through the typed bridge", () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    (window as unknown as HostWindow).__MEIVA_APP__ = {
      ...appConfigFixture,
      invoke,
    };
    const bridge = readAppBridge();
    expect(bridge).not.toBeNull();
    expect((window as unknown as HostWindow).__MEIVA_APP__?.entryUrl).toBe(
      appConfigFixture.entryUrl,
    );
    expect((window as unknown as HostWindow).__MEIVA_APP__?.gatewayUrl).toBe(
      appConfigFixture.gatewayUrl,
    );
    expect((window as unknown as HostWindow).__MEIVA_APP__?.autoLogin).toBe(
      appConfigFixture.autoLogin,
    );
  });

  it("accepts the shared update prompt payload", async () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    const install = vi.fn();
    const dismiss = vi.fn();
    const update: AppUpdatePrompt = {
      ...updatePromptFixture,
      install,
      dismiss,
    };
    (window as unknown as HostWindow).__MEIVA_APP__ = { invoke, update };
    const bridge = readAppBridge();
    expect(bridge?.update).toBe(update);
    await bridge?.openSettings();
    expect(invoke).toHaveBeenCalledWith("app_open_settings");
    bridge?.update?.install();
    expect(install).toHaveBeenCalledTimes(1);
  });
});
