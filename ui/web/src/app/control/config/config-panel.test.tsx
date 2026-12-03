import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { ConfigFieldView, ConfigView, ConfigWriteResult } from "@/lib/contracts/types";
import { resetTransport, transport } from "@/test-support/fake-api";
import { renderWithBrowser } from "@/test-support/render";

import ConfigPanel from "./config-panel";

const FAST_ACK: ConfigFieldView = {
  name: "fast_acknowledgement",
  label: "Fast acknowledgement",
  env_var: "MEIVA_FAST_ACKNOWLEDGEMENT",
  field_type: "bool",
  choices: null,
  current_value: false,
  default_value: false,
  description: "Send one brief confirmation before calling tools.",
  help_text: "Send one brief confirmation before calling tools.",
  group: "agent",
  scope: "cluster-default",
  capability: "common",
  writable: true,
  remote_writable: false,
  sensitive: false,
  per_agent: true,
  restart_required: "agent",
  can_enable: null,
  reason: null,
};

const OTHER_FIELD: ConfigFieldView = {
  ...FAST_ACK,
  name: "log_level",
  label: "Log level",
  env_var: "MEIVA_LOG_LEVEL",
  field_type: "string",
  current_value: "INFO",
  default_value: "INFO",
};

const HOST_FIELD: ConfigFieldView = {
  ...FAST_ACK,
  name: "machine_description",
  label: "Host label",
  env_var: "MEIVA_MACHINE_DESCRIPTION",
  field_type: "string",
  scope: "host",
  current_value: "",
  default_value: "",
};

const VIEW: ConfigView = {
  fields: [FAST_ACK, OTHER_FIELD, HOST_FIELD],
  raw_overrides: {},
  machine_capabilities: ["gateway"],
};

function okResult(name: string, restart: string[] = []): ConfigWriteResult {
  return {
    applied: true,
    results: { [name]: { ok: true } },
    restart_required: restart,
  };
}

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return renderWithBrowser(
    <QueryClientProvider client={qc}>
      <ConfigPanel />
    </QueryClientProvider>,
  );
}

beforeEach(resetTransport);
afterEach(cleanup);

describe("ConfigPanel", () => {
  it("shows loading spinner while fetching config", () => {
    transport.getConfig.mockReturnValue(new Promise<ConfigView>(() => undefined));
    renderPanel();
    expect(document.querySelector(".animate-spin")).toBeTruthy();
  });

  it("shows cold load error with retry", async () => {
    transport.getConfig
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(VIEW);
    renderPanel();
    expect(await screen.findByText(/Couldn't load config/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("toggle-fast_acknowledgement")).toBeTruthy();
  });

  it("shows only general working-together settings and omits technical and host fields", async () => {
    transport.getConfig.mockResolvedValue(VIEW);
    renderPanel();
    const commGroup = await screen.findByTestId("config-group-config-communication");
    const toggle = await screen.findByTestId("toggle-fast_acknowledgement");
    expect(commGroup.contains(toggle)).toBe(true);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(screen.queryByText("Log level")).toBeNull();
    expect(screen.queryByText("Host label")).toBeNull();
    expect(screen.queryByLabelText("Machine")).toBeNull();
  });

  it("saves boolean toggle directly via putConfig and shows dismissible restart banner", async () => {
    transport.getConfig.mockResolvedValue(VIEW);
    const put = transport.putConfig.mockResolvedValue(okResult("fast_acknowledgement", ["agent"]));
    renderPanel();

    fireEvent.click(await screen.findByTestId("toggle-fast_acknowledgement"));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith({ fast_acknowledgement: true }),
    );
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(screen.getByText(/Agent process/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss restart reminder" }));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("surfaces field rejection without showing restart banner", async () => {
    transport.getConfig.mockResolvedValue(VIEW);
    transport.putConfig.mockResolvedValue({
      applied: false,
      results: { fast_acknowledgement: { ok: false, reason: "policy locked" } },
      restart_required: ["agent"],
    });
    renderPanel();

    fireEvent.click(await screen.findByTestId("toggle-fast_acknowledgement"));
    expect(await screen.findByTestId("error-fast_acknowledgement")).toBeTruthy();
    expect(screen.getByText("policy locked")).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
